"""Best-effort Overseerr lifecycle sync helpers."""

import logging
import time
from collections import OrderedDict

from sqlalchemy.ext.asyncio import AsyncSession

from app.siftarr.config import get_settings
from app.siftarr.models.activity_log import EventType
from app.siftarr.models.request import Request
from app.siftarr.services.integrations.overseerr_service import OverseerrService
from app.siftarr.services.lifecycle.activity_log_service import ActivityLogService
from app.siftarr.services.lifecycle.request_link_service import get_linked_overseerr_request_ids

logger = logging.getLogger(__name__)

# Reasons that the background poll repeats every cycle. They honour the backoff.
_POLL_REASONS = frozenset({"qbit_present_evidence", "qbit_completion_evidence"})
# A user action always checks Seerr, whatever the memo says.
_USER_REASONS = frozenset({"staged_approval_qbit_sent"})
_SETTLED_STATUSES = frozenset({"approved", "completed"})

_SETTLED_TTL_SECONDS = 6 * 60 * 60
_BACKOFF_INITIAL_SECONDS = 60
_BACKOFF_MAX_SECONDS = 60 * 60
_MEMO_MAX_SIZE = 1024

# In-process memory, keyed by Seerr request ID.
_settled_until: OrderedDict[int, float] = OrderedDict()
_failures: OrderedDict[int, tuple[float, float]] = OrderedDict()  # (retry_at, delay)


def reset_overseerr_approval_memo() -> None:
    """Forget settled and failed Seerr requests."""
    _settled_until.clear()
    _failures.clear()


def _remember[T](memo: OrderedDict[int, T], key: int, value: T) -> None:
    memo[key] = value
    memo.move_to_end(key)
    while len(memo) > _MEMO_MAX_SIZE:
        memo.popitem(last=False)


def _mark_settled(overseerr_request_id: int) -> None:
    _failures.pop(overseerr_request_id, None)
    _remember(_settled_until, overseerr_request_id, time.monotonic() + _SETTLED_TTL_SECONDS)


async def approve_overseerr_request_in_background(
    request_id: int,
    *,
    reason: str,
) -> None:
    """Perform Overseerr approval after the local approval response is sent."""
    # BackgroundTasks run after the request-scoped session is closed, so use a
    # fresh session rather than capturing the router's AsyncSession.
    from app.siftarr.database import async_session_maker, init_engine
    from app.siftarr.models.request import Request as RequestModel

    if async_session_maker is None:
        init_engine()
    if async_session_maker is None:  # pragma: no cover - defensive startup guard
        return
    async with async_session_maker() as db:
        request = await db.get(RequestModel, request_id)
        await approve_overseerr_request_best_effort(db, request, reason=reason)


async def approve_overseerr_request_best_effort(
    db: AsyncSession,
    request: Request | None,
    *,
    reason: str,
) -> bool:
    """Approve every linked Overseerr request without blocking local lifecycle work.

    One local request can fulfil several Seerr requests (for example separate
    season requests), so each linked request is approved. Returns True when at
    least one linked request is approved or completed in Seerr.
    """
    if request is None:
        return False
    overseerr_request_ids = await get_linked_overseerr_request_ids(db, request)
    if not overseerr_request_ids:
        return False

    service = OverseerrService(settings=get_settings())
    any_approved = False
    for overseerr_request_id in overseerr_request_ids:
        any_approved = (
            await _approve_one(db, service, request, overseerr_request_id, reason=reason)
            or any_approved
        )
    return any_approved


async def _approve_one(
    db: AsyncSession,
    service: OverseerrService,
    request: Request,
    overseerr_request_id: int,
    *,
    reason: str,
) -> bool:
    """Approve one Seerr request unless it is already settled or backing off."""
    user_initiated = reason in _USER_REASONS
    if not user_initiated:
        now = time.monotonic()
        if _settled_until.get(overseerr_request_id, 0) > now:
            return True
        failure = _failures.get(overseerr_request_id)
        if failure and reason in _POLL_REASONS and failure[0] > now:
            return False

    outcome = "failed"
    try:
        current = await service.get_request(overseerr_request_id)
        status = service.normalize_request_status(current.get("status")) if current else None
        if status in _SETTLED_STATUSES:
            _mark_settled(overseerr_request_id)
            return True
        # Without a readable status, only a user action still tries to approve.
        approved = (status is not None or user_initiated) and await service.approve_request(
            overseerr_request_id
        )
    except Exception:
        logger.exception(
            "Overseerr approval sync failed for request_id=%s overseerr_request_id=%s",
            request.id,
            overseerr_request_id,
        )
        approved, outcome = False, "exception"

    if approved:
        _mark_settled(overseerr_request_id)
        logger.info(
            "Overseerr approval synced for request_id=%s overseerr_request_id=%s (%s)",
            request.id,
            overseerr_request_id,
            reason,
        )
        await ActivityLogService(db).log(
            EventType.REQUEST_STATUS_CHANGED,
            request_id=request.id,
            details={"action": "overseerr_approve", "reason": reason, "status": "ok"},
        )
        return True

    previous = _failures.get(overseerr_request_id)
    delay = min(previous[1] * 2, _BACKOFF_MAX_SECONDS) if previous else _BACKOFF_INITIAL_SECONDS
    _settled_until.pop(overseerr_request_id, None)
    _remember(_failures, overseerr_request_id, (time.monotonic() + delay, delay))
    logger.warning(
        "Overseerr approval sync was not accepted for request_id=%s overseerr_request_id=%s",
        request.id,
        overseerr_request_id,
    )
    # One row for the first failure. Repeats only reach the log.
    if previous is None or user_initiated:
        await ActivityLogService(db).log(
            EventType.ERROR,
            request_id=request.id,
            details={"action": "overseerr_approve", "reason": reason, "status": outcome},
        )
    return False

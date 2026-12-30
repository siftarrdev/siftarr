"""Best-effort Overseerr lifecycle sync helpers."""

import logging
from datetime import timedelta
from time import monotonic

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.siftarr.config import get_settings
from app.siftarr.models._base import utc_now
from app.siftarr.models.activity_log import EventType
from app.siftarr.models.request import Request
from app.siftarr.models.request_overseerr_link import RequestOverseerrLink
from app.siftarr.services.integrations.overseerr_service import OverseerrService
from app.siftarr.services.lifecycle.activity_log_service import ActivityLogService
from app.siftarr.services.lifecycle.request_link_service import get_linked_overseerr_request_ids

logger = logging.getLogger(__name__)

# Seerr request statuses that mean approval already happened: approved, completed.
_SEERR_APPROVED_STATUSES = frozenset({2, 5})
_RETRY_BACKOFF_SECONDS = timedelta(hours=1).total_seconds()
# Seerr request ID -> monotonic time before which automatic approval is skipped.
_retry_after: dict[int, float] = {}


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
        # Only the staged approval action runs this, so a user is asking.
        await approve_overseerr_request_best_effort(db, request, reason=reason, ignore_backoff=True)


async def approve_overseerr_request_best_effort(
    db: AsyncSession,
    request: Request | None,
    *,
    reason: str,
    ignore_backoff: bool = False,
) -> bool:
    """Approve every linked Overseerr request without blocking local lifecycle work.

    One local request can fulfil several Seerr requests (for example separate
    season requests), so each linked request is approved. A request is approved
    once. After a failure, automatic callers wait before they try it again; user
    actions pass ``ignore_backoff``.
    """
    if request is None:
        return False
    overseerr_request_ids = await get_linked_overseerr_request_ids(db, request)
    if not overseerr_request_ids:
        return False

    # Match on the Seerr ID alone: the link can belong to a duplicate local row.
    done = set(
        await db.scalars(
            select(RequestOverseerrLink.overseerr_request_id).where(
                RequestOverseerrLink.overseerr_request_id.in_(overseerr_request_ids),
                RequestOverseerrLink.approved_at.is_not(None),
            )
        )
    )
    now = monotonic()
    due = [
        i
        for i in overseerr_request_ids
        if i not in done and (ignore_backoff or _retry_after.get(i, 0) <= now)
    ]
    if not due:
        return False

    service = OverseerrService(settings=get_settings())
    any_approved = False
    for overseerr_request_id in due:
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
    """Approve one Seerr request. Return True if Seerr now has it approved."""
    status = "failed"
    approved = already_approved = False
    try:
        approved = await service.approve_request(overseerr_request_id)
        if not approved:
            # Seerr rejects a second approval, so ask what state the request is in.
            upstream = await service.get_request(overseerr_request_id)
            already_approved = (upstream or {}).get("status") in _SEERR_APPROVED_STATUSES
    except Exception:
        status = "exception"
        logger.exception(
            "Overseerr approval sync failed for request_id=%s overseerr_request_id=%s",
            request.id,
            overseerr_request_id,
        )

    if approved or already_approved:
        _retry_after.pop(overseerr_request_id, None)
        logger.info(
            "Overseerr approval synced for request_id=%s overseerr_request_id=%s (%s)",
            request.id,
            overseerr_request_id,
            reason,
        )
        await _record_approval(
            db, request.id, overseerr_request_id, log_reason=reason if approved else None
        )
        return True

    _retry_after[overseerr_request_id] = monotonic() + _RETRY_BACKOFF_SECONDS
    logger.warning(
        "Overseerr approval sync was not accepted for request_id=%s overseerr_request_id=%s",
        request.id,
        overseerr_request_id,
    )
    await ActivityLogService(db).log(
        EventType.ERROR,
        request_id=request.id,
        details={"action": "overseerr_approve", "reason": reason, "status": status},
    )
    return False


async def _record_approval(
    db: AsyncSession,
    request_id: int,
    overseerr_request_id: int,
    *,
    log_reason: str | None,
) -> None:
    """Persist ``approved_at`` on the link, creating the link if it is missing.

    Like ``ActivityLogService``, this writes inside a savepoint and never commits
    the caller's pending changes.
    """
    insert = sqlite_insert(RequestOverseerrLink).values(
        request_id=request_id,
        overseerr_request_id=overseerr_request_id,
        approved_at=utc_now(),
    )
    try:
        async with db.begin_nested():
            await db.execute(
                insert.on_conflict_do_update(
                    index_elements=[RequestOverseerrLink.overseerr_request_id],
                    set_={"approved_at": insert.excluded.approved_at},
                )
            )
            if log_reason is not None:
                await ActivityLogService(db).log(
                    EventType.REQUEST_STATUS_CHANGED,
                    request_id=request_id,
                    details={"action": "overseerr_approve", "reason": log_reason, "status": "ok"},
                )
    except Exception:
        logger.exception("Failed to record Overseerr approval for request_id=%s", request_id)

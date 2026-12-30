from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.siftarr.config import get_settings
from app.siftarr.models.request import MediaType, Request, RequestStatus

# Only these statuses still need a search. SEARCHING is included so that a search
# that crashed part-way is retried instead of staying in that state.
RETRYABLE_STATUSES = (RequestStatus.PENDING, RequestStatus.SEARCHING)
SLOW_RETRY_INTERVAL_HOURS = 7 * 24


def _next_retry_at(retry_count: int) -> datetime:
    """Return the next retry time: the normal interval first, then weekly forever."""
    settings = get_settings()
    interval_hours = max(settings.retry_interval_hours, 1)
    if retry_count * interval_hours >= max(settings.max_retry_duration_days, 1) * 24:
        interval_hours = max(interval_hours, SLOW_RETRY_INTERVAL_HOURS)
    return datetime.now(UTC) + timedelta(hours=interval_hours)


class PendingQueueService:
    """
    Service for managing the persistent pending queue directly on Request rows.

    The pending queue stores items that need to be retried because
    no releases passed the rule engine at initial search. Retries never stop;
    they slow down to weekly after the normal retry window.
    """

    def __init__(self, db: AsyncSession):
        self.db = db

    async def add_to_queue(
        self,
        request_id: int,
        error_message: str | None = None,
        commit: bool = True,
    ) -> Request | None:
        """
        Add a request to the pending queue.

        Args:
            request_id: The ID of the request to add
            error_message: Optional error message from last attempt
            commit: Whether to commit the transaction (caller may batch)

        Returns:
            The updated Request or None if not found
        """
        result = await self.db.execute(select(Request).where(Request.id == request_id))
        request = result.scalar_one_or_none()
        if not request:
            return None

        request.next_retry_at = _next_retry_at(request.retry_count)
        request.rejection_reason = error_message[:500] if error_message else None
        if commit:
            await self.db.commit()
            await self.db.refresh(request)
        return request

    async def get_ready_for_retry(self, request_id: int | None = None) -> list[Request]:
        """
        Get all pending items that are ready for retry.

        Returns items that still need a search and where next_retry_at <= now.
        Pass request_id to check a single request.
        """
        query = (
            select(Request)
            .where(Request.status.in_(RETRYABLE_STATUSES))
            .where(Request.next_retry_at.is_not(None))
            .where(Request.next_retry_at <= datetime.now(UTC))
            .order_by(Request.next_retry_at)
        )
        if request_id is not None:
            query = query.where(Request.id == request_id)
        result = await self.db.execute(query.execution_options(populate_existing=True))
        return list(result.scalars().all())

    async def remove_from_queue(self, request_id: int, commit: bool = True) -> bool:
        """
        Remove a request from the pending queue.

        Call this when a request has been successfully processed.

        Args:
            request_id: The request ID to remove
            commit: Whether to commit the transaction (caller may batch)
        """
        result = await self.db.execute(select(Request).where(Request.id == request_id))
        request = result.scalar_one_or_none()
        if not request or request.next_retry_at is None:
            return False

        request.next_retry_at = None
        request.retry_count = 0
        if commit:
            await self.db.commit()
        return True

    async def mark_retry_failed(self, request_id: int, commit: bool = True) -> None:
        """
        Count a failed retry and schedule the next one.

        Args:
            request_id: The request ID
            commit: Whether to commit the transaction (caller may batch)
        """
        result = await self.db.execute(
            select(Request)
            .where(Request.id == request_id)
            .where(Request.next_retry_at.is_not(None))
        )
        request = result.scalar_one_or_none()
        if not request:
            return

        request.retry_count += 1
        request.next_retry_at = _next_retry_at(request.retry_count)
        # A movie search that crashed leaves SEARCHING behind.
        if request.media_type == MediaType.MOVIE and request.status == RequestStatus.SEARCHING:
            request.status = RequestStatus.PENDING
        if commit:
            await self.db.commit()

    async def update_error(self, request_id: int, error_message: str, commit: bool = True) -> bool:
        """Update the last error message for a pending item.

        Args:
            request_id: The request ID
            error_message: Error message to store
            commit: Whether to commit the transaction (caller may batch)
        """
        result = await self.db.execute(
            select(Request)
            .where(Request.id == request_id)
            .where(Request.next_retry_at.is_not(None))
        )
        request = result.scalar_one_or_none()
        if not request:
            return False

        request.rejection_reason = error_message[:500]
        if commit:
            await self.db.commit()
        return True

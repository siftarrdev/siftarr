from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.siftarr.models.download_health import DownloadHealth
from app.siftarr.models.episode import Episode
from app.siftarr.models.request import MediaType, Request, RequestStatus
from app.siftarr.models.search_history import SearchRun
from app.siftarr.models.season import Season
from app.siftarr.models.staged_torrent import StagedTorrent
from app.siftarr.services.releases.release_parser import cached_parse_release_coverage

# Interval after the daily attempts run out. Siftarr never gives up.
SLOW_RETRY_INTERVAL_HOURS = 24 * 7
# A new or just-changed row may still be in its first search.
_ORPHAN_GRACE = timedelta(minutes=10)


async def get_staged_episode_ids(db: AsyncSession, request_id: int) -> set[int]:
    """Return the episodes that a staged or approved torrent already covers."""
    torrents = (
        await db.execute(
            select(StagedTorrent).where(
                StagedTorrent.request_id == request_id,
                StagedTorrent.status.in_(("staged", "approved")),
            )
        )
    ).scalars()
    episodes = (
        await db.execute(
            select(Episode, Season.season_number)
            .join(Season, Season.id == Episode.season_id)
            .where(Season.request_id == request_id)
        )
    ).all()
    covered: set[int] = set()
    for torrent in torrents:
        coverage = cached_parse_release_coverage(torrent.title)
        for episode, season_number in episodes:
            if coverage.episode_number is not None:
                if (season_number, episode.episode_number) == (
                    coverage.season_number,
                    coverage.episode_number,
                ):
                    covered.add(episode.id)
            # A pack cannot hold an episode that aired after it was selected.
            elif (coverage.is_complete_series or season_number in coverage.season_numbers) and (
                episode.air_date is None or episode.air_date <= torrent.created_at.date()
            ):
                covered.add(episode.id)
    return covered


class PendingQueueService:
    """
    Service for managing the persistent pending queue directly on Request rows.

    The pending queue stores items that need to be retried because
    no releases passed the rule engine at initial search.
    """

    def __init__(self, db: AsyncSession):
        self.db = db

    async def add_to_queue(
        self,
        request_id: int,
        retry_interval_hours: int = 24,
        error_message: str | None = None,
        commit: bool = True,
    ) -> Request | None:
        """
        Add a request to the pending queue.

        Args:
            request_id: The ID of the request to add
            retry_interval_hours: Hours until next retry attempt
            error_message: Optional error message from last attempt
            commit: Whether to commit the transaction (caller may batch)

        Returns:
            The updated Request or None if not found
        """
        result = await self.db.execute(select(Request).where(Request.id == request_id))
        request = result.scalar_one_or_none()
        if not request:
            return None

        request.next_retry_at = datetime.now(UTC) + timedelta(hours=retry_interval_hours)
        request.rejection_reason = error_message[:500] if error_message else None
        if commit:
            await self.db.commit()
            await self.db.refresh(request)
        return request

    async def get_ready_for_retry(self) -> list[Request]:
        """
        Get all pending items that are ready for retry.

        Returns items where next_retry_at <= now.
        """
        now = datetime.now(UTC)
        result = await self.db.execute(
            select(Request)
            .where(Request.next_retry_at.is_not(None))
            .where(Request.next_retry_at <= now)
            .order_by(Request.next_retry_at, Request.id)
        )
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

    async def mark_retry_failed(
        self,
        request_id: int,
        retry_interval_hours: int = 24,
        max_retries: int = 7,
        commit: bool = True,
    ) -> tuple[bool, bool]:
        """
        Count a failed attempt and schedule the next one.

        After ``max_retries`` attempts the request stays pending and is retried
        weekly. ``retry_count`` keeps growing.

        Args:
            request_id: The request ID
            max_retries: Attempts at the normal interval
            commit: Whether to commit the transaction (caller may batch)

        Returns:
            Tuple of (updated, slowed_down)
        """
        result = await self.db.execute(
            select(Request)
            .where(Request.id == request_id)
            .where(Request.next_retry_at.is_not(None))
        )
        request = result.scalar_one_or_none()
        if not request:
            return False, False

        request.retry_count += 1
        slowed_down = request.retry_count >= max_retries
        if slowed_down:
            retry_interval_hours = SLOW_RETRY_INTERVAL_HOURS
        # A search that raised can leave a movie in SEARCHING.
        if request.status == RequestStatus.SEARCHING:
            request.status = RequestStatus.PENDING

        request.next_retry_at = datetime.now(UTC) + timedelta(hours=retry_interval_hours)
        if commit:
            await self.db.commit()
        return True, slowed_down

    async def queue_now(self, request_id: int, commit: bool = True) -> bool:
        """Make a pending request due now. Other statuses are left alone."""
        request = await self.db.get(Request, request_id)
        if not request or request.status != RequestStatus.PENDING:
            return False
        request.next_retry_at = datetime.now(UTC)
        if commit:
            await self.db.commit()
        return True

    async def has_searchable_episodes(self, request_id: int) -> bool:
        """Return whether a TV request has something left for a search to find.

        A request without any synced episode counts as searchable.
        """
        episodes = list(
            (
                await self.db.execute(
                    select(Episode)
                    .join(Season, Season.id == Episode.season_id)
                    .where(Season.request_id == request_id)
                )
            ).scalars()
        )
        if not episodes:
            return True
        staged = await get_staged_episode_ids(self.db, request_id)
        today = date.today()
        return any(
            episode.status in (RequestStatus.PENDING, RequestStatus.SEARCHING)
            and episode.id not in staged
            and (episode.air_date is None or episode.air_date <= today)
            for episode in episodes
        )

    async def queue_orphaned(self) -> int:
        """Queue pending requests that have no retry time and would never be searched."""
        now = datetime.now(UTC)
        orphans = list(
            (
                await self.db.execute(
                    select(Request).where(
                        Request.status == RequestStatus.PENDING,
                        Request.next_retry_at.is_(None),
                        Request.updated_at <= now - _ORPHAN_GRACE,
                    )
                )
            ).scalars()
        )
        queued = 0
        for request in orphans:
            stage_statuses = set(
                (
                    await self.db.execute(
                        select(StagedTorrent.status).where(StagedTorrent.request_id == request.id)
                    )
                ).scalars()
            )
            recovered = await self._awaits_replacement_review(request.id)
            delay = timedelta()
            if request.media_type == MediaType.MOVIE:
                # Awaiting approval, or the user is picking a replacement by hand.
                if "staged" in stage_statuses or recovered:
                    continue
            else:
                if not await self.has_searchable_episodes(request.id):
                    continue
                # Part of the show was just selected or recovered: wait a normal interval.
                if recovered or stage_statuses & {"staged", "approved"}:
                    delay = timedelta(hours=24)
            request.next_retry_at = now + delay
            queued += 1
        if queued:
            await self.db.commit()
        return queued

    async def _awaits_replacement_review(self, request_id: int) -> bool:
        """Return whether a download recovery has had no search since."""
        recovered_at = await self.db.scalar(
            select(func.max(DownloadHealth.recovered_at)).where(
                DownloadHealth.request_id == request_id
            )
        )
        if recovered_at is None:
            return False
        later_run = await self.db.scalar(
            select(SearchRun.id)
            .where(SearchRun.request_id == request_id, SearchRun.started_at > recovered_at)
            .limit(1)
        )
        return later_run is None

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

"""Background task scheduler using APScheduler."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from math import ceil
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import select

from app.siftarr.config import get_settings, normalize_full_sync_time
from app.siftarr.models.episode import Episode
from app.siftarr.models.request import MediaType, Request, RequestStatus
from app.siftarr.models.season import Season
from app.siftarr.services.admin import settings_service
from app.siftarr.services.admin.plex_polling_service import (
    PlexJobResult,
    PlexPollingService,
    PlexPollResult,
)
from app.siftarr.services.decisions.movie_decision_service import MovieDecisionService
from app.siftarr.services.decisions.tv_decision_service import TVDecisionService
from app.siftarr.services.integrations.overseerr_service import OverseerrService
from app.siftarr.services.integrations.plex_service import PlexService
from app.siftarr.services.integrations.prowlarr_service import ProwlarrService
from app.siftarr.services.integrations.qbittorrent_service import QbittorrentService
from app.siftarr.services.lifecycle.download_completion_service import DownloadCompletionService
from app.siftarr.services.lifecycle.download_health_service import DownloadHealthService
from app.siftarr.services.lifecycle.episode_sync_service import EpisodeSyncService
from app.siftarr.services.lifecycle.lifecycle_service import LifecycleService
from app.siftarr.services.lifecycle.pending_queue_service import PendingQueueService
from app.siftarr.services.lifecycle.qbit_move_service import QbitMoveResult, QbitMoveService
from app.siftarr.services.lifecycle.unreleased_service import (
    UnreleasedEvaluator,
)
from app.siftarr.services.utils.media_helpers import extract_media_title_and_year

PLEX_RECENT_SCAN_JOB_NAME = "plex_recent_scan"
PLEX_POLL_JOB_NAME = "plex_poll"
MIN_TARGETED_PLEX_WAIT_SECONDS = 30
MAX_TARGETED_PLEX_WAIT_SECONDS = 60
RETRY_JOB_ID = "retry_pending"
RETRY_STARTUP_DELAY = timedelta(minutes=2)
# Keeps indexer load bounded; the rest waits for the next hourly run.
MAX_ITEMS_PER_RETRY_RUN = 10


def _parse_full_sync_time(value: str) -> tuple[int, int]:
    hour_str, minute_str = normalize_full_sync_time(value).split(":")
    return int(hour_str), int(minute_str)


# The job runs every 30 s. Warn when a run gets close to that.
SLOW_COMPLETION_RUN_SECONDS = 25


@dataclass(frozen=True)
class PlexJobRunResult:
    """Outcome of a manually or automatically triggered Plex scan job."""

    job_name: str
    status: str
    completed_requests: int = 0
    error: str | None = None
    lock_owner: str | None = None
    metrics_payload: dict[str, Any] | None = None


@dataclass
class PlexJobState:
    """In-memory status for a Plex scheduler job."""

    last_success: datetime | None = None
    last_run: datetime | None = None
    last_started: datetime | None = None
    locked: bool = False
    lock_owner: str | None = None
    last_error: str | None = None
    metrics_payload: dict[str, Any] | None = field(default=None)


@dataclass(frozen=True)
class DownloadCompletionRunResult:
    """Outcome of a manually or automatically triggered download completion run."""

    status: str
    moved: int = 0
    removed: int = 0
    errors: int = 0
    error: str | None = None


class SchedulerService:
    """
    Background task scheduler using APScheduler.

    Jobs:
    - Hourly search of due pending queue items
    - Polling Overseerr for new approved requests
    """

    def __init__(self, db_session_factory, logger: logging.Logger | None = None) -> None:
        """
        Initialize scheduler service.

        Args:
            db_session_factory: Callable that returns an AsyncSession
            logger: Optional logger instance
        """
        self.db_session_factory = db_session_factory
        self.scheduler: AsyncIOScheduler | None = None
        self._logger = logger or logging.getLogger(__name__)
        self._download_completion_lock = asyncio.Lock()
        self._retry_lock = asyncio.Lock()
        self._plex_job_state_guard = asyncio.Lock()
        self._plex_job_state: dict[str, PlexJobState] = {
            PLEX_RECENT_SCAN_JOB_NAME: PlexJobState(),
            PLEX_POLL_JOB_NAME: PlexJobState(),
        }

    def _current_time(self) -> datetime:
        return datetime.now(UTC)

    @staticmethod
    def _get_retry_interval_hours(runtime_settings: Any) -> int:
        return max(int(getattr(runtime_settings, "retry_interval_hours", 24)), 1)

    @classmethod
    def _get_max_retry_attempts(cls, runtime_settings: Any) -> int:
        retry_interval_hours = cls._get_retry_interval_hours(runtime_settings)
        max_retry_duration_days = max(
            int(getattr(runtime_settings, "max_retry_duration_days", 7)),
            1,
        )
        return max(1, ceil((max_retry_duration_days * 24) / retry_interval_hours))

    async def _handle_pending_retry_failure(
        self,
        *,
        queue_service: PendingQueueService,
        request_id: int,
        error_message: str,
        runtime_settings: Any,
        full_pass_runs: int = 1,
    ) -> None:
        await queue_service.update_error(request_id, error_message, commit=False)
        _, slowed_down = await queue_service.mark_retry_failed(
            request_id,
            retry_interval_hours=self._get_retry_interval_hours(runtime_settings),
            # A large show stays on the normal interval until every episode had a turn.
            max_retries=max(self._get_max_retry_attempts(runtime_settings), full_pass_runs),
            commit=False,
        )
        await queue_service.db.commit()

        if slowed_down:
            self._logger.info(
                "Request %s is past its daily attempts and will be retried weekly: %s",
                request_id,
                error_message,
            )
            return

        self._logger.info(
            "Request %s retry failed and was rescheduled: %s", request_id, error_message
        )

    def _get_plex_job_state(self, job_name: str) -> PlexJobState:
        state = self._plex_job_state.get(job_name)
        if state is None:
            state = PlexJobState()
            self._plex_job_state[job_name] = state
        return state

    def _build_plex_job_metrics_payload(self, result: PlexJobResult) -> dict[str, Any]:
        payload: dict[str, Any] = {"completed_requests": result.completed_requests}
        if result.metrics is not None:
            payload.update(result.metrics.as_dict())
        return payload

    async def get_plex_job_state_snapshot(self) -> dict[str, dict[str, Any]]:
        """Return a copy of the in-memory Plex job state."""
        async with self._plex_job_state_guard:
            return {job_name: asdict(state) for job_name, state in self._plex_job_state.items()}

    async def get_status_snapshot(self) -> dict[str, Any]:
        """Return scheduler health, job schedule rows, and in-memory lock state."""
        scheduler = self.scheduler
        jobs = []
        if scheduler is not None:
            for job in scheduler.get_jobs():
                jobs.append(
                    {
                        "id": job.id,
                        "name": job.name,
                        "trigger": str(job.trigger),
                        "next_run": job.next_run_time,
                    }
                )
        plex_state = await self.get_plex_job_state_snapshot()
        return {
            "available": scheduler is not None,
            "running": bool(scheduler and scheduler.running),
            "jobs": jobs,
            "active_jobs": [
                {"id": name, "lock_owner": state.get("lock_owner")}
                for name, state in plex_state.items()
                if state.get("locked")
            ]
            + (
                [{"id": "check_download_completion", "lock_owner": None}]
                if self._download_completion_lock.locked()
                else []
            ),
            "plex_state": plex_state,
            "download_completion_locked": self._download_completion_lock.locked(),
        }

    async def _run_guarded_plex_scan_job(
        self,
        *,
        job_name: str,
        trigger_source: str,
        job_log_label: str,
        runner: Callable[[], Awaitable[Any]],
    ) -> PlexJobRunResult:
        logger = self._logger
        current_task = asyncio.current_task()
        lock_owner = (
            f"{trigger_source}:{id(current_task) if current_task is not None else 'unknown'}"
        )

        async with self._plex_job_state_guard:
            state = self._get_plex_job_state(job_name)
            if state.locked:
                logger.info(
                    "%s already in progress; skipping %s trigger (owner=%s)",
                    job_log_label,
                    trigger_source,
                    state.lock_owner,
                )
                return PlexJobRunResult(
                    job_name=job_name,
                    status="locked",
                    lock_owner=state.lock_owner,
                    metrics_payload=deepcopy(state.metrics_payload),
                )

            state.locked = True
            state.lock_owner = lock_owner
            state.last_started = self._current_time()
            state.last_error = None

        try:
            result = await runner()
            metrics_payload = self._build_plex_job_metrics_payload(result)
            completed_requests = result.completed_requests
            last_error = result.last_error
            finished_at = self._current_time()

            logger.info(
                "%s completed via %s; transitioned %d request(s)",
                job_log_label,
                trigger_source,
                completed_requests,
            )

            async with self._plex_job_state_guard:
                state = self._get_plex_job_state(job_name)
                state.last_run = finished_at
                if result.clean_run and not last_error:
                    state.last_success = finished_at
                state.locked = False
                state.lock_owner = None
                state.last_error = last_error if isinstance(last_error, str) else None
                state.metrics_payload = deepcopy(metrics_payload)

            if job_name == PLEX_POLL_JOB_NAME and result.clean_run and not last_error:
                async with self.db_session_factory() as db:
                    await settings_service.SettingsStore(db).record_sync_success(
                        "plex", finished_at
                    )
                    await db.commit()

            return PlexJobRunResult(
                job_name=job_name,
                status="completed",
                completed_requests=completed_requests,
                lock_owner=lock_owner,
                metrics_payload=metrics_payload,
            )
        except Exception as exc:
            error_message = str(exc) or exc.__class__.__name__
            finished_at = self._current_time()
            logger.exception("Error during %s triggered via %s", job_log_label, trigger_source)

            async with self._plex_job_state_guard:
                state = self._get_plex_job_state(job_name)
                state.last_run = finished_at
                state.locked = False
                state.lock_owner = None
                state.last_error = error_message

            return PlexJobRunResult(
                job_name=job_name,
                status="failed",
                error=error_message,
                lock_owner=lock_owner,
            )

    async def _process_pending_item(self, item: Request) -> None:
        """Process a single pending item."""
        logger = self._logger
        async with self.db_session_factory() as db:
            # Reload: the request may have changed since the queue was read.
            request = await db.get(Request, item.id)
            if request is None or request.next_retry_at is None:
                return
            if request.status not in (RequestStatus.PENDING, RequestStatus.SEARCHING):
                await PendingQueueService(db).remove_from_queue(request.id)
                return
            request_id = request.id
            is_tv = request.media_type == MediaType.TV
            attempts = request.retry_count

            logger.info(
                "Processing pending request: request_id=%s title=%s media_type=%s",
                request.id,
                request.title,
                request.media_type.value,
            )

            runtime_settings = get_settings()
            prowlarr = ProwlarrService(settings=runtime_settings)
            qbittorrent = QbittorrentService(settings=runtime_settings)

            if request.year is None and (media_id := request.tmdb_id or request.tvdb_id):
                overseerr = OverseerrService(settings=runtime_settings)
                try:
                    media_type_for_api = "movie" if request.media_type == MediaType.MOVIE else "tv"
                    _title, year = await extract_media_title_and_year(
                        overseerr, media_type_for_api, media_id
                    )
                    if year is not None:
                        lifecycle = LifecycleService(db)
                        await lifecycle.update_request_metadata(request.id, year=year)
                        await db.refresh(request)
                        logger.info("Backfilled year=%s for request_id=%s", year, request.id)
                except Exception:
                    logger.debug(
                        "Year backfill failed for request_id=%s", request.id, exc_info=True
                    )

            queue_service = PendingQueueService(db)
            try:
                if is_tv:
                    await self._sync_missing_episodes(db, request_id, runtime_settings)
                    result = await TVDecisionService(db, prowlarr, qbittorrent).process_request(
                        request_id, automatic=True
                    )
                else:
                    result = await MovieDecisionService(db, prowlarr, qbittorrent).process_request(
                        request_id
                    )

                await db.refresh(request)
                if is_tv:
                    # Staging part of a show must not drop the rest from the queue.
                    finished = request.status not in (
                        RequestStatus.PENDING,
                        RequestStatus.SEARCHING,
                    ) or not await queue_service.has_searchable_episodes(request_id)
                else:
                    finished = result["status"] in {"completed", "downloading", "staged"} or (
                        request.status == RequestStatus.FAILED
                    )

                if finished:
                    await queue_service.remove_from_queue(request_id)
                    logger.info(
                        "Request %s completed retry successfully with status=%s",
                        request_id,
                        result["status"],
                    )
                    return

                interval = timedelta(hours=self._get_retry_interval_hours(runtime_settings))
                if result.get("search_failed"):
                    # No answer from the indexer is not an attempt.
                    request.retry_count = attempts
                    request.next_retry_at = self._current_time() + interval
                    if request.status == RequestStatus.SEARCHING:
                        request.status = RequestStatus.PENDING
                    await db.commit()
                elif result.get("selected_releases"):
                    # Something was selected, so keep the normal interval for the rest.
                    request.retry_count = attempts + 1
                    request.next_retry_at = self._current_time() + interval
                    await db.commit()
                else:
                    request.retry_count = attempts
                    request.next_retry_at = self._current_time()
                    await self._handle_pending_retry_failure(
                        queue_service=queue_service,
                        request_id=request_id,
                        error_message=result.get("message", "Unknown error"),
                        runtime_settings=runtime_settings,
                        full_pass_runs=result.get("full_pass_runs", 1),
                    )
            except Exception as e:
                logger.error("Error processing request %s: %s", request_id, e)
                await db.rollback()
                await self._handle_pending_retry_failure(
                    queue_service=queue_service,
                    request_id=request_id,
                    error_message=str(e),
                    runtime_settings=runtime_settings,
                )

    async def _sync_missing_episodes(self, db, request_id: int, runtime_settings: Any) -> None:
        """Sync a TV request that has no seasons yet, so the search has targets."""
        if await db.scalar(select(Season.id).where(Season.request_id == request_id).limit(1)):
            return
        await EpisodeSyncService(
            db,
            overseerr=OverseerrService(settings=runtime_settings),
            plex=PlexService(settings=runtime_settings),
        ).sync_request(request_id)

    async def _retry_ready_pending_items(self) -> int | None:
        """Search the oldest due items. Returns None if a run is already in progress."""
        logger = self._logger
        if self._retry_lock.locked():
            logger.info("Pending queue run already in progress; skipping")
            return None
        async with self._retry_lock:
            async with self.db_session_factory() as db:
                queue_service = PendingQueueService(db)
                await queue_service.queue_orphaned()
                due = await queue_service.get_ready_for_retry()

            # Items that no longer need a search do not count against the limit.
            searchable = (RequestStatus.PENDING, RequestStatus.SEARCHING)
            items = [item for item in due if item.status in searchable]
            for item in due:
                if item.status not in searchable:
                    await self._process_pending_item(item)
            items = items[:MAX_ITEMS_PER_RETRY_RUN]

            if items:
                logger.info("Pending queue run: processing %s of %s due", len(items), len(due))
            for item in items:
                try:
                    await self._process_pending_item(item)
                except Exception as e:
                    logger.error("Error processing pending item %s: %s", item.id, e)

            return len(items)

    async def _retry_pending_jobs(self) -> None:
        """Hourly job to search due pending items."""
        await self._retry_ready_pending_items()

    def request_retry_run(self) -> None:
        """Bring the next queue run forward to now."""
        if self.scheduler is not None:
            self.scheduler.modify_job(RETRY_JOB_ID, next_run_time=self._current_time())

    async def _run_recent_plex_scan_job(self, *, trigger_source: str) -> PlexJobRunResult:
        """Run the recent Plex scan job."""

        async def run_scan():
            async with self.db_session_factory() as db:
                runtime_settings = get_settings()
                plex = PlexService(settings=runtime_settings)
                polling_service = PlexPollingService(db, plex)
                return await polling_service.scan_recent()

        return await self._run_guarded_plex_scan_job(
            job_name=PLEX_RECENT_SCAN_JOB_NAME,
            trigger_source=trigger_source,
            job_log_label="Recent Plex scan",
            runner=run_scan,
        )

    async def _run_plex_poll_job(self, *, trigger_source: str) -> PlexJobRunResult:
        """Run the full Plex poll job."""

        async def run_scan():
            async with self.db_session_factory() as db:
                runtime_settings = get_settings()
                plex = PlexService(settings=runtime_settings)
                polling_service = PlexPollingService(db, plex)
                count = await polling_service.poll()
                return PlexPollResult(completed_requests=count)

        return await self._run_guarded_plex_scan_job(
            job_name=PLEX_POLL_JOB_NAME,
            trigger_source=trigger_source,
            job_log_label="Plex poll",
            runner=run_scan,
        )

    @staticmethod
    async def _pending_episode_ids(db, request_id: int) -> set[int]:
        result = await db.execute(
            select(Episode.id)
            .join(Season, Season.id == Episode.season_id)
            .where(Season.request_id == request_id, Episode.status == RequestStatus.PENDING)
        )
        return set(result.scalars())

    async def _recheck_unreleased(self) -> None:
        """Re-evaluate TV requests whose release state may have changed."""
        logger = self._logger
        try:
            async with self.db_session_factory() as db:
                lifecycle = LifecycleService(db)
                recheck_requests = await lifecycle.get_release_recheck_requests(limit=500)
                if not recheck_requests:
                    return

                runtime_settings = get_settings()
                overseerr = OverseerrService(settings=runtime_settings)
                evaluator = UnreleasedEvaluator(db, overseerr)
                queue_service = PendingQueueService(db)
                for request in recheck_requests:
                    was_unreleased = request.status == RequestStatus.UNRELEASED
                    pending_before = await self._pending_episode_ids(db, request.id)
                    new_status = await evaluator.evaluate_and_apply(request)
                    # Only newly released media is due now. Everything else keeps
                    # its retry time and reason.
                    if new_status == RequestStatus.PENDING and (
                        was_unreleased
                        or await self._pending_episode_ids(db, request.id) - pending_before
                    ):
                        await queue_service.queue_now(request.id)
                logger.info("Rechecked %d TV release-state request(s)", len(recheck_requests))
        except Exception:
            logger.exception("Error during unreleased recheck")

    async def _check_download_completion(self) -> DownloadCompletionRunResult:
        """Poll qBittorrent for completed downloads and transition requests to COMPLETED."""
        logger = self._logger
        if self._download_completion_lock.locked():
            logger.debug("DownloadCompletionService: previous run still in progress, skipping")
            return DownloadCompletionRunResult(status="locked")
        async with self._download_completion_lock:
            # Phase timings, to find out why a run overruns its interval.
            durations = {"observe": 0.0, "completion": 0.0, "move": 0.0}
            phase = "observe"
            run_started = phase_started = time.monotonic()
            try:
                move_result = QbitMoveResult()
                async with self.db_session_factory() as db:
                    runtime_settings = get_settings()
                    plex = PlexService(settings=runtime_settings)
                    qbittorrent = QbittorrentService(settings=runtime_settings)
                    plex_polling = PlexPollingService(db, plex)
                    try:
                        await DownloadHealthService(db, qbittorrent).observe()
                    except Exception:
                        # Health observations must never prevent the existing
                        # completion and move workflow from running.
                        logger.warning("Download health observation failed", exc_info=True)
                    now = time.monotonic()
                    durations[phase], phase, phase_started = now - phase_started, "completion", now
                    service = DownloadCompletionService(db, qbittorrent, plex_polling)
                    completed = await service.check_downloading_requests()
                    if completed:
                        logger.info(
                            "DownloadCompletionService: completed %d request(s) this cycle",
                            completed,
                        )
                    now = time.monotonic()
                    durations[phase], phase, phase_started = now - phase_started, "move", now
                    if getattr(runtime_settings, "qbittorrent_move_enabled", False):
                        move_result = await QbitMoveService(
                            db,
                            qbittorrent,
                            runtime_settings,
                            log=logger,
                        ).run()
                        if move_result.moved or move_result.removed or move_result.errors:
                            logger.info(
                                "QbitMoveService: moved=%d removed=%d errors=%d",
                                move_result.moved,
                                move_result.removed,
                                move_result.errors,
                            )
                    else:
                        logger.debug("QbitMoveService: disabled, skipping")
                return DownloadCompletionRunResult(
                    status="completed",
                    moved=move_result.moved,
                    removed=move_result.removed,
                    errors=move_result.errors,
                )
            except Exception as exc:
                logger.exception("Error during download completion check")
                return DownloadCompletionRunResult(
                    status="error",
                    errors=1,
                    error=str(exc) or exc.__class__.__name__,
                )
            finally:
                now = time.monotonic()
                durations[phase] = now - phase_started
                if now - run_started > SLOW_COMPLETION_RUN_SECONDS:
                    logger.warning(
                        "Slow download completion run: %.1fs "
                        "(health observe %.1fs, completion %.1fs, move %.1fs)",
                        now - run_started,
                        durations["observe"],
                        durations["completion"],
                        durations["move"],
                    )

    async def trigger_download_completion_now(self) -> DownloadCompletionRunResult:
        """Manually run the guarded download completion and qBit move workflow."""
        return await self._check_download_completion()

    async def _poll_overseerr(self) -> bool:
        """
        Poll Overseerr for new approved requests.

        This finds requests that were approved in Overseerr but
        don't exist in our local database yet.
        """
        logger = self._logger
        try:
            async with self.db_session_factory() as db:
                runtime_settings = get_settings()
                if not runtime_settings.overseerr_url or not runtime_settings.overseerr_api_key:
                    logger.debug("Overseerr not configured, skipping poll")
                    return False
                synced, skipped = await settings_service.import_overseerr_requests(
                    db, runtime_settings
                )
                if synced:
                    logger.info(
                        "Overseerr poll: synced %d new request(s) (%d skipped/existing)",
                        synced,
                        skipped,
                    )
                else:
                    logger.debug("Overseerr poll: no new requests found (%d skipped)", skipped)
                return True
        except Exception:
            logger.exception("Error during Overseerr background poll")
            return False

    async def run_startup_catchup_syncs(self) -> None:
        """Run stale startup syncs in dependency order without crashing startup."""
        logger = self._logger
        runtime_settings = get_settings()

        try:
            async with self.db_session_factory() as db:
                store = settings_service.SettingsStore(db)
                overseerr_stale = await store.is_sync_stale("overseerr")
                plex_stale = await store.is_sync_stale("plex")
        except Exception:
            logger.exception("Startup catch-up sync staleness check failed")
            return

        if overseerr_stale:
            if runtime_settings.overseerr_url and runtime_settings.overseerr_api_key:
                try:
                    logger.info("Startup catch-up: running stale Overseerr sync")
                    if await self._poll_overseerr():
                        logger.info("Startup catch-up: Overseerr sync finished")
                    else:
                        logger.error("Startup catch-up: Overseerr sync failed or was skipped")
                except Exception:
                    logger.exception("Startup catch-up: Overseerr sync failed")
            else:
                logger.info("Startup catch-up: Overseerr not configured; skipping")
        else:
            logger.debug("Startup catch-up: Overseerr sync is fresh; skipping")

        if plex_stale:
            if runtime_settings.plex_url and runtime_settings.plex_token:
                try:
                    logger.info("Startup catch-up: running stale Plex poll")
                    result = await self._run_plex_poll_job(trigger_source="startup")
                    if result.status == "completed":
                        logger.info("Startup catch-up: Plex poll finished")
                    elif result.status == "locked":
                        logger.info("Startup catch-up: Plex poll already running; skipping")
                    else:
                        logger.error("Startup catch-up: Plex poll failed: %s", result.error)
                except Exception:
                    logger.exception("Startup catch-up: Plex poll failed")
            else:
                logger.info("Startup catch-up: Plex not configured; skipping")
        else:
            logger.debug("Startup catch-up: Plex sync is fresh; skipping")

    def start(self) -> None:
        """Start the background scheduler."""
        logger = self._logger
        if self.scheduler is not None:
            return

        self.scheduler = AsyncIOScheduler(
            job_defaults={
                "misfire_grace_time": 60
                * 60,  # Allow jobs to fire up to 1 hour late (e.g. after slow startup)
                "coalesce": True,  # If multiple firings were missed, only run once
            }
        )

        self.scheduler.add_job(
            self._retry_pending_jobs,
            trigger=IntervalTrigger(hours=1),
            id=RETRY_JOB_ID,
            name="Search pending requests",
            next_run_time=self._current_time() + RETRY_STARTUP_DELAY,
            replace_existing=True,
        )

        settings = get_settings()

        self.scheduler.add_job(
            self._poll_overseerr,
            trigger=IntervalTrigger(minutes=settings.overseerr_poll_interval_minutes),
            id="poll_overseerr",
            name="Poll Overseerr for new requests",
            replace_existing=True,
        )

        self.scheduler.add_job(
            self._run_recent_plex_scan_job,
            trigger=IntervalTrigger(minutes=settings.plex_fast_sync_interval_minutes),
            kwargs={"trigger_source": "scheduler"},
            id=PLEX_RECENT_SCAN_JOB_NAME,
            name="Run recent Plex scan",
            replace_existing=True,
        )

        full_sync_hour, full_sync_minute = _parse_full_sync_time(settings.plex_full_sync_time)
        full_sync_kwargs: dict[str, Any] = {"hour": full_sync_hour, "minute": full_sync_minute}
        if settings.plex_full_sync_frequency == "weekly":
            full_sync_kwargs["day_of_week"] = "sun"
        self.scheduler.add_job(
            self._run_plex_poll_job,
            trigger=CronTrigger(**full_sync_kwargs),
            kwargs={"trigger_source": "scheduler"},
            id=PLEX_POLL_JOB_NAME,
            name="Run full Plex sync",
            replace_existing=True,
        )

        self.scheduler.add_job(
            self._recheck_unreleased,
            trigger=IntervalTrigger(hours=6),
            id="recheck_unreleased",
            name="Recheck unreleased media status",
            replace_existing=True,
        )

        completion_interval_seconds = min(
            max(
                settings.qbittorrent_completion_poll_interval_seconds,
                MIN_TARGETED_PLEX_WAIT_SECONDS,
            ),
            MAX_TARGETED_PLEX_WAIT_SECONDS,
        )
        self.scheduler.add_job(
            self._check_download_completion,
            trigger=IntervalTrigger(seconds=completion_interval_seconds),
            id="check_download_completion",
            name="Check qBittorrent download completion",
            replace_existing=True,
        )

        self.scheduler.start()
        logger.info("Background scheduler started")

    def stop(self) -> None:
        """Stop the background scheduler."""
        logger = self._logger
        if self.scheduler is not None:
            self.scheduler.shutdown()
            self.scheduler = None
            logger.info("Background scheduler stopped")

    async def trigger_retry_now(self) -> int | None:
        """
        Manually trigger retry of all ready pending items.

        Returns:
            Number of items processed, or None if a run is already in progress
        """
        return await self._retry_ready_pending_items()

    async def trigger_recent_plex_scan_now(self) -> PlexJobRunResult:
        """Manually trigger the recent Plex scan job."""
        return await self._run_recent_plex_scan_job(trigger_source="manual")

    async def trigger_plex_poll_now(self) -> PlexJobRunResult:
        """Manually trigger the Plex poll job."""
        return await self._run_plex_poll_job(trigger_source="manual")

    async def trigger_plex_sign_in_sync(self) -> PlexJobRunResult:
        """Trigger a guarded full Plex poll after successful Plex admin sign-in."""
        return await self._run_plex_poll_job(trigger_source="plex_sign_in")

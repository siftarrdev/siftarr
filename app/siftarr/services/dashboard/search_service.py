"""Search service for request processing and manual release selection."""

import logging
import re
from collections.abc import Awaitable, Callable
from copy import copy
from time import perf_counter
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.siftarr.config import get_settings
from app.siftarr.models import EventType
from app.siftarr.models.episode import Episode
from app.siftarr.models.release import Release
from app.siftarr.models.request import MediaType, RequestStatus
from app.siftarr.models.request import Request as RequestModel
from app.siftarr.models.search_history import SearchRun
from app.siftarr.models.season import Season
from app.siftarr.models.staged_torrent import STAGED_STATUS_APPROVED, StagedTorrent
from app.siftarr.services.dashboard.dashboard_service import TVSearchData
from app.siftarr.services.dashboard.tv_enrichment_service import (
    EPISODE_SEARCH_MODE,
    TVEnrichmentService,
    approved_covers_episode,
    live_approved_torrents,
)
from app.siftarr.services.decisions.movie_decision_service import MovieDecisionService
from app.siftarr.services.decisions.rule_engine import (
    ReleaseEvaluation,
    RuleEngine,
)
from app.siftarr.services.decisions.rule_engine_provider import get_rule_engine
from app.siftarr.services.decisions.tv_decision_service import TVDecisionService
from app.siftarr.services.integrations.overseerr_service import OverseerrService
from app.siftarr.services.integrations.prowlarr_service import ProwlarrRelease, ProwlarrService
from app.siftarr.services.integrations.qbittorrent_service import QbittorrentService
from app.siftarr.services.lifecycle.activity_log_service import ActivityLogService
from app.siftarr.services.lifecycle.lifecycle_service import LifecycleService
from app.siftarr.services.lifecycle.pending_queue_service import PendingQueueService
from app.siftarr.services.releases.release_parser import (
    cached_parse_release_coverage,
    is_exact_single_episode_release,
    tv_release_identity_rejection_reason,
)
from app.siftarr.services.releases.release_serializers import (
    apply_known_season_metadata,
    finalize_releases,
    scope_to_episode_set,
    season_pack_release_sort_key,
    serialize_active_staged_torrent,
    serialize_stored_evaluated_release,
)
from app.siftarr.services.releases.release_storage import (
    build_prowlarr_release,
    get_release_persistence_key,
    store_search_results,
)
from app.siftarr.services.releases.release_validation_service import (
    apply_dispositions,
    identity_warning,
)
from app.siftarr.services.releases.staging_service import StagingService
from app.siftarr.services.search_history_service import SearchHistoryService
from app.siftarr.services.utils.media_helpers import extract_media_title_and_year

logger = logging.getLogger(__name__)

SearchProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]
SearchCancellationCheck = Callable[[], bool]


class SearchService:
    """Service for running torrent searches and processing manual release selections."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    @staticmethod
    def _filter_tv_identity(request: Any, result: Any) -> Any:
        """Discard broad-indexer matches for a different show before caching them."""
        releases = getattr(result, "releases", None)
        if not isinstance(releases, list):
            return result
        result.releases = [
            release
            for release in releases
            if tv_release_identity_rejection_reason(
                request_title=getattr(request, "title", None),
                request_year=getattr(request, "year", None),
                release_title=re.sub(
                    r"(?i)([._ -])(?:the[._ -]+)?complete(?:[._ -]+series)?(?=[._ -])",
                    r"\1S00",
                    release.title,
                    count=1,
                ),
            )
            is None
        ]
        return result

    async def evaluate_manual_release(
        self,
        request: RequestModel,
        release: ProwlarrRelease,
    ) -> ReleaseEvaluation:
        """Evaluate an ad hoc release using the request media type rules."""
        engine = await self._build_rule_engine(media_type=request.media_type.value)
        return engine.evaluate(release)

    async def process_request_search(
        self,
        request: RequestModel,
        progress_callback: SearchProgressCallback | None = None,
        search_mode: str = "new",
        cancellation_check: SearchCancellationCheck | None = None,
    ) -> dict:
        """Run torrent search for a request and clean up queue state on success."""
        activity_log = ActivityLogService(self.db)
        await activity_log.log(
            EventType.SEARCH_STARTED,
            request_id=request.id,
            details={"title": request.title, "media_type": request.media_type.value},
        )
        # Release the write lock before the network calls below.
        await self.db.commit()

        runtime_settings = get_settings()

        # Backfill year if missing (e.g. Overseerr was unreachable at creation time)
        if request.year is None and (request.tmdb_id or request.tvdb_id):
            overseerr = OverseerrService(settings=runtime_settings)
            try:
                media_type_for_api = "movie" if request.media_type == MediaType.MOVIE else "tv"
                media_id = request.tmdb_id or request.tvdb_id
                if media_id is None:
                    return {}
                _, year = await extract_media_title_and_year(
                    overseerr, media_type_for_api, media_id
                )
                if year is not None:
                    lifecycle = LifecycleService(self.db)
                    await lifecycle.update_request_metadata(request.id, year=year)
                    await self.db.refresh(request)
            except Exception:
                pass

        prowlarr_service = ProwlarrService(settings=runtime_settings)
        qbittorrent_service = QbittorrentService(settings=runtime_settings)
        queue_service = PendingQueueService(self.db)

        started = perf_counter()
        if request.media_type.value == "movie":
            decision_service = MovieDecisionService(self.db, prowlarr_service, qbittorrent_service)
            result = await decision_service.process_request(request.id)
        else:
            decision_service = TVDecisionService(self.db, prowlarr_service, qbittorrent_service)
            # Dashboard-triggered searches for TV shows search for season packs,
            # multi-season packs, AND individual PENDING episodes so that all
            # unresolved episodes are covered in a single search pass.
            result = await decision_service.process_request(
                request.id,
                progress_callback=progress_callback,
                search_mode=search_mode,
                cancellation_check=cancellation_check,
            )

        activity_log = ActivityLogService(self.db)
        await activity_log.log(
            EventType.SEARCH_COMPLETED,
            request_id=request.id,
            duration_ms=(perf_counter() - started) * 1000,
            details={
                "status": result.get("status"),
                "message": result.get("message"),
            },
        )

        if result.get("status") == "completed":
            await queue_service.remove_from_queue(request.id)

        return result

    async def search_season_packs(
        self,
        request: Any,
        *,
        season_number: int,
        progress_callback: SearchProgressCallback | None = None,
    ) -> TVSearchData:
        """Search for season packs covering exactly one season."""
        scope: dict[str, object] = {"type": "season_packs", "season_number": season_number}
        episode_result = await self.db.execute(
            select(Episode)
            .join(Season, Episode.season_id == Season.id)
            .where(
                Season.request_id == request.id,
                Season.season_number == season_number,
            )
        )
        episodes = list(episode_result.scalars().all())
        # Manual searches may target partly owned seasons; only unaired seasons are skipped.
        if not TVDecisionService.is_season_aired(episodes):
            return TVSearchData(
                releases=[],
                scope=scope,
                error="Season pack search skipped because the season has unreleased episodes.",
            )

        result = await self._search_tv_season_sweep(request, season_number=season_number)
        if result.error:
            return TVSearchData(
                releases=[],
                scope=scope,
                error=result.error,
            )

        stored_rows = await self._persist_tv_season_sweep(
            request, result.releases, season_number=season_number
        )
        await self._commit_result_update(request.id, len(stored_rows), progress_callback)
        releases = self._filter_serialize_stored_tv_releases(stored_rows, scope=scope)
        return TVSearchData(
            releases=finalize_releases(releases, sort_key=season_pack_release_sort_key),
            scope=scope,
            warning=getattr(result, "warning", None),
        )

    async def search_multi_season_packs(
        self,
        request: Any,
        *,
        request_id: int,
        progress_callback: SearchProgressCallback | None = None,
    ) -> TVSearchData:
        """Search for multi-season packs covering 2+ seasons or complete series.

        Per-season sweeps query ``"<title> Sxx"``, which most indexers will not
        match against ``"<title> S01-S05"`` or ``"<title> Complete Series"``
        titles, so a broad title-only pack query runs alongside them. Without it
        the multi-season bucket stays empty no matter how many packs exist.
        """
        tv_enrichment = TVEnrichmentService(self.db)
        known_total_seasons = await tv_enrichment.known_total_seasons(request_id)
        season_numbers = await self._requested_season_numbers(request)
        if not season_numbers and known_total_seasons:
            season_numbers = list(range(1, known_total_seasons + 1))
        total_queries = len(season_numbers) + 1
        results: list[Any] = []

        async def report(label: str) -> None:
            if progress_callback is not None:
                await progress_callback(
                    {
                        "phase": "pack_query_done",
                        "percent": 10 + int(len(results) / total_queries * 80),
                        "message": f"{label} searched ({len(results)} of {total_queries}).",
                    }
                )

        for season in season_numbers:
            results.append(await self._search_tv_season_sweep(request, season_number=season))
            await report(f"Season {season}")
        broad_result = await self._search_tv_packs_broad(request)
        if broad_result is not None:
            results.append(broad_result)
            await report("Complete series")
        result = self._combine_tv_results(results)
        if result.error:
            return TVSearchData(
                releases=[],
                known_total_seasons=known_total_seasons,
                scope={"type": "multi_season_packs"},
                error=result.error,
            )

        scope_for_persist: dict[str, object] = {"type": "multi_season_packs"}
        stored_rows: list[Release] = []
        for season in season_numbers:
            stored_rows.extend(
                await self._persist_tv_season_sweep(request, result.releases, season_number=season)
            )
        if not season_numbers:
            # No known/requested seasons: persist the broad sweep directly so
            # complete-series packs are still cached and stageable.
            stored_rows.extend(
                await self._persist_tv_evaluations(
                    request, result.releases, scope=scope_for_persist
                )
            )
        stored_rows = self._dedupe_stored_releases(stored_rows)
        await self._commit_result_update(request.id, len(stored_rows), progress_callback)
        scope: dict[str, object] = {"type": "multi_season_packs"}
        releases = self._filter_serialize_stored_tv_releases(
            stored_rows, scope=scope, known_total_seasons=known_total_seasons
        )
        return TVSearchData(
            releases=finalize_releases(releases, sort_key=season_pack_release_sort_key),
            known_total_seasons=known_total_seasons,
            scope=scope,
            warning=getattr(result, "warning", None),
        )

    async def search_episode(
        self,
        request: Any,
        *,
        season_number: int,
        episode_number: int,
        progress_callback: SearchProgressCallback | None = None,
    ) -> TVSearchData:
        """Search for a specific single-episode release.

        Passing releases are automatically staged via the rule engine
        selection (``selection_source="rule"``).
        """
        scope: dict[str, object] = {
            "type": "single_episode",
            "season_number": season_number,
            "episode_number": episode_number,
        }
        history = SearchHistoryService(self.db)
        run = await history.start_run(
            request.id,
            trigger="manual",
            search_mode=EPISODE_SEARCH_MODE,
            scope={"media_type": "tv", **scope},
        )
        await self.db.commit()
        run_id = run.id
        try:
            return await self._run_episode_search(
                request, run, scope=scope, progress_callback=progress_callback
            )
        except BaseException as exc:  # includes cancellation, which must not leave it running
            await history.abandon_run(run_id, exc)
            raise

    async def _run_episode_search(
        self,
        request: Any,
        run: SearchRun,
        *,
        scope: dict[str, object],
        progress_callback: SearchProgressCallback | None,
    ) -> TVSearchData:
        history = SearchHistoryService(self.db)
        season_number = cast(int, scope["season_number"])
        episode_number = cast(int, scope["episode_number"])
        episode_result = await self._search_tv_episode_exact(
            request,
            season=season_number,
            episode=episode_number,
        )
        if episode_result.error:
            await history.fail_run(run, episode_result.error)
            return TVSearchData(releases=[], scope=scope, error=episode_result.error)
        exact_rows = await self._persist_tv_evaluations(
            request,
            getattr(episode_result, "releases", []),
            scope=scope,
        )
        await self._commit_result_update(request.id, len(exact_rows), progress_callback)
        releases = self._filter_serialize_stored_tv_releases(exact_rows, scope=scope)

        # ── Auto-stage the best passing release ────────────────────────
        staged = await self._auto_stage_best_stored_episode(request, exact_rows, scope=scope)

        shown_rows = [
            row for row in exact_rows if self._stored_release_matches_display_scope(row, scope)
        ]
        evaluations = [self._evaluation_from_stored_release(row) for row in shown_rows]
        await history.finalize_run(
            run,
            evaluations=evaluations,
            stored_releases_by_key={
                get_release_persistence_key(title=row.title, info_hash=row.info_hash): row
                for row in shown_rows
            },
            outcome="staged" if staged else "completed",
            counts=history.summarize_counts(evaluations, staged=int(staged)),
        )

        return TVSearchData(
            releases=finalize_releases(releases),
            scope=scope,
        )

    async def _commit_result_update(
        self,
        request_id: int,
        changed_count: int,
        progress_callback: SearchProgressCallback | None,
    ) -> None:
        """Commit cache rows before announcing them to detached SSE readers.

        Commits even with nothing to announce, so that no write transaction stays
        open across the network calls that follow.
        """
        await self.db.commit()
        if changed_count and progress_callback is not None:
            await progress_callback(
                {
                    "phase": "results_updated",
                    "request_id": request_id,
                    "changed_count": changed_count,
                }
            )

    async def _load_cached_tv_releases(
        self, request_id: int, *, season_number: int | None = None
    ) -> list[Release]:
        """Load stored TV releases for request/season cache reuse."""
        try:
            result = await self.db.execute(
                select(Release).where(Release.request_id == request_id).order_by(Release.id)
            )
        except Exception:
            logger.warning("Could not load cached TV releases", exc_info=True)
            return []
        rows = list(result.scalars().all())
        if season_number is None:
            logger.info(
                "TV releases loaded from DB cache: request_id=%s season=%s count=%s source=db",
                request_id,
                season_number,
                len(rows),
            )
            return rows
        filtered_rows = [
            row for row in rows if self._stored_release_covers_season(row, season_number)
        ]
        logger.info(
            "TV releases loaded from DB cache: request_id=%s season=%s count=%s source=db",
            request_id,
            season_number,
            len(filtered_rows),
        )
        return filtered_rows

    async def _persist_tv_season_sweep(
        self, request: RequestModel, releases: list[ProwlarrRelease], *, season_number: int
    ) -> list[Release]:
        """Evaluate and persist the full sweep, then return stored season rows."""
        persisted_rows = await self._persist_tv_evaluations(
            request,
            releases,
            scope={"type": "season_sweep", "season_number": season_number},
        )
        cached_rows = await self._load_cached_tv_releases(request.id, season_number=season_number)
        return cached_rows or persisted_rows

    async def _persist_tv_evaluations(
        self,
        request: RequestModel,
        releases: list[ProwlarrRelease],
        *,
        scope: dict[str, object],
    ) -> list[Release]:
        engine = await self._build_rule_engine(media_type="tv")
        evaluations = [engine.evaluate(release) for release in releases]
        for evaluation in evaluations:
            identity = identity_warning(request, evaluation.release)
            if identity:
                evaluation.passed = False
                evaluation.rejection_reason = identity.message
        await apply_dispositions(self.db, request, evaluations)
        stored_by_key = await store_search_results(
            self.db, request.id, evaluations, scope=scope, source="adhoc"
        )
        return self._dedupe_stored_releases(list(stored_by_key.values()))

    def _filter_serialize_stored_tv_releases(
        self,
        releases: list[Release],
        *,
        scope: dict[str, object],
        known_total_seasons: int | None = None,
    ) -> list[dict[str, object]]:
        payloads = []
        for release in releases:
            if not self._stored_release_matches_display_scope(release, scope):
                continue
            evaluation = (
                None if release.rule_evidence else self._evaluation_from_stored_release(release)
            )
            payload = serialize_stored_evaluated_release(
                release, evaluation, media_type=MediaType.TV
            )
            if known_total_seasons is not None:
                apply_known_season_metadata(payload, known_total_seasons)
            payloads.append(payload)
        return payloads

    def _evaluation_from_stored_release(self, release: Release) -> ReleaseEvaluation:
        return ReleaseEvaluation(
            release=build_prowlarr_release(release),
            passed=release.passed_rules,
            total_score=release.score,
            matches=[],
            rejection_reason=release.rejection_reason,
        )

    def _stored_release_matches_display_scope(
        self, release: Release, scope: dict[str, object]
    ) -> bool:
        coverage = cached_parse_release_coverage(release.title)
        scope_type = scope.get("type")
        if scope_type == "single_episode":
            season_number = scope.get("season_number")
            episode_number = scope.get("episode_number")
            return (
                isinstance(season_number, int)
                and isinstance(episode_number, int)
                and coverage.season_numbers == (season_number,)
                and coverage.episode_number == episode_number
                and not coverage.is_complete_series
                and is_exact_single_episode_release(release.title, season_number, episode_number)
            )
        if scope_type == "season_packs":
            return (
                coverage.episode_number is None
                and not coverage.is_complete_series
                and coverage.season_numbers == (scope.get("season_number"),)
            )
        if scope_type == "multi_season_packs":
            return coverage.episode_number is None and (
                coverage.is_complete_series or len(coverage.season_numbers) > 1
            )
        return True

    def _stored_release_covers_season(self, release: Release, season_number: int) -> bool:
        coverage = cached_parse_release_coverage(release.title)
        return (
            coverage.is_complete_series
            or coverage.season_number == season_number
            or season_number in coverage.season_numbers
        )

    def _dedupe_stored_releases(self, releases: list[Release]) -> list[Release]:
        seen: set[str] = set()
        deduped: list[Release] = []
        for release in releases:
            key = get_release_persistence_key(title=release.title, info_hash=release.info_hash)
            if key in seen:
                continue
            seen.add(key)
            deduped.append(release)
        return deduped

    async def _auto_stage_best_stored_episode(
        self, request: Any, releases: list[Release], *, scope: dict[str, object]
    ) -> bool:
        """Stage the best passing release, unless the episode is already downloading."""
        candidates = [
            release
            for release in releases
            if release.passed_rules
            and release.seeders > 0
            and self._stored_release_matches_display_scope(release, scope)
        ]
        if not candidates or await self._is_episode_downloading(
            request.id,
            cast(int, scope["season_number"]),
            cast(int, scope["episode_number"]),
        ):
            return False
        stored_release = max(candidates, key=lambda release: release.score)
        try:
            await StagingService(self.db).use_releases(
                request,
                [stored_release],
                selection_source="rule",
            )
        except Exception:
            logger.exception(
                "Failed to auto-stage episode release: request_id=%s title=%s",
                request.id,
                stored_release.title,
            )
            return False
        return True

    async def _is_episode_downloading(
        self, request_id: int, season_number: int, episode_number: int
    ) -> bool:
        episode = (
            await self.db.execute(
                select(Episode.status, Episode.air_date)
                .join(Season, Episode.season_id == Season.id)
                .where(
                    Season.request_id == request_id,
                    Season.season_number == season_number,
                    Episode.episode_number == episode_number,
                )
            )
        ).first()
        status, air_date = episode if episode else (None, None)
        result = await self.db.execute(
            select(StagedTorrent).where(
                StagedTorrent.request_id == request_id,
                StagedTorrent.status == STAGED_STATUS_APPROVED,
            )
        )
        approved = await live_approved_torrents(
            self.db,
            [
                serialize_active_staged_torrent(torrent, media_type=MediaType.TV)
                for torrent in result.scalars().all()
            ],
        )
        season_numbers = list(
            await self.db.scalars(
                select(Season.season_number).where(Season.request_id == request_id)
            )
        )
        covered = approved_covers_episode(
            approved, season_number, episode_number, season_numbers, air_date
        )
        if covered or status != RequestStatus.DOWNLOADING:
            return covered
        # The stored status outlives a dead torrent. Keep blocking only if a live
        # torrent has contents that its title does not reveal.
        return any(
            not scope_to_episode_set(torrent["target_scope"], season_numbers)
            for torrent in approved
        )

    async def _search_tv_episode_exact(
        self,
        request: Any,
        *,
        season: int,
        episode: int,
    ) -> Any:
        """Run a fresh title + SxxEyy search for an individual episode.

        A metadata ``tvsearch`` may return broad show results and suppress its
        title-query fallback even when none of those results cover the requested
        episode.  Individual searches must use the dedicated exact query so an
        indexer such as IPTorrents receives the same normalized term that works
        in its own search UI.
        """
        prowlarr = ProwlarrService(settings=get_settings())
        result = await prowlarr.search_tv_episode_exact(
            title=request.title,
            season=season,
            episode=episode,
            cacheable=False,
            request_id=getattr(request, "id", None),
        )
        return self._filter_tv_identity(request, result)

    async def _search_tv_season_sweep(self, request: Any, *, season_number: int) -> Any:
        """Run an explicit-refresh paginated season sweep for ad hoc TV searches."""
        from app.siftarr.services.request_service import ensure_tvdb_id

        ensure_tvdb_id(request)
        runtime_settings = get_settings()
        prowlarr = ProwlarrService(settings=runtime_settings)
        logger.info(
            "TV season sweep requested: request_id=%s title=%s season=%s source=prowlarr",
            getattr(request, "id", None),
            request.title,
            season_number,
        )
        result = await prowlarr.search_tv_season_sweep(
            title=request.title,
            season=season_number,
            cacheable=False,
            request_id=getattr(request, "id", None),
        )
        return self._filter_tv_identity(request, result)

    async def _search_tv_packs_broad(self, request: Any) -> Any | None:
        """Run one broad title-only pack query for multi-season/series packs.

        Returns ``None`` when the query fails or the client cannot serve it, so
        the caller can still fall back to the per-season sweep results.
        """
        runtime_settings = get_settings()
        prowlarr = ProwlarrService(settings=runtime_settings)
        try:
            result = await prowlarr.search_tv_packs_broad(
                title=request.title,
                cacheable=False,
                request_id=getattr(request, "id", None),
            )
        except Exception:
            logger.warning(
                "Broad TV pack search failed for request_id=%s",
                getattr(request, "id", None),
                exc_info=True,
            )
            return None
        releases = getattr(result, "releases", None)
        if not isinstance(releases, list):
            return None
        return self._filter_tv_identity(request, result)

    async def _requested_season_numbers(self, request: Any) -> list[int]:
        try:
            seasons = getattr(request, "seasons", None) or []
        except Exception:
            seasons = []
        values = [getattr(season, "season_number", None) for season in seasons]
        season_numbers = sorted({season for season in values if isinstance(season, int)})
        if season_numbers:
            return season_numbers
        request_id = getattr(request, "id", None)
        if request_id is None:
            return []
        result = await self.db.execute(
            select(Season.season_number).where(Season.request_id == request_id)
        )
        return sorted({row[0] for row in result.all() if isinstance(row[0], int)})

    @staticmethod
    def _combine_tv_results(results: list[Any]) -> Any:
        if not results:
            from app.siftarr.services.integrations.prowlarr_service import ProwlarrSearchResult

            return ProwlarrSearchResult(releases=[], query_time_ms=0, error="No seasons specified")

        first = copy(results[0])
        releases = []
        seen: set[str] = set()
        errors: list[str] = []
        total_time = 0
        for result in results:
            error = getattr(result, "error", None) or getattr(result, "warning", None)
            if error:
                errors.append(error)
            total_time += getattr(result, "query_time_ms", 0)
            for release in getattr(result, "releases", []):
                key = (
                    release.info_hash
                    or release.download_url
                    or f"{release.title}|{release.indexer}"
                )
                if key in seen:
                    continue
                seen.add(key)
                releases.append(release)
        first.releases = releases
        first.query_time_ms = total_time
        message = (
            f"{len(errors)} of {len(results)} indexer queries failed: "
            + "; ".join(dict.fromkeys(errors))
            if errors
            else None
        )
        first.error = None if releases else message
        first.warning = message if releases else None
        return first

    async def _build_rule_engine(self, *, media_type: str) -> RuleEngine:
        """Load rules from DB and build a RuleEngine (cached)."""
        return await get_rule_engine(self.db, media_type)

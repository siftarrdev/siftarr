"""TV decision service — episode-centric status model.

Episode status is the sole ground truth.  Season and Request statuses are
derived upward from episodes and written as a cached summary after any
episode mutation.

Workflow:
1. Search eligible whole seasons for packs, then uncovered individual episodes
2. Evaluate all releases through RuleEngine
3. Prefer season packs over episode releases when both pass
4. Send best matches to qBit (or staging)
5. Update **only** Episode statuses — season/request statuses are derived
6. If nothing passes → add to pending queue
"""

import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from datetime import date
from math import ceil
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.siftarr.config import get_settings
from app.siftarr.models.activity_log import EventType
from app.siftarr.models.episode import Episode
from app.siftarr.models.release import Release
from app.siftarr.models.request import MediaType, Request, RequestStatus
from app.siftarr.models.season import Season
from app.siftarr.models.staged_torrent import StagedTorrent
from app.siftarr.services.decisions.decision_pipeline import release_rank_key
from app.siftarr.services.decisions.release_fallback import apply_episode_size_fallback
from app.siftarr.services.decisions.rule_engine import (
    ReleaseEvaluation,
    RuleEngine,
)
from app.siftarr.services.decisions.rule_engine_provider import get_rule_engine
from app.siftarr.services.integrations.prowlarr_service import (
    ProwlarrRelease,
    ProwlarrSearchResult,
    ProwlarrService,
)
from app.siftarr.services.integrations.qbittorrent_service import QbittorrentService
from app.siftarr.services.lifecycle.activity_log_service import ActivityLogService
from app.siftarr.services.lifecycle.episode_derive import (
    derive_request_status_from_episodes,
    derive_season_status,
)
from app.siftarr.services.lifecycle.pending_queue_service import (
    PendingQueueService,
    get_staged_episode_ids,
)
from app.siftarr.services.releases.release_parser import (
    cached_parse_release_coverage,
    is_exact_single_episode_release,
    tv_release_identity_rejection_reason,
)
from app.siftarr.services.releases.release_storage import (
    get_release_persistence_key,
    store_search_results,
)
from app.siftarr.services.releases.release_validation_service import apply_dispositions
from app.siftarr.services.releases.staging_service import StagingService
from app.siftarr.services.search_history_service import SearchHistoryService
from app.siftarr.services.staging_decision_log import log_evaluations
from app.siftarr.services.stats_metrics_service import record_rule_outcomes
from app.siftarr.services.utils.async_utils import gather_limited

logger = logging.getLogger(__name__)


MAX_CONCURRENT_SEARCHES = 5
MAX_CONCURRENT_EXACT_EPISODE_SEARCHES = 3
# Limits for one automatic run of one request. Manual searches have none.
MAX_AUTOMATIC_QUERIES = 25
MAX_AUTOMATIC_SEASON_QUERIES = 8
# The newest items are searched on every run; the rest take turns.
ALWAYS_SEARCHED_SEASONS = 2
ALWAYS_SEARCHED_EPISODES = 5
ProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]
CancellationCheck = Callable[[], bool]
ACTIONABLE_EXCLUDED_STATUSES = {
    RequestStatus.COMPLETED,
    RequestStatus.DOWNLOADING,
    RequestStatus.STAGED,
}


class TVDecisionService:
    """
    Service for making download decisions for TV requests.

    Episode status is the authoritative state.  Season and Request statuses
    are derived upward from episodes.
    """

    def __init__(
        self,
        db: AsyncSession,
        prowlarr: ProwlarrService,
        qbittorrent: QbittorrentService,
    ):
        self.db: AsyncSession = db
        self.prowlarr = prowlarr
        self.qbittorrent = qbittorrent
        self._settings = get_settings()

    @staticmethod
    def _matches_request_identity(request: Request, release: ProwlarrRelease) -> bool:
        return (
            tv_release_identity_rejection_reason(
                request_title=request.title,
                request_year=request.year,
                release_title=release.title,
            )
            is None
        )

    async def _get_rule_engine(self) -> RuleEngine:
        """Get configured rule engine from database rules (cached per media type)."""
        return await get_rule_engine(self.db, MediaType.TV.value)

    @staticmethod
    def _episode_is_actionable(episode: Episode) -> bool:
        status = getattr(episode, "status", RequestStatus.PENDING)
        if status in ACTIONABLE_EXCLUDED_STATUSES:
            return False
        return TVDecisionService._episode_is_aired(episode)

    @staticmethod
    def _episode_is_aired(episode: Episode) -> bool:
        air_date = getattr(episode, "air_date", None)
        if isinstance(air_date, date):
            return air_date <= date.today()
        # Episode sync marks undated placeholders for unaired episodes UNRELEASED.
        return getattr(episode, "status", RequestStatus.PENDING) != RequestStatus.UNRELEASED

    @staticmethod
    def _rotating_window[Item](
        newest_first: list[Item], limit: int, reserved: int, turn: int
    ) -> list[Item]:
        """Pick ``limit`` items: the newest ones plus the next slice of the rest."""
        if len(newest_first) <= limit:
            return newest_first
        rest = newest_first[reserved:]
        size = limit - reserved
        start = turn * size % len(rest)
        return newest_first[:reserved] + [rest[(start + i) % len(rest)] for i in range(size)]

    @staticmethod
    def _runs_for_full_pass(count: int, limit: int, reserved: int) -> int:
        """Return how many runs of ``_rotating_window`` reach every item."""
        return 1 if count <= limit else ceil((count - reserved) / (limit - reserved))

    def _get_loaded_episode_targets(
        self, request: Request, *, actionable_only: bool, excluded_ids: set[int] | None = None
    ) -> tuple[list[int], dict[int, list[int]]]:
        seasons: list[int] = []
        episodes_by_season: dict[int, list[int]] = {}
        for season in request.seasons:
            season_number = season.season_number
            episodes = list(getattr(season, "episodes", []) or [])
            if not episodes:
                seasons.append(season_number)
                continue
            wanted = self._episode_is_actionable if actionable_only else self._episode_is_aired
            targets = [
                ep.episode_number
                for ep in episodes
                if wanted(ep) and not (excluded_ids and ep.id in excluded_ids)
            ]
            if targets:
                seasons.append(season_number)
                episodes_by_season[season_number] = sorted(targets)
        return sorted(seasons), episodes_by_season

    @staticmethod
    def _get_pack_eligible_seasons(request: Request) -> list[int]:
        """Return complete, wholly missing seasons that are safe to fill with a pack."""
        eligible: list[int] = []
        for season in request.seasons:
            episodes = list(getattr(season, "episodes", []) or [])
            if not TVDecisionService.is_season_pack_eligible(episodes):
                continue
            eligible.append(season.season_number)
        return sorted(eligible)

    @staticmethod
    def is_season_pack_eligible(episodes: Sequence[Episode]) -> bool:
        """Return whether every known episode is aired and still needs a release."""
        return not any(
            getattr(episode, "status", RequestStatus.PENDING)
            in ACTIONABLE_EXCLUDED_STATUSES | {RequestStatus.UNRELEASED}
            or not TVDecisionService._episode_is_aired(episode)
            for episode in episodes
        )

    @staticmethod
    def is_season_aired(episodes: Sequence[Episode]) -> bool:
        """Return whether every known episode has aired, regardless of ownership."""
        return not any(
            getattr(episode, "status", RequestStatus.PENDING) == RequestStatus.UNRELEASED
            or not TVDecisionService._episode_is_aired(episode)
            for episode in episodes
        )

    @staticmethod
    def _get_sweep_seasons(
        requested_seasons: Sequence[int], requested_episodes: dict[int, list[int]]
    ) -> list[int]:
        """Search only seasons that have episode targets, unless this is pack-only scope."""
        if not requested_episodes:
            return list(requested_seasons)
        return [season for season in requested_seasons if requested_episodes.get(season)]

    @staticmethod
    def _get_actionable_pack_coverage(
        evaluation: ReleaseEvaluation,
        pack_eligible_seasons: set[int],
        all_requested_seasons: set[int],
    ) -> set[int]:
        """Return pack coverage only for seasons with zero resolved episodes."""
        coverage = cached_parse_release_coverage(evaluation.release.title)
        if coverage.episode_number is not None:
            return set()

        if coverage.is_complete_series:
            if all_requested_seasons - pack_eligible_seasons:
                return set()
            return set(pack_eligible_seasons)

        covered_requested_seasons = set(coverage.season_numbers).intersection(all_requested_seasons)
        if not covered_requested_seasons:
            return set()
        if not covered_requested_seasons <= pack_eligible_seasons:
            return set()
        return covered_requested_seasons

    def _collect_pack_candidates(
        self,
        evaluations: Sequence[ReleaseEvaluation],
        pack_eligible_seasons: set[int],
        all_requested_seasons: set[int],
    ) -> list[tuple[ReleaseEvaluation, set[int]]]:
        """Return seeded passing packs with the seasons each one can actionably cover."""
        candidates: list[tuple[ReleaseEvaluation, set[int]]] = []
        for evaluation in evaluations:
            if not evaluation.passed or evaluation.release.seeders <= 0:
                continue
            coverage = self._get_actionable_pack_coverage(
                evaluation, pack_eligible_seasons, all_requested_seasons
            )
            if coverage:
                candidates.append((evaluation, coverage))
        return candidates

    @staticmethod
    def _select_packs(
        candidates: Sequence[tuple[ReleaseEvaluation, set[int]]],
        covered_seasons: set[int],
        actionable_season_set: set[int],
    ) -> list[tuple[ReleaseEvaluation, set[int]]]:
        """Greedily pick packs that cover new seasons, updating ``covered_seasons``."""
        selected: list[tuple[ReleaseEvaluation, set[int]]] = []
        for evaluation, coverage in sorted(
            candidates, key=lambda item: (-len(item[1]), release_rank_key(item[0]))
        ):
            uncovered_coverage = coverage - covered_seasons
            if not uncovered_coverage:
                continue
            selected.append((evaluation, uncovered_coverage))
            covered_seasons.update(uncovered_coverage)
            if covered_seasons >= actionable_season_set:
                break
        return selected

    async def _get_db_episode_targets_for_season(
        self, request_id: int, season_number: int, *, actionable_only: bool
    ) -> list[int]:
        query = (
            select(Episode.episode_number)
            .join(Season, Episode.season_id == Season.id)
            .where(
                Season.request_id == request_id,
                Season.season_number == season_number,
                Episode.air_date.is_not(None),
                Episode.air_date <= date.today(),
            )
            .order_by(Episode.episode_number)
        )
        if actionable_only:
            query = query.where(Episode.status.not_in(tuple(ACTIONABLE_EXCLUDED_STATUSES)))
        result = await self.db.execute(query)
        return [row[0] for row in result.all()]

    @staticmethod
    def _scaled_progress(
        progress_callback: ProgressCallback | None,
        *,
        total: int,
        done_phase: str,
        base_percent: int,
        span_percent: int,
        subtitle_suffix: str,
    ) -> ProgressCallback:
        """Wrap a callback so each ``done_phase`` event advances a scaled percent counter."""
        completed = 0

        async def progress(payload: dict[str, Any]) -> None:
            nonlocal completed
            if progress_callback is None:
                return
            if payload.get("phase") == done_phase:
                completed += 1
                payload = dict(payload)
                payload["percent"] = int(base_percent + (completed / max(1, total)) * span_percent)
                payload["subtitle"] = f"{completed} of {total} {subtitle_suffix}."
            await progress_callback(payload)

        return progress

    async def _search_season_sweeps_and_evaluate(
        self,
        request: Request,
        rule_engine: RuleEngine,
        seasons: Sequence[int],
        progress_callback: ProgressCallback | None = None,
        cancellation_check: CancellationCheck | None = None,
    ) -> tuple[list[ReleaseEvaluation], list[str], set[str], int]:
        """Run one logical paginated season sweep per requested season and dedupe results."""
        if not seasons:
            return [], [], set(), 0

        logger.info(
            "TV season sweeps started: request_id=%s title=%s seasons=%s source=prowlarr",
            request.id,
            request.title,
            list(seasons),
        )
        if progress_callback is not None:
            await progress_callback(
                {
                    "phase": "season_sweeps",
                    "percent": 15,
                    "message": f"Searching {len(seasons)} requested season(s)…",
                    "subtitle": "One normalized season query per season.",
                }
            )

        season_progress = self._scaled_progress(
            progress_callback,
            total=len(seasons),
            done_phase="season_done",
            base_percent=15,
            span_percent=40,
            subtitle_suffix="season(s) searched",
        )

        async def run_season_sweep(season: int) -> ProwlarrSearchResult:
            if cancellation_check is not None and cancellation_check():
                return ProwlarrSearchResult(releases=[], query_time_ms=0)
            search_kwargs: dict[str, Any] = {
                "title": request.title,
                "season": season,
                "request_id": request.id,
            }
            if progress_callback:
                search_kwargs["progress_callback"] = season_progress
            if cancellation_check is not None:
                search_kwargs["cancellation_check"] = cancellation_check
            return await self.prowlarr.search_tv_season_sweep(**search_kwargs)

        search_results = await gather_limited(
            seasons,
            MAX_CONCURRENT_SEARCHES,
            run_season_sweep,
            return_exceptions=True,
        )

        evaluated_releases: list[ReleaseEvaluation] = []
        errors: list[str] = []
        seen_keys: set[str] = set()
        failed_queries = 0

        for season, search_result in zip(seasons, search_results, strict=False):
            if not isinstance(search_result, ProwlarrSearchResult) or search_result.failed:
                failed_queries += 1
            if isinstance(search_result, Exception):
                logger.warning(
                    "TV season sweep failed: request_id=%s season=%s error=%s",
                    request.id,
                    season,
                    search_result,
                )
                errors.append(str(search_result))
                continue
            if not isinstance(search_result, ProwlarrSearchResult):
                errors.append("Unexpected search result type")
                continue
            if search_result.error and not search_result.releases:
                logger.warning(
                    "TV season sweep error: request_id=%s season=%s error=%s",
                    request.id,
                    season,
                    search_result.error,
                )
                errors.append(search_result.error)

            logger.info(
                "TV season sweep loaded: request_id=%s title=%s season=%s count=%s page_count=%s hit_limit=%s source=%s",
                request.id,
                request.title,
                season,
                len(search_result.releases),
                search_result.page_count,
                search_result.hit_limit,
                search_result.source or "prowlarr",
            )

            for release in search_result.releases:
                if not self._matches_request_identity(request, release):
                    continue
                dedup_key = self._release_dedup_key(release)
                if dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)

                evaluation = rule_engine.evaluate(release)
                evaluated_releases.append(evaluation)

        if progress_callback is not None:
            await progress_callback(
                {
                    "phase": "evaluating",
                    "percent": 58,
                    "message": f"Evaluated {len(evaluated_releases)} unique season-sweep release(s).",
                    "subtitle": f"{sum(e.passed for e in evaluated_releases)} release(s) passed TV rules.",
                }
            )

        return evaluated_releases, errors, seen_keys, failed_queries

    async def _search_exact_episode_fallbacks_and_evaluate(
        self,
        request: Request,
        rule_engine: RuleEngine,
        targets: Sequence[tuple[int, int]],
        seen_keys: set[str],
        progress_callback: ProgressCallback | None = None,
        cancellation_check: CancellationCheck | None = None,
    ) -> tuple[list[ReleaseEvaluation], list[tuple[int, int, ReleaseEvaluation]], list[str]]:
        if not targets:
            return [], [], []

        semaphore = asyncio.Semaphore(MAX_CONCURRENT_EXACT_EPISODE_SEARCHES)
        if progress_callback is not None:
            await progress_callback(
                {
                    "phase": "exact_episode_searches",
                    "percent": 62,
                    "message": f"Searching exactly {len(targets)} targeted aired episode(s)…",
                    "subtitle": f"Concurrency limited to {MAX_CONCURRENT_EXACT_EPISODE_SEARCHES}.",
                }
            )

        fallback_progress = self._scaled_progress(
            progress_callback,
            total=len(targets),
            done_phase="exact_episode_search",
            base_percent=62,
            span_percent=15,
            subtitle_suffix="exact episode search(es) complete",
        )

        async def run_search(season: int, episode: int) -> ProwlarrSearchResult:
            async with semaphore:
                if cancellation_check is not None and cancellation_check():
                    return ProwlarrSearchResult(releases=[], query_time_ms=0)
                search_kwargs: dict[str, Any] = {
                    "title": request.title,
                    "season": season,
                    "episode": episode,
                    "request_id": request.id,
                }
                if progress_callback:
                    search_kwargs["progress_callback"] = fallback_progress
                return await self.prowlarr.search_tv_episode_exact(**search_kwargs)

        search_results = await asyncio.gather(
            *(run_search(season, episode) for season, episode in targets),
            return_exceptions=True,
        )

        evaluated_releases: list[ReleaseEvaluation] = []
        passing_releases: list[tuple[int, int, ReleaseEvaluation]] = []
        errors: list[str] = []
        seen_exact_target_keys: set[tuple[int, int, str]] = set()

        for (season, episode), search_result in zip(targets, search_results, strict=False):
            if isinstance(search_result, Exception):
                logger.warning(
                    "TV exact episode fallback failed: request_id=%s season=%s episode=%s error=%s",
                    request.id,
                    season,
                    episode,
                    search_result,
                )
                errors.append(str(search_result))
                continue
            if not isinstance(search_result, ProwlarrSearchResult):
                errors.append("Unexpected search result type")
                continue
            if search_result.error and not search_result.releases:
                errors.append(search_result.error)
                continue

            for release in search_result.releases:
                if not self._matches_request_identity(request, release):
                    continue
                dedup_key = self._release_dedup_key(release)
                is_exact_target_match = is_exact_single_episode_release(
                    release.title,
                    season,
                    episode,
                )
                already_seen = dedup_key in seen_keys
                if already_seen and not is_exact_target_match:
                    continue

                evaluation = rule_engine.evaluate(release)
                if not already_seen:
                    seen_keys.add(dedup_key)
                    evaluated_releases.append(evaluation)
                if not evaluation.passed or not is_exact_target_match:
                    continue
                exact_target_key = (season, episode, dedup_key)
                if exact_target_key in seen_exact_target_keys:
                    continue
                seen_exact_target_keys.add(exact_target_key)
                passing_releases.append((season, episode, evaluation))

        if progress_callback is not None:
            await progress_callback(
                {
                    "phase": "evaluating",
                    "percent": 78,
                    "message": f"Evaluated {len(evaluated_releases)} exact-episode fallback release(s).",
                    "subtitle": f"{len(passing_releases)} exact episode release(s) passed TV rules.",
                }
            )

        return evaluated_releases, passing_releases, errors

    async def _search_broad_tv_packs_and_evaluate(
        self,
        request: Request,
        rule_engine: RuleEngine,
        seen_keys: set[str],
        progress_callback: ProgressCallback | None = None,
    ) -> tuple[list[ReleaseEvaluation], list[str]]:
        search_result = await self.prowlarr.search_tv_packs_broad(
            title=request.title,
            request_id=request.id,
            progress_callback=progress_callback,
        )
        errors: list[str] = []
        if search_result.error and not search_result.releases:
            errors.append(search_result.error)

        evaluated_releases: list[ReleaseEvaluation] = []
        for release in search_result.releases:
            if not self._matches_request_identity(request, release):
                continue
            dedup_key = self._release_dedup_key(release)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            evaluation = rule_engine.evaluate(release)
            evaluated_releases.append(evaluation)
        return evaluated_releases, errors

    @staticmethod
    def _release_dedup_key(release: ProwlarrRelease) -> str:
        """Compute a deduplication key for a Prowlarr release."""
        if release.guid:
            return f"guid:{release.guid.lower()}"
        if release.info_hash:
            return f"ih:{release.info_hash.lower()}"
        return f"t:{release.title.lower()}|i:{release.indexer.lower()}|s:{release.size}"

    @staticmethod
    def _exact_episode_bucket_counts(
        evaluations: Sequence[ReleaseEvaluation], requested_seasons: Sequence[int]
    ) -> dict[int, int]:
        counts: Counter[int] = Counter()
        requested_season_set = set(requested_seasons)
        for evaluation in evaluations:
            coverage = cached_parse_release_coverage(evaluation.release.title)
            season = coverage.season_number
            episode = coverage.episode_number
            if season is None or episode is None or season not in requested_season_set:
                continue
            if is_exact_single_episode_release(evaluation.release.title, season, episode):
                counts[season] += 1
        return {season: counts.get(season, 0) for season in requested_seasons}

    async def _recompute_tv_statuses(self, request: Request) -> None:
        """Recompute Season.status and Request.status from episode ground truth."""
        all_episodes: list[Episode] = []
        for season in request.seasons:
            season_episodes = list(season.episodes)
            season.status = derive_season_status(season_episodes)
            all_episodes.extend(season_episodes)

        request.status = derive_request_status_from_episodes(all_episodes)

    async def _publish_result_batch(
        self,
        request_id: int,
        evaluations: Sequence[ReleaseEvaluation],
        changed_count: int,
        progress_callback: ProgressCallback | None,
    ) -> None:
        """Make a discovered batch visible before notifying an SSE consumer.

        Selection and history bookkeeping still run against the complete result
        set below.  This early persistence is intentionally limited to the
        cache rows, whose upsert semantics preserve final deduplication.
        """
        if not changed_count:
            return
        await store_search_results(self.db, request_id, list(evaluations), purge_stale=False)
        if progress_callback is not None:
            await progress_callback(
                {
                    "phase": "results_updated",
                    "request_id": request_id,
                    "changed_count": changed_count,
                }
            )

    async def process_request(
        self,
        request_id: int,
        progress_callback: ProgressCallback | None = None,
        search_mode: str = "new",
        cancellation_check: CancellationCheck | None = None,
        automatic: bool = False,
    ) -> dict:
        """
        Process a TV request search.

        Args:
            request_id: The ID of the request to search.
            search_mode: "new" targets missing/actionable aired episodes; "full"
                refreshes all aired exact episode results plus one broad TV pack query.
            automatic: Background run. Limits the indexer queries (older items take
                turns by ``retry_count``) and skips episodes a staged torrent covers.
        """
        result = await self.db.execute(
            select(Request)
            .where(Request.id == request_id)
            .options(selectinload(Request.seasons).selectinload(Season.episodes))
        )
        request = result.scalar_one_or_none()

        if not request:
            return {"status": "error", "message": "Request not found"}

        if request.media_type != MediaType.TV:
            return {"status": "error", "message": "Request is not TV type"}

        # Log search start but don't set Request.status — it's derived from episodes
        logger.info(
            "TV search started: request_id=%s title=%s tvdb_id=%s",
            request.id,
            request.title,
            request.tvdb_id,
        )
        history = SearchHistoryService(self.db)
        search_run = await history.start_run(
            request.id,
            trigger="automatic",
            source="prowlarr",
            search_mode=search_mode,
            scope={
                "media_type": "tv",
                "tvdb_id": request.tvdb_id,
                "search_episodes": True,
            },
        )
        await self.db.commit()
        if progress_callback is not None:
            await progress_callback(
                {
                    "phase": "starting",
                    "percent": 5,
                    "message": f"Starting TV {'Full search' if search_mode == 'full' else 'Search for new'} for {request.title}…",
                    "subtitle": "Preparing requested seasons and episodes.",
                }
            )

        all_requested_seasons = {s.season_number for s in request.seasons}
        # Read before staging resets the counter.
        turn = request.retry_count
        staged_ids = await get_staged_episode_ids(self.db, request.id) if automatic else set()
        full_search = search_mode == "full"
        requested_seasons, requested_episodes = self._get_loaded_episode_targets(
            request, actionable_only=not full_search, excluded_ids=staged_ids
        )
        actionable_seasons, actionable_episodes = self._get_loaded_episode_targets(
            request, actionable_only=True, excluded_ids=staged_ids
        )
        staged_seasons = {
            season.season_number
            for season in request.seasons
            if any(episode.id in staged_ids for episode in season.episodes)
        }
        pack_eligible_seasons = [
            season
            for season in self._get_pack_eligible_seasons(request)
            if season not in staged_seasons
        ]
        requested_seasons = self._get_sweep_seasons(requested_seasons, requested_episodes)

        logger.info(
            "TV search parsed request: request_id=%s seasons=%s episodes_by_season=%s",
            request.id,
            requested_seasons,
            requested_episodes,
        )
        if progress_callback is not None:
            episode_count = sum(len(episodes) for episodes in requested_episodes.values())
            mode_label = "Full search" if full_search else "Search for new"
            await progress_callback(
                {
                    "phase": "searching",
                    "percent": 10,
                    "message": f"{mode_label}: found exactly {episode_count} aired episode(s) across {len(requested_seasons)} season(s) to search.",
                    "subtitle": "Checking season-pack candidates before exact episode fallback.",
                }
            )

        rule_engine = await self._get_rule_engine()

        if request.tvdb_id is None:
            logger.warning("TV request %s has no TVDB ID", request_id)
            await history.fail_run(search_run, "No TVDB ID available for TV show")
            return {"status": "error", "message": "No TVDB ID available for TV show"}

        if not request.seasons:
            await history.fail_run(search_run, "No seasons specified")
            return {"status": "error", "message": "No seasons specified"}
        if not requested_seasons:
            await self._recompute_tv_statuses(request)
            await self.db.commit()
            await history.finalize_run(
                search_run,
                outcome=request.status.value,
            )
            return {
                "status": request.status.value,
                "selected_releases": [],
                "message": "No unresolved aired episodes remain.",
            }

        all_evaluated_releases: list[ReleaseEvaluation] = []
        all_search_errors: list[str] = []
        passing_pack_count = 0
        episode_evaluations: list[tuple[int, int, ReleaseEvaluation]] = []

        all_selected_releases: list[ReleaseEvaluation] = []
        selected_pack_releases: list[tuple[ReleaseEvaluation, set[int]]] = []
        covered_seasons: set[int] = set()

        seen_keys: set[str] = set()
        actionable_target_keys = {
            (season, episode)
            for season, episodes in actionable_episodes.items()
            for episode in episodes
        }
        requested_episode_targets: dict[int, list[int]] = {}
        for season in requested_seasons:
            targets = requested_episodes.get(season)
            if targets is None:
                targets = await self._get_db_episode_targets_for_season(
                    request.id, season, actionable_only=not full_search
                )
                targets = targets[: self._settings.max_episode_discovery]
            requested_episode_targets[season] = targets

        exact_targets = sorted(
            (season, episode)
            for season, episodes in requested_episode_targets.items()
            for episode in episodes
        )
        best_episodes_by_key: dict[tuple[int, int], ReleaseEvaluation] = {}
        failed_queries = 0

        pack_candidates: list[tuple[ReleaseEvaluation, set[int]]] = []
        actionable_season_set = set(actionable_seasons)
        pack_eligible_season_set = set(pack_eligible_seasons)

        async def ingest_pack_batch(
            pack_evaluations: list[ReleaseEvaluation], pack_errors: list[str]
        ) -> int:
            """Record a pack search batch and return its number of passing pack candidates."""
            all_evaluated_releases.extend(pack_evaluations)
            await apply_dispositions(self.db, request, pack_evaluations)
            all_search_errors.extend(pack_errors)
            await self._publish_result_batch(
                request.id, all_evaluated_releases, len(pack_evaluations), progress_callback
            )
            new_candidates = self._collect_pack_candidates(
                pack_evaluations, pack_eligible_season_set, all_requested_seasons
            )
            pack_candidates.extend(new_candidates)
            return len(new_candidates)

        def select_packs() -> None:
            for evaluation, uncovered_coverage in self._select_packs(
                pack_candidates, covered_seasons, actionable_season_set
            ):
                selected_pack_releases.append((evaluation, uncovered_coverage))
                all_selected_releases.append(evaluation)

        truncated = False
        full_pass_runs = 1
        season_queries: list[int] = []
        if not full_search and pack_eligible_seasons:
            season_queries = [s for s in requested_seasons if s in pack_eligible_season_set]
            if automatic:
                window = self._rotating_window(
                    sorted(season_queries, reverse=True),
                    MAX_AUTOMATIC_SEASON_QUERIES,
                    ALWAYS_SEARCHED_SEASONS,
                    turn,
                )
                truncated = len(window) < len(season_queries)
                full_pass_runs = self._runs_for_full_pass(
                    len(season_queries), MAX_AUTOMATIC_SEASON_QUERIES, ALWAYS_SEARCHED_SEASONS
                )
                season_queries = window
            (
                pack_evaluations,
                pack_errors,
                seen_keys,
                failed_queries,
            ) = await self._search_season_sweeps_and_evaluate(
                request,
                rule_engine,
                season_queries,
                progress_callback=progress_callback,
                cancellation_check=cancellation_check,
            )
            passing_pack_count += await ingest_pack_batch(pack_evaluations, pack_errors)

        select_packs()

        exact_targets = [target for target in exact_targets if target[0] not in covered_seasons]
        uncovered_episode_target_keys = set(exact_targets)
        if automatic:
            air_dates = {
                (season.season_number, episode.episode_number): episode.air_date
                for season in request.seasons
                for episode in season.episodes
            }
            exact_limit = MAX_AUTOMATIC_QUERIES - len(season_queries)
            full_pass_runs = max(
                full_pass_runs,
                self._runs_for_full_pass(len(exact_targets), exact_limit, ALWAYS_SEARCHED_EPISODES),
            )
            window = self._rotating_window(
                sorted(
                    exact_targets,
                    key=lambda target: (air_dates.get(target) or date.min, target),
                    reverse=True,
                ),
                exact_limit,
                ALWAYS_SEARCHED_EPISODES,
                turn,
            )
            truncated = truncated or len(window) < len(exact_targets)
            exact_targets = window
        exact_errors: list[str] = []
        if exact_targets:
            (
                exact_evaluations,
                exact_candidates,
                exact_errors,
            ) = await self._search_exact_episode_fallbacks_and_evaluate(
                request,
                rule_engine,
                exact_targets,
                seen_keys,
                progress_callback=progress_callback,
                cancellation_check=cancellation_check,
            )
            all_evaluated_releases.extend(exact_evaluations)
            await apply_dispositions(self.db, request, exact_evaluations)
            fallback_evaluations = apply_episode_size_fallback(exact_evaluations, rule_engine)
            fallback_by_release = {id(item.release): item for item in fallback_evaluations}
            exact_candidates = [
                (season, episode, fallback_by_release.get(id(evaluation.release), evaluation))
                for season, episode, evaluation in exact_candidates
            ]
            all_search_errors.extend(exact_errors)
            await self._publish_result_batch(
                request.id, all_evaluated_releases, len(exact_evaluations), progress_callback
            )
            episode_evaluations.extend(exact_candidates)
            for season, episode, evaluation in exact_candidates:
                if not evaluation.passed:
                    continue
                if evaluation.release.seeders <= 0:
                    continue
                key = (season, episode)
                if key not in actionable_target_keys:
                    continue
                existing = best_episodes_by_key.get(key)
                if existing is None or release_rank_key(evaluation) < release_rank_key(existing):
                    best_episodes_by_key[key] = evaluation

        if (
            full_search
            and pack_eligible_seasons
            and not (cancellation_check is not None and cancellation_check())
        ):
            if progress_callback is not None:
                await progress_callback(
                    {
                        "phase": "broad_tv_pack_search_starting",
                        "percent": 79,
                        "message": "Running one broad TV pack query for Full search…",
                        "subtitle": "Searching TV categories by show title for season, multi-season, and complete-series packs.",
                    }
                )
            (
                pack_evaluations,
                pack_errors,
            ) = await self._search_broad_tv_packs_and_evaluate(
                request,
                rule_engine,
                seen_keys,
                progress_callback=progress_callback,
            )
            passing_pack_count += await ingest_pack_batch(pack_evaluations, pack_errors)
            select_packs()

        for key, evaluation in best_episodes_by_key.items():
            if key[0] not in covered_seasons:
                all_selected_releases.append(evaluation)

        selected_episode_keys = set(best_episodes_by_key)
        logger.info(
            "TV selected episode coverage summary: request_id=%s requested_uncovered_episode_keys=%s selected_episode_keys=%s missing_episode_keys=%s covered_seasons=%s selected_pack_count=%s",
            request.id,
            sorted(uncovered_episode_target_keys),
            sorted(selected_episode_keys),
            sorted(uncovered_episode_target_keys - selected_episode_keys),
            sorted(covered_seasons),
            len(selected_pack_releases),
        )

        logger.info(
            "TV exact episode fallback merge summary: request_id=%s fallback_target_count=%s fallback_release_count=%s final_result_count=%s exact_episode_bucket_counts=%s source=prowlarr",
            request.id,
            len(exact_targets),
            len(all_evaluated_releases),
            len(all_evaluated_releases),
            self._exact_episode_bucket_counts(all_evaluated_releases, requested_seasons),
        )

        logger.info(
            "TV search completed: request_id=%s title=%s total_results=%s passing_packs=%s passing_episodes=%s errors=%s source=prowlarr",
            request.id,
            request.title,
            len(all_evaluated_releases),
            passing_pack_count,
            len(episode_evaluations),
            len(all_search_errors),
        )

        await ActivityLogService(self.db).log(
            EventType.RULE_EVALUATION,
            request_id=request_id,
            details={
                "evaluated": len(all_evaluated_releases),
                "passed_packs": passing_pack_count,
                "passed_episodes": len(episode_evaluations),
                "search_errors": len(all_search_errors),
            },
        )

        if progress_callback is not None:
            await progress_callback(
                {
                    "phase": "storing",
                    "percent": 84,
                    "message": f"Storing {len(all_evaluated_releases)} evaluated release(s)…",
                    "subtitle": f"{passing_pack_count} pack(s), {len(episode_evaluations)} episode release(s) passed.",
                }
            )

        # Nothing came back because the queries failed, not because nothing exists.
        query_count = len(season_queries) + len(exact_targets)
        search_failed = (
            not all_evaluated_releases
            and query_count > 0
            and failed_queries + len(exact_errors) == query_count
        )

        stored_releases_by_key = await store_search_results(
            self.db,
            request.id,
            all_evaluated_releases,
            # A partial run must not drop results it did not search for again.
            purge_stale=not (truncated or search_failed),
        )
        await record_rule_outcomes(
            self.db,
            request_id=request.id,
            evaluations=all_evaluated_releases,
            stored_releases_by_key=stored_releases_by_key,
        )
        await self.db.commit()

        search_cancelled = cancellation_check is not None and cancellation_check()

        async def finish(
            *,
            outcome: str | None,
            message: str,
            cancelled: bool | None = None,
            status: str | None = None,
        ) -> dict:
            """Recompute statuses, commit, finalize the run, and build a no-selection result."""
            await self._recompute_tv_statuses(request)
            await self.db.commit()
            await history.finalize_run(
                search_run,
                evaluations=all_evaluated_releases,
                stored_releases_by_key=stored_releases_by_key,
                failures=all_search_errors,
                outcome=request.status.value if outcome is None else outcome,
            )
            response: dict[str, Any] = {
                "status": request.status.value if status is None else status,
                "selected_releases": [],
                "message": message,
            }
            if cancelled is not None:
                response["cancelled"] = cancelled
            return response

        if full_search and not actionable_target_keys and not actionable_seasons:
            return await finish(
                outcome="cancelled" if search_cancelled else None,
                message=(
                    "Search cancelled; completed results were retained."
                    if search_cancelled
                    else "Full search refreshed aired episode results; no actionable episodes remain."
                ),
                cancelled=search_cancelled,
            )

        if progress_callback is not None:
            await progress_callback(
                {
                    "phase": "selecting",
                    "percent": 90,
                    "message": f"Selecting from {len(all_selected_releases)} passing release(s)…",
                    "subtitle": "Applying auto-stage/select rules.",
                }
            )

        if all_selected_releases:
            stored_releases: list[Release] = []
            seen_selected_keys: set[str] = set()
            for evaluation in all_selected_releases:
                selected_key = get_release_persistence_key(
                    title=evaluation.release.title,
                    info_hash=evaluation.release.info_hash,
                )
                if selected_key in seen_selected_keys:
                    continue
                seen_selected_keys.add(selected_key)

                stored_release = stored_releases_by_key.get(selected_key)
                if stored_release is None:
                    logger.warning(
                        "Selected TV release missing after persistence: request_id=%s title=%s info_hash=%s",
                        request.id,
                        evaluation.release.title,
                        evaluation.release.info_hash,
                    )
                    continue
                stored_releases.append(stored_release)

            logger.info(
                "TV selected releases: request_id=%s count=%s releases=%s",
                request.id,
                len(all_selected_releases),
                [e.release.title for e in all_selected_releases],
            )

            action_result = await StagingService(self.db).use_releases(
                request,
                stored_releases,
                selection_source="rule",
            )

            await ActivityLogService(self.db).log(
                EventType.RELEASE_STAGED,
                request_id=request_id,
                details={
                    "release_count": len(all_selected_releases),
                    "titles": [e.release.title for e in all_selected_releases[:5]],
                    "action": action_result.get("status"),
                },
            )
            log_evaluations(
                request=request,
                event_type="rule_accept",
                outcome=str(action_result.get("status") or "selected"),
                evaluations=all_evaluated_releases,
                selected=all_selected_releases,
                failures=[{"reason": error, "category": "failure"} for error in all_search_errors],
                counts={
                    "evaluated": len(all_evaluated_releases),
                    "selected": len(all_selected_releases),
                    "passed_packs": passing_pack_count,
                    "passed_episodes": len(episode_evaluations),
                    "search_errors": len(all_search_errors),
                },
                indexer_stats=dict(Counter(e.release.indexer for e in all_evaluated_releases)),
                search_context={
                    "media_type": "tv",
                    "tvdb_id": request.tvdb_id,
                    "search_mode": search_mode,
                    "search_episodes": True,
                    "requested_seasons": requested_seasons,
                    "requested_episodes": requested_episodes,
                    "covered_seasons": sorted(covered_seasons),
                },
            )
            await history.finalize_run(
                search_run,
                evaluations=all_evaluated_releases,
                stored_releases_by_key=stored_releases_by_key,
                winners=all_selected_releases,
                failures=all_search_errors,
                outcome=(
                    "cancelled"
                    if search_cancelled
                    else str(action_result.get("status") or "selected")
                ),
                counts=history.summarize_counts(
                    all_evaluated_releases,
                    staged=len(all_selected_releases)
                    if action_result.get("status") == "staged"
                    else 0,
                    sent=len(all_selected_releases)
                    if action_result.get("status") in {"downloading", "completed"}
                    else 0,
                    extra={
                        "passed_packs": passing_pack_count,
                        "passed_episodes": len(episode_evaluations),
                    },
                ),
            )

            return {
                "status": action_result["status"],
                "selected_releases": [
                    {
                        "title": e.release.title,
                        "score": e.total_score,
                        "download_url": e.release.download_url,
                        "magnet_url": e.release.magnet_url,
                    }
                    for e in all_selected_releases
                ],
                "message": (
                    f"Search cancelled; completed results were retained. {action_result['message']}"
                    if search_cancelled
                    else action_result["message"]
                ),
                "cancelled": search_cancelled,
            }

        if search_cancelled:
            return await finish(
                outcome="cancelled",
                message="Search cancelled; completed results were retained.",
                cancelled=True,
            )

        # ── No releases passed ────────────────────────────────────────
        active_stage_result = await self.db.execute(
            select(StagedTorrent).where(
                StagedTorrent.request_id == request.id,
                StagedTorrent.status.in_(("staged", "approved")),
            )
        )
        active_stages = list(active_stage_result.scalars().all())
        if active_stages:
            # Derive request status from episodes (stage may already be reflected)
            return await finish(
                outcome="staged",
                message="Active staged selection preserved.",
                status="staged",
            )

        # No releases passed and no active stages — derive PENDING
        await self._recompute_tv_statuses(request)
        await self.db.commit()

        rejection_reasons = []
        for e in all_evaluated_releases:
            if e.rejection_reason:
                rejection_reasons.append(e.rejection_reason)

        all_errors = list(set(all_search_errors))
        error_msg = (
            "; ".join(set(rejection_reasons))[:500]
            if rejection_reasons
            else "All releases rejected by rules"
        )
        if all_errors:
            error_msg = f"Search errors: {'; '.join(all_errors)[:200]}. {error_msg}"
        if search_failed:
            error_msg = f"Prowlarr search failed: {'; '.join(all_errors)}"

        logger.info(
            "TV search rejected all releases: request_id=%s evaluated=%s rejection_reasons=%s search_errors=%s",
            request.id,
            len(all_evaluated_releases),
            list(set(rejection_reasons))[:5],
            len(all_errors),
        )

        await PendingQueueService(self.db).add_to_queue(request.id, error_message=error_msg)
        log_evaluations(
            request=request,
            event_type="all_rejected",
            outcome="pending",
            evaluations=all_evaluated_releases,
            failures=[
                {"reason": reason, "category": "failure"}
                for reason in sorted(set(rejection_reasons))
            ]
            + [{"reason": error, "category": "failure"} for error in all_errors],
            counts={
                "evaluated": len(all_evaluated_releases),
                "selected": 0,
                "passed_packs": passing_pack_count,
                "passed_episodes": len(episode_evaluations),
                "search_errors": len(all_search_errors),
            },
            indexer_stats=dict(Counter(e.release.indexer for e in all_evaluated_releases)),
            search_context={
                "media_type": "tv",
                "tvdb_id": request.tvdb_id,
                "search_mode": search_mode,
                "search_episodes": True,
                "requested_seasons": requested_seasons,
                "requested_episodes": requested_episodes,
                "covered_seasons": sorted(covered_seasons),
            },
        )
        await history.finalize_run(
            search_run,
            evaluations=all_evaluated_releases,
            stored_releases_by_key=stored_releases_by_key,
            failures=[
                {"reason": reason, "category": "failure"}
                for reason in sorted(set(rejection_reasons))
            ]
            + [{"reason": error, "category": "failure"} for error in all_errors],
            outcome="pending",
            counts=history.summarize_counts(
                all_evaluated_releases,
                extra={
                    "passed_packs": passing_pack_count,
                    "passed_episodes": len(episode_evaluations),
                    "search_errors": len(all_search_errors),
                },
            ),
        )

        return {
            "status": "pending",
            "message": f"No releases passed rules. {len(all_evaluated_releases)} releases evaluated.",
            "rejection_reasons": list(set(rejection_reasons))[:5],
            "search_errors": all_errors,
            "search_failed": search_failed,
            "full_pass_runs": full_pass_runs,
        }

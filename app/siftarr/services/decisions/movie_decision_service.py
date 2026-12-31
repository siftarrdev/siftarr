import logging
from collections import Counter

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.siftarr.models.activity_log import EventType
from app.siftarr.models.request import MediaType, Request, RequestStatus
from app.siftarr.services.decisions.decision_pipeline import (
    collect_rejection_reasons,
    get_best_passing,
)
from app.siftarr.services.decisions.rule_engine import (
    RuleEngine,
)
from app.siftarr.services.decisions.rule_engine_provider import get_rule_engine
from app.siftarr.services.integrations.prowlarr_service import ProwlarrService
from app.siftarr.services.integrations.qbittorrent_service import QbittorrentService
from app.siftarr.services.lifecycle.activity_log_service import ActivityLogService
from app.siftarr.services.lifecycle.pending_queue_service import PendingQueueService
from app.siftarr.services.releases.release_parser import movie_release_identity_rejection_reason
from app.siftarr.services.releases.release_storage import (
    get_release_persistence_key,
    store_search_results,
)
from app.siftarr.services.releases.release_validation_service import apply_dispositions
from app.siftarr.services.releases.staging_service import StagingService
from app.siftarr.services.search_history_service import SearchHistoryService
from app.siftarr.services.staging_decision_log import log_evaluations
from app.siftarr.services.stats_metrics_service import record_rule_outcomes

logger = logging.getLogger(__name__)


class MovieDecisionService:
    """
    Service for making download decisions for movie requests.

    Workflow:
    1. Search via Prowlarr with TMDB ID
    2. Run all releases through RuleEngine
    3. Pick highest scoring release that passes all filters
    4. Send to qBittorrent (or staging)
    5. If none pass → add to pending queue
    """

    def __init__(
        self,
        db: AsyncSession,
        prowlarr: ProwlarrService,
        qbittorrent: QbittorrentService,
    ) -> None:
        self.db = db
        self.prowlarr = prowlarr
        self.qbittorrent = qbittorrent

    async def _get_rule_engine(self) -> RuleEngine:
        """Get configured rule engine from database rules (cached per media type)."""
        return await get_rule_engine(self.db, MediaType.MOVIE.value)

    async def process_request(self, request_id: int) -> dict:
        """Process a movie request; see ``_process_request``.

        A search that raises or is cancelled still finalizes its search run.
        """
        self._run_id: int | None = None
        try:
            return await self._process_request(request_id)
        except BaseException as exc:
            if self._run_id is not None:
                await SearchHistoryService(self.db).abandon_run(self._run_id, exc)
            raise

    async def _process_request(self, request_id: int) -> dict:
        """
        Process a movie request through the decision workflow.

        Returns:
            Dict with status, selected release, and any errors
        """
        logger.info("Processing movie request: request_id=%s", request_id)

        result = await self.db.execute(select(Request).where(Request.id == request_id))
        request = result.scalar_one_or_none()

        if not request:
            logger.warning("Movie request not found: request_id=%s", request_id)
            return {"status": "error", "message": "Request not found"}

        if request.media_type != MediaType.MOVIE:
            logger.warning("Request %s is not movie type", request_id)
            return {"status": "error", "message": "Request is not movie type"}

        request.status = RequestStatus.SEARCHING
        history = SearchHistoryService(self.db)
        search_run = await history.start_run(
            request.id,
            trigger="automatic",
            source="prowlarr",
            search_mode="movie",
            scope={"media_type": "movie", "tmdb_id": request.tmdb_id, "year": request.year},
        )
        self._run_id = search_run.id
        await self.db.commit()

        logger.info(
            "Movie search started: request_id=%s title=%s tmdb_id=%s year=%s",
            request.id,
            request.title,
            request.tmdb_id,
            request.year,
        )

        rule_engine = await self._get_rule_engine()

        if request.tmdb_id is None:
            request.status = RequestStatus.PENDING
            await history.fail_run(search_run, "No TMDB ID available for movie")
            await PendingQueueService(self.db).add_to_queue(
                request.id, error_message="No TMDB ID available for movie"
            )
            logger.warning("Movie request %s has no TMDB ID", request_id)
            return {"status": "error", "message": "No TMDB ID available for movie"}

        search_result = await self.prowlarr.search_by_tmdbid(
            tmdbid=request.tmdb_id,
            title=request.title,
            year=request.year,
        )

        logger.info(
            "Movie search response: request_id=%s total_releases=%s query_time_ms=%s error=%s",
            request_id,
            len(search_result.releases),
            search_result.query_time_ms,
            search_result.error,
        )

        if search_result.error:
            request.status = RequestStatus.PENDING
            await self.db.commit()
            await PendingQueueService(self.db).add_to_queue(
                request.id,
                error_message=f"Prowlarr search failed: {search_result.error}",
            )
            log_evaluations(
                request=request,
                event_type="search_failed",
                outcome="pending",
                evaluations=[],
                failures=[{"reason": search_result.error, "category": "failure"}],
                counts={"search_results": 0, "evaluated": 0, "passed": 0},
                indexer_stats={},
                search_context={"media_type": "movie", "tmdb_id": request.tmdb_id},
            )
            await history.finalize_run(
                search_run,
                failures=[search_result.error],
                outcome="pending",
                status="completed",
                error=search_result.error,
            )
            return {
                "status": "pending",
                "message": f"Search failed: {search_result.error}, added to pending queue",
                "search_failed": search_result.error,
            }

        if search_result.releases:
            indexer_counts: dict[str, int] = {}
            for r in search_result.releases:
                indexer_counts[r.indexer] = indexer_counts.get(r.indexer, 0) + 1
            logger.debug(
                "Movie search release breakdown: request_id=%s indexers=%s",
                request_id,
                indexer_counts,
            )

        if not search_result.releases:
            request.status = RequestStatus.PENDING
            await self.db.commit()

            await PendingQueueService(self.db).add_to_queue(
                request.id, error_message="No releases found"
            )
            log_evaluations(
                request=request,
                event_type="no_results",
                outcome="pending",
                evaluations=[],
                failures=[{"reason": "No releases found", "category": "failure"}],
                counts={"search_results": 0, "evaluated": 0, "passed": 0},
                indexer_stats={},
                search_context={"media_type": "movie", "tmdb_id": request.tmdb_id},
            )
            await history.finalize_run(
                search_run,
                failures=["No releases found"],
                outcome="pending",
                status="completed",
            )

            logger.info(
                "Movie search found no releases: request_id=%s added_to_pending_queue",
                request_id,
            )
            return {
                "status": "pending",
                "message": "No releases found in Prowlarr, added to pending queue",
            }

        all_evaluated = []
        for release in search_result.releases:
            evaluation = rule_engine.evaluate(release)
            identity_rejection = movie_release_identity_rejection_reason(
                request_title=request.title,
                request_year=request.year,
                release_title=release.title,
            )
            if identity_rejection:
                evaluation.passed = False
                evaluation.rejection_reason = identity_rejection
            all_evaluated.append(evaluation)
        await apply_dispositions(self.db, request, all_evaluated)
        stored_releases_by_key = await store_search_results(self.db, request.id, all_evaluated)
        await record_rule_outcomes(
            self.db,
            request_id=request.id,
            evaluations=all_evaluated,
            stored_releases_by_key=stored_releases_by_key,
        )
        await self.db.commit()

        best = get_best_passing(
            [evaluation for evaluation in all_evaluated if evaluation.release.seeders > 0]
        )

        logger.info(
            "Movie rule evaluation: request_id=%s evaluated=%s passed=%s",
            request_id,
            len(all_evaluated),
            len([e for e in all_evaluated if e.passed]),
        )

        await ActivityLogService(self.db).log(
            EventType.RULE_EVALUATION,
            request_id=request_id,
            details={
                "evaluated": len(all_evaluated),
                "passed": len([e for e in all_evaluated if e.passed]),
                "best_score": best.total_score if best else None,
            },
        )

        if best:
            logger.info(
                "Movie selected release: request_id=%s title=%s score=%s indexer=%s size=%s",
                request_id,
                best.release.title,
                best.total_score,
                best.release.indexer,
                best.release.size,
            )

            stored_release = stored_releases_by_key.get(
                get_release_persistence_key(
                    title=best.release.title,
                    info_hash=best.release.info_hash,
                )
            )
            action_result = await StagingService(self.db).use_releases(
                request,
                [stored_release] if stored_release else [],
                selection_source="rule",
            )

            await ActivityLogService(self.db).log(
                EventType.RELEASE_STAGED,
                request_id=request_id,
                details={
                    "title": best.release.title,
                    "score": best.total_score,
                    "indexer": best.release.indexer,
                    "size": best.release.size,
                    "action": action_result.get("status"),
                },
            )
            log_evaluations(
                request=request,
                event_type="rule_accept",
                outcome=str(action_result.get("status") or "selected"),
                evaluations=all_evaluated,
                selected=[best],
                counts={
                    "search_results": len(search_result.releases),
                    "evaluated": len(all_evaluated),
                    "passed": len([e for e in all_evaluated if e.passed]),
                },
                indexer_stats=dict(Counter(r.indexer for r in search_result.releases)),
                search_context={
                    "media_type": "movie",
                    "tmdb_id": request.tmdb_id,
                    "year": request.year,
                },
            )
            await history.finalize_run(
                search_run,
                evaluations=all_evaluated,
                stored_releases_by_key=stored_releases_by_key,
                winners=[best],
                outcome=str(action_result.get("status") or "selected"),
                counts=history.summarize_counts(
                    all_evaluated,
                    staged=1 if action_result.get("status") == "staged" else 0,
                    sent=1 if action_result.get("status") in {"downloading", "completed"} else 0,
                ),
            )

            return {
                "status": action_result["status"],
                "selected_release": {
                    "title": best.release.title,
                    "score": best.total_score,
                    "size": best.release.size,
                    "indexer": best.release.indexer,
                    "download_url": best.release.download_url,
                    "magnet_url": best.release.magnet_url,
                },
                "message": action_result["message"],
            }

        request.status = RequestStatus.PENDING
        await self.db.commit()

        rejection_reasons = collect_rejection_reasons(all_evaluated)

        await PendingQueueService(self.db).add_to_queue(
            request.id,
            error_message="; ".join(set(rejection_reasons))[:500]
            if rejection_reasons
            else "All releases rejected by rules",
        )
        log_evaluations(
            request=request,
            event_type="all_rejected",
            outcome="pending",
            evaluations=all_evaluated,
            failures=[
                {"reason": reason, "category": "failure"}
                for reason in sorted(set(rejection_reasons))
            ],
            counts={
                "search_results": len(search_result.releases),
                "evaluated": len(all_evaluated),
                "passed": 0,
            },
            indexer_stats=dict(Counter(r.indexer for r in search_result.releases)),
            search_context={
                "media_type": "movie",
                "tmdb_id": request.tmdb_id,
                "year": request.year,
            },
        )
        await history.finalize_run(
            search_run,
            evaluations=all_evaluated,
            stored_releases_by_key=stored_releases_by_key,
            failures=[
                {"reason": reason, "category": "failure"}
                for reason in sorted(set(rejection_reasons))
            ],
            outcome="pending",
        )

        logger.info(
            "Movie search rejected all releases: request_id=%s evaluated=%s rejection_reasons=%s",
            request_id,
            len(all_evaluated),
            list(set(rejection_reasons))[:5],
        )

        return {
            "status": "pending",
            "message": f"No releases passed rules. {len(search_result.releases)} releases evaluated.",
            "rejection_reasons": list(set(rejection_reasons))[:5],
        }

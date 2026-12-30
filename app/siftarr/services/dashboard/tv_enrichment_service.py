"""TV season/episode enrichment for dashboard detail responses."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import BackgroundTasks
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.siftarr.models.download_health import HEALTH_STATUS_MISSING, DownloadHealth
from app.siftarr.models.request import RequestStatus
from app.siftarr.models.search_history import SearchRun
from app.siftarr.models.staged_torrent import STAGED_STATUS_APPROVED, STAGED_STATUS_STAGED
from app.siftarr.services.dashboard.dashboard_service import DashboardTVDetails
from app.siftarr.services.dashboard.tv_details_service import (
    compute_sync_metadata,
    count_request_episode_states,
    load_tv_seasons_with_episodes,
)
from app.siftarr.services.lifecycle.download_health_service import DownloadHealthService
from app.siftarr.services.releases.release_parser import cached_parse_release_coverage
from app.siftarr.services.releases.release_serializers import (
    apply_known_season_metadata,
    scope_to_episode_set,
)
from app.siftarr.services.releases.release_storage import get_release_persistence_key
from app.siftarr.services.utils.type_utils import coerce_int_list

logger = logging.getLogger(__name__)

# search_runs.search_mode of a single-episode search.
EPISODE_SEARCH_MODE = "episode"
# A search still "running" after this long was interrupted, e.g. by a restart.
_STALE_SEARCH_AFTER = timedelta(minutes=15)
_DEAD_QBIT_STATES = ("error", "missingFiles")


async def live_approved_torrents(
    db: AsyncSession, torrents: list[dict[str, object]]
) -> list[dict[str, object]]:
    """Return approved torrents that are not known to be missing or errored in qBittorrent."""
    approved = [t for t in torrents if t.get("status") == STAGED_STATUS_APPROVED]
    ids = [t["id"] for t in approved if isinstance(t.get("id"), int)]
    if not ids:
        return approved
    result = await db.execute(
        select(DownloadHealth.staged_torrent_id).where(
            DownloadHealth.staged_torrent_id.in_(ids),
            or_(
                DownloadHealth.status == HEALTH_STATUS_MISSING,
                DownloadHealth.last_state.in_(_DEAD_QBIT_STATES),
            ),
        )
    )
    dead = set(result.scalars().all())
    return [t for t in approved if t.get("id") not in dead]


def approved_covers_episode(
    torrents: list[dict[str, object]],
    season_number: int,
    episode_number: int,
    known_season_numbers: list[int],
) -> bool:
    """Return whether an approved torrent is known to contain this episode.

    Unlike the staged overlay, an unresolved scope covers nothing.
    """
    for torrent in torrents:
        title = torrent.get("title")
        if isinstance(title, str):
            coverage = cached_parse_release_coverage(title)
            if coverage.episode_number is not None:
                # Multi-episode releases have a season-pack scope; read the numbers.
                if coverage.season_number == season_number and (
                    episode_number
                    in DownloadHealthService.episode_numbers_from_title(title, season_number)
                    | {coverage.episode_number}
                ):
                    return True
                continue
        episode_set = scope_to_episode_set(torrent.get("target_scope"), known_season_numbers)
        if (season_number, episode_number) in episode_set or (season_number, None) in episode_set:
            return True
    return False


def _serialize_last_search(run: Any) -> dict[str, object]:
    started_at = run.started_at.replace(tzinfo=UTC)
    status = run.status
    if status == "running" and datetime.now(UTC) - started_at > _STALE_SEARCH_AFTER:
        status = "failed"
    counts = run.counts or {}
    return {
        "status": status,
        "searched_at": started_at.isoformat(),
        "results_count": counts.get("total", 0),
        "passed_count": counts.get("passed"),
    }


class TVEnrichmentService:
    """Load and enrich TV season/episode data for dashboard details."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def known_total_seasons(self, request_id: int) -> int | None:
        """Return the count of known seasons for a TV request."""
        from app.siftarr.models.season import Season

        seasons_result = await self.db.execute(
            select(Season).where(Season.request_id == request_id).order_by(Season.season_number)
        )
        seasons = list(seasons_result.scalars().all())
        return len(seasons) or None

    async def load_tv_info(
        self,
        *,
        request_id: int,
        background_tasks: BackgroundTasks | None,
        releases: list[dict[str, object]],
        active_staged_torrents: list[dict[str, object]] | None = None,
    ) -> DashboardTVDetails:
        """Build TV detail payload with seasons, episodes, and release grouping."""
        active_staged_torrents = active_staged_torrents or []
        staged_overlay_torrents = [
            staged
            for staged in active_staged_torrents
            if staged.get("status") == STAGED_STATUS_STAGED
        ]
        seasons, episodes = await load_tv_seasons_with_episodes(self.db, request_id)

        episodes_by_season: dict[int, list[Any]] = {}
        for episode in episodes:
            episodes_by_season.setdefault(episode.season_id, []).append(episode)

        approved_torrents = await live_approved_torrents(self.db, active_staged_torrents)
        last_searches = await self._load_last_episode_searches(request_id)

        sync_state = compute_sync_metadata(
            seasons, episodes_by_season, request_id, background_tasks
        )
        seasons_data = []
        known_season_numbers: list[int] = []
        for season in seasons:
            known_season_numbers.append(season.season_number)
            season_episodes = episodes_by_season.get(season.id, [])
            available_count = sum(
                1 for ep in season_episodes if ep.status == RequestStatus.COMPLETED
            )
            downloading_episode_numbers = {
                ep.episode_number
                for ep in season_episodes
                if ep.status != RequestStatus.COMPLETED
                and approved_covers_episode(
                    approved_torrents,
                    season.season_number,
                    ep.episode_number,
                    known_season_numbers,
                )
            }
            # Plex availability outranks the staging overlay. A staged
            # season-pack / multi-season / complete-series torrent covers every
            # episode in its scope, which otherwise repainted finished seasons as
            # "staged" — staging cannot change what is already on Plex, so
            # completed episodes keep their own status.
            staged_episode_numbers = {
                ep.episode_number
                for ep in season_episodes
                if ep.status != RequestStatus.COMPLETED
                and ep.episode_number not in downloading_episode_numbers
                and self._episode_has_staged_scope(
                    season.season_number,
                    ep.episode_number,
                    staged_overlay_torrents,
                    known_season_numbers,
                )
            }
            staged_count = len(staged_episode_numbers)
            season_staged = self._season_has_staged_scope(
                season.season_number, staged_overlay_torrents, known_season_numbers
            ) and (bool(staged_episode_numbers) or not season_episodes)
            displayed_statuses = {
                ep.episode_number: RequestStatus.DOWNLOADING.value
                if ep.episode_number in downloading_episode_numbers
                else STAGED_STATUS_STAGED
                if ep.episode_number in staged_episode_numbers
                else ep.status.value
                for ep in season_episodes
            }
            displayed = list(displayed_statuses.values())
            season_status = season.status.value
            if downloading_episode_numbers:
                season_status = RequestStatus.DOWNLOADING.value
            elif season_staged:
                season_status = STAGED_STATUS_STAGED
            seasons_data.append(
                {
                    "id": season.id,
                    "season_number": season.season_number,
                    "status": season_status,
                    "available_count": available_count,
                    "total_count": len(season_episodes),
                    "pending_count": displayed.count(RequestStatus.PENDING.value),
                    "staged_count": staged_count,
                    "unreleased_count": displayed.count(RequestStatus.UNRELEASED.value),
                    "episodes": [
                        {
                            "id": ep.id,
                            "episode_number": ep.episode_number,
                            "title": ep.title,
                            "air_date": ep.air_date.isoformat() if ep.air_date else None,
                            "status": displayed_statuses[ep.episode_number],
                            "last_search": last_searches.get(
                                (season.season_number, ep.episode_number)
                            ),
                        }
                        for ep in season_episodes
                    ],
                }
            )

        self._apply_known_tv_release_metadata(releases, known_season_numbers)
        releases_by_season, releases_by_episode = self._group_tv_releases(
            releases, known_season_numbers
        )
        logger.info(
            "TV detail buckets loaded from DB releases: request_id=%s seasons=%s releases=%s season_buckets=%s episode_buckets=%s source=db",
            request_id,
            known_season_numbers,
            len(releases),
            len(releases_by_season),
            len(releases_by_episode),
        )
        return DashboardTVDetails(
            seasons=seasons_data,
            releases_by_season={str(k): v for k, v in releases_by_season.items()},
            releases_by_episode={f"{k[0]}-{k[1]}": v for k, v in releases_by_episode.items()},
            sync_state=sync_state,
            aggregate_counts=count_request_episode_states(seasons_data),
        )

    async def _load_last_episode_searches(
        self, request_id: int
    ) -> dict[tuple[object, object], dict[str, object]]:
        """Return the latest single-episode search per (season, episode), in one query."""
        result = await self.db.execute(
            select(SearchRun.scope, SearchRun.status, SearchRun.counts, SearchRun.started_at)
            .where(
                SearchRun.request_id == request_id,
                SearchRun.search_mode == EPISODE_SEARCH_MODE,
            )
            .order_by(SearchRun.started_at, SearchRun.id)
        )
        # Ascending order: later runs overwrite earlier ones.
        return {
            (run.scope["season_number"], run.scope["episode_number"]): _serialize_last_search(run)
            for run in result.all()
            if run.scope
        }

    def _season_has_staged_scope(
        self,
        season_number: int,
        active_staged_torrents: list[dict[str, object]],
        known_season_numbers: list[int] | None = None,
    ) -> bool:
        for staged in active_staged_torrents:
            scope = staged.get("target_scope")
            if not isinstance(scope, Mapping):
                continue
            episode_set = scope_to_episode_set(scope, known_season_numbers)
            if not episode_set:
                return (
                    True  # Conservative: unresolved scope (e.g. complete_series) covers everything
                )
            if any(s == season_number for (s, e) in episode_set):
                return True
        return False

    def _episode_has_staged_scope(
        self,
        season_number: int,
        episode_number: int,
        active_staged_torrents: list[dict[str, object]],
        known_season_numbers: list[int] | None = None,
    ) -> bool:
        for staged in active_staged_torrents:
            scope = staged.get("target_scope")
            if not isinstance(scope, Mapping):
                continue
            episode_set = scope_to_episode_set(scope, known_season_numbers)
            if not episode_set:
                return True  # Conservative: unresolved scope covers everything
            # Match exact episode or full-season coverage (None wildcard)
            if (season_number, episode_number) in episode_set:
                return True
            if (season_number, None) in episode_set:
                return True
        return False

    def _apply_known_tv_release_metadata(
        self,
        releases: list[dict[str, object]],
        known_season_numbers: list[int],
    ) -> None:
        """Attach known-season metadata and per-season size to releases."""
        known_total_seasons = len(known_season_numbers)
        for release in releases:
            if "covered_seasons" not in release and not release.get("is_complete_series"):
                continue
            apply_known_season_metadata(release, known_total_seasons)

    @staticmethod
    def _dedupe_releases(releases: list[dict[str, object]]) -> list[dict[str, object]]:
        """Drop duplicate releases so pre-existing duplicate rows render once."""
        deduped: list[dict[str, object]] = []
        seen: set[str] = set()
        for release in releases:
            info_hash = release.get("info_hash")
            title = release.get("title")
            key = get_release_persistence_key(
                title=title if isinstance(title, str) else "",
                info_hash=info_hash if isinstance(info_hash, str) and info_hash else None,
            )
            if key and key in seen:
                continue
            seen.add(key)
            deduped.append(release)
        return deduped

    def _group_tv_releases(
        self,
        releases: list[dict[str, object]],
        known_season_numbers: list[int],
    ) -> tuple[dict[int, list[dict[str, object]]], dict[tuple[int, int], list[dict[str, object]]]]:
        """Group releases by season and by episode for TV detail display."""
        releases_by_season: dict[int, list[dict[str, object]]] = {}
        releases_by_episode: dict[tuple[int, int], list[dict[str, object]]] = {}
        for release in self._dedupe_releases(releases):
            season_number = release.get("season_number")
            episode_number = release.get("episode_number")
            covered_seasons = coerce_int_list(release.get("covered_seasons"))
            if release.get("covers_all_known_seasons"):
                covered_seasons = known_season_numbers

            if isinstance(episode_number, int) and isinstance(season_number, int):
                releases_by_episode.setdefault((season_number, episode_number), []).append(release)
            elif covered_seasons:
                for covered_season in covered_seasons:
                    releases_by_season.setdefault(covered_season, []).append(release)
            elif isinstance(season_number, int):
                releases_by_season.setdefault(season_number, []).append(release)
        return releases_by_season, releases_by_episode

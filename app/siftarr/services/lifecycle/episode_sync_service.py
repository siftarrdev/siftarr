"""Service for syncing TV episode data from Overseerr and Plex."""

import contextlib
import logging
from datetime import UTC, date, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.siftarr.config import get_settings
from app.siftarr.models.episode import Episode
from app.siftarr.models.request import (
    ACTIVE_STAGING_WORKFLOW_STATUSES,
    Request,
    RequestStatus,
)
from app.siftarr.models.season import Season
from app.siftarr.services.integrations.overseerr_service import OverseerrService
from app.siftarr.services.integrations.plex_service import PlexService
from app.siftarr.services.lifecycle.episode_derive import (
    apply_synced_request_status,
    derive_episode_status,
    derive_season_status,
    unaired_undated_episodes,
)
from app.siftarr.services.utils.async_utils import gather_limited

logger = logging.getLogger(__name__)


async def _load_season_episodes(db: AsyncSession, season: Season) -> list[Episode]:
    """Load episodes for a season via explicit async query (avoids lazy-load in async context)."""
    loaded_episodes = getattr(season, "__dict__", {}).get("episodes")
    if loaded_episodes is not None:
        return list(loaded_episodes)

    episodes_result = await db.execute(select(Episode).where(Episode.season_id == season.id))
    return list(episodes_result.scalars().all())


def _mark_pending_placeholders_unreleased(
    episodes_by_season: list[tuple[Season, list[Episode]]],
) -> None:
    """Mark undated placeholder episodes that are still PENDING as UNRELEASED."""
    for episode in unaired_undated_episodes(
        (season.season_number, episode)
        for season, episodes in episodes_by_season
        for episode in episodes
    ):
        if episode.status == RequestStatus.PENDING:
            episode.status = RequestStatus.UNRELEASED


async def persist_episode_availability(
    db: AsyncSession,
    request: Request,
    seasons: list[Season],
    availability: dict[tuple[int, int], bool],
) -> list[Season]:
    """Persist Plex episode availability for a request's seasons and episodes.

    Sets per-episode status to COMPLETED for episodes confirmed on Plex.
    Preserves existing status for episodes not yet on Plex (they may be
    DOWNLOADING, STAGED, PENDING, etc.), derives aggregate season/request
    statuses, and commits the transaction.
    """
    request_episodes: list[Episode] = []
    episodes_by_season: list[tuple[Season, list[Episode]]] = []
    for season in seasons:
        episodes = sorted(
            await _load_season_episodes(db, season),
            key=lambda episode: episode.episode_number,
        )
        request_episodes.extend(episodes)
        episodes_by_season.append((season, episodes))

    for season, episodes in episodes_by_season:
        for episode in episodes:
            is_on_plex = availability.get((season.season_number, episode.episode_number), False)
            if is_on_plex:
                episode.status = RequestStatus.COMPLETED
            elif (
                isinstance(episode.air_date, date)
                and episode.air_date > datetime.now(UTC).date()
                and episode.status not in ACTIVE_STAGING_WORKFLOW_STATUSES
            ):
                # Future episode not yet on Plex → mark as unreleased
                episode.status = RequestStatus.UNRELEASED
            # Otherwise preserve existing status for episodes not yet on Plex
            # so that workflow states (DOWNLOADING, STAGED) are not reset to
            # PENDING before Plex has indexed the newly-added media.

    _mark_pending_placeholders_unreleased(episodes_by_season)

    for season, episodes in episodes_by_season:
        await db.flush()
        season.status = derive_season_status(episodes)

    apply_synced_request_status(request, request_episodes)
    await db.commit()
    return seasons


class EpisodeSyncService:
    """Sync seasons and episodes from Overseerr into local DB, with per-episode Plex availability."""

    def __init__(
        self,
        db: AsyncSession,
        overseerr: OverseerrService | None = None,
        plex: PlexService | None = None,
    ):
        self.db = db
        self._overseerr = overseerr
        self._plex = plex

    @property
    def overseerr(self) -> OverseerrService:
        if self._overseerr is None:
            self._overseerr = OverseerrService(settings=get_settings())
        return self._overseerr

    @staticmethod
    def _get_season_episodes_payload(
        season_info: dict,
        fetched_season_details: dict[int, dict | None],
    ) -> list[dict]:
        """Return episode payloads from inline season data or fetched details."""
        inline_episodes = season_info.get("episodes")
        if inline_episodes is not None:
            return inline_episodes if isinstance(inline_episodes, list) else []

        season_number = season_info.get("seasonNumber", 0)
        season_detail = fetched_season_details.get(season_number)
        if not season_detail:
            return []

        episodes_data = season_detail.get("episodes", [])
        return episodes_data if isinstance(episodes_data, list) else []

    async def _collect_missing_season_details(
        self,
        request: Request,
        external_id: int,
        seasons_data: list[dict],
    ) -> dict[int, dict | None]:
        """Fetch missing season details with bounded concurrency."""
        missing_season_numbers = [
            season_info.get("seasonNumber", 0)
            for season_info in seasons_data
            if season_info.get("seasonNumber", 0) != 0 and season_info.get("episodes") is None
        ]
        if not missing_season_numbers:
            return {}

        async def fetch_one(season_number: int) -> tuple[int, dict | None]:
            try:
                season_detail = await self.overseerr.get_season_details(external_id, season_number)
            except Exception:
                logger.exception(
                    "EpisodeSyncService: failed to fetch season details for request %s season %s",
                    request.id,
                    season_number,
                )
                return season_number, None
            return season_number, season_detail

        results = await gather_limited(
            missing_season_numbers,
            get_settings().overseerr_sync_concurrency,
            fetch_one,
        )
        return dict(results)

    async def _upsert_season_from_overseerr(
        self,
        request: Request,
        season_info: dict,
        episodes_data: list[dict],
    ) -> tuple[Season | None, list[Episode]]:
        """Apply a single season payload to ORM rows serially."""
        season_number = season_info.get("seasonNumber", 0)
        if season_number == 0:
            return None, []

        season_result = await self.db.execute(
            select(Season).where(
                Season.request_id == request.id,
                Season.season_number == season_number,
            )
        )
        season = season_result.scalar_one_or_none()
        is_new_season = season is None

        if season is None:
            season = Season(
                request_id=request.id,
                season_number=season_number,
                status=RequestStatus.PENDING,
                synced_at=datetime.now(UTC).replace(tzinfo=None),
            )
            self.db.add(season)
            await self.db.flush()
        else:
            season.synced_at = datetime.now(UTC).replace(tzinfo=None)

        season_episodes: list[Episode] = []

        for episode_info in episodes_data:
            episode_number = episode_info.get("episodeNumber")
            if episode_number is None:
                continue

            ep_result = await self.db.execute(
                select(Episode).where(
                    Episode.season_id == season.id,
                    Episode.episode_number == episode_number,
                )
            )
            episode = ep_result.scalar_one_or_none()

            title = episode_info.get("title") or episode_info.get("name")
            air_date_str = episode_info.get("airDate") or episode_info.get("airDateUtc")
            air_date = None
            if air_date_str:
                with contextlib.suppress(ValueError, TypeError):
                    air_date = date.fromisoformat(air_date_str[:10])

            if episode is None:
                episode = Episode(
                    season_id=season.id,
                    episode_number=episode_number,
                    title=title,
                    air_date=air_date,
                    status=derive_episode_status(is_on_plex=False, air_date=air_date),
                )
                self.db.add(episode)
            else:
                if title:
                    episode.title = title
                if air_date:
                    episode.air_date = air_date
                # Overseerr knows nothing about workflow or Plex state, so it may
                # only move episodes between the two states that air dates decide.
                if episode.status in (RequestStatus.PENDING, RequestStatus.UNRELEASED):
                    episode.status = derive_episode_status(
                        is_on_plex=False, air_date=episode.air_date
                    )

            season_episodes.append(episode)

        # A failed season-details fetch must not derive statuses from nothing.
        if not episodes_data and not is_new_season:
            season_episodes = await _load_season_episodes(self.db, season)

        return season, season_episodes

    async def _sync_from_overseerr(self, request: Request) -> list[Season]:
        """Sync episode structure (titles, air dates) from Overseerr."""
        external_id = request.tmdb_id
        if not external_id:
            logger.warning(
                "EpisodeSyncService: request %s has no TMDB ID (required for Overseerr season API)",
                request.id,
            )
            return []

        media_type_for_api = "tv"
        media_details = await self.overseerr.get_media_details(media_type_for_api, external_id)
        if not media_details:
            logger.warning(
                "EpisodeSyncService: no media details for request %s (external_id=%s)",
                request.id,
                external_id,
            )
            return []

        seasons_data = media_details.get("seasons", [])
        if not seasons_data:
            logger.info(
                "EpisodeSyncService: no seasons in media details for request %s", request.id
            )
            return []

        fetched_season_details = await self._collect_missing_season_details(
            request,
            external_id,
            seasons_data,
        )
        synced_seasons: list[Season] = []
        synced_episodes: list[Episode] = []
        episodes_by_season: list[tuple[Season, list[Episode]]] = []

        for season_info in seasons_data:
            episodes_data = self._get_season_episodes_payload(season_info, fetched_season_details)
            season, season_episodes = await self._upsert_season_from_overseerr(
                request,
                season_info,
                episodes_data,
            )
            if season is not None:
                synced_seasons.append(season)
                synced_episodes.extend(season_episodes)
                episodes_by_season.append((season, season_episodes))

        _mark_pending_placeholders_unreleased(episodes_by_season)

        # Derive season status from episode states (cached summary)
        for season, season_episodes in episodes_by_season:
            season.status = derive_season_status(season_episodes)

        # Derive request-level status from episode states (cached summary)
        apply_synced_request_status(request, synced_episodes)

        await self.db.commit()

        return synced_seasons

    async def _resolve_plex_rating_key(
        self, request: Request, plex: PlexService
    ) -> tuple[str | None, bool]:
        """Try to find and persist the Plex rating key for a request.

        Delegates to PlexService which handles TMDB → TVDB → title search.
        Saves the result on the request so future syncs skip the lookup.
        """
        if request.plex_rating_key:
            return request.plex_rating_key, True

        rating_key, authoritative = await plex.resolve_show_rating_key(
            tmdb_id=request.tmdb_id,
            tvdb_id=request.tvdb_id,
            title=request.title,
        )

        if rating_key:
            request.plex_rating_key = rating_key
            await self.db.flush()
            logger.info(
                "EpisodeSyncService: saved Plex rating key %s for request %s (%s)",
                rating_key,
                request.id,
                request.title,
            )
        else:
            logger.debug(
                "EpisodeSyncService: could not resolve Plex rating key for request %s "
                "(tmdb_id=%s, tvdb_id=%s, title=%s) - show not in Plex yet",
                request.id,
                request.tmdb_id,
                request.tvdb_id,
                request.title,
            )

        return rating_key, authoritative

    async def _apply_plex_availability(self, request: Request, seasons: list[Season]) -> None:
        """Override episode statuses based on authoritative Plex availability."""
        plex = self._plex
        # An unconfigured client reports "nothing found" as authoritative.
        if plex is None or not seasons or not plex.base_url or not plex.token:
            return

        rating_key, authoritative = await self._resolve_plex_rating_key(request, plex)
        availability: dict[tuple[int, int], bool] = {}
        if authoritative and rating_key:
            result = await plex.get_episode_availability_result(rating_key)
            if not result.authoritative:
                logger.warning(
                    "EpisodeSyncService: degraded Plex sync for request %s (%s); "
                    "Plex episode availability was inconclusive, "
                    "preserving existing episode/request state",
                    request.id,
                    request.title,
                )
                return
            availability = result.availability

        if not authoritative:
            logger.warning(
                "EpisodeSyncService: degraded Plex sync for request %s (%s); "
                "Plex lookup was inconclusive, preserving existing episode/request state",
                request.id,
                request.title,
            )
            return

        # Plex answered, so a COMPLETED episode it no longer has was removed.
        removed = False
        for season in seasons:
            for episode in await _load_season_episodes(self.db, season):
                key = (season.season_number, episode.episode_number)
                if episode.status == RequestStatus.COMPLETED and not availability.get(key):
                    episode.status = RequestStatus.PENDING
                    removed = True

        if not rating_key and not removed:
            logger.info(
                "EpisodeSyncService: could not resolve Plex rating key for request %s (%s)",
                request.id,
                request.title,
            )
            return

        await persist_episode_availability(self.db, request, seasons, availability)

        logger.info(
            "EpisodeSyncService: applied Plex availability for request %s (%d episodes on Plex)",
            request.id,
            sum(1 for v in availability.values() if v),
        )

    async def sync_request(self, request_id: int) -> list[Season]:
        """Sync TV metadata from Overseerr, then apply Plex episode availability."""
        result = await self.db.execute(select(Request).where(Request.id == request_id))
        request = result.scalar_one_or_none()
        if not request:
            logger.warning("EpisodeSyncService: request %s not found", request_id)
            return []

        if request.media_type.value != "tv":
            logger.warning("EpisodeSyncService: request %s is not TV type", request_id)
            return []

        synced_seasons = await self._sync_from_overseerr(request)

        if self._plex is not None:
            try:
                await self._apply_plex_availability(request, synced_seasons)
            except Exception:
                logger.exception(
                    "EpisodeSyncService: failed to apply Plex availability for request %s",
                    request.id,
                )
                await self.db.commit()

        logger.info(
            "EpisodeSyncService: synced %d seasons for request %s",
            len(synced_seasons),
            request_id,
        )
        return synced_seasons

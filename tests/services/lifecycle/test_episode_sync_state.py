"""A TV sync must not wipe workflow or Plex state from existing episodes."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.siftarr.models import Episode
from app.siftarr.models.request import MediaType
from app.siftarr.models.request import RequestStatus as S
from app.siftarr.services.integrations.plex_service import PlexEpisodeAvailabilityResult
from app.siftarr.services.lifecycle.episode_sync_service import EpisodeSyncService
from tests.factories import make_episode, make_request, make_season

STATUSES = [S.STAGED, S.DOWNLOADING, S.SEARCHING, S.FAILED, S.DENIED, S.COMPLETED]


@pytest.fixture
async def show(db):
    request = await make_request(db, media_type=MediaType.TV, tmdb_id=7, plex_rating_key="key")
    season = await make_season(db, request, 1)
    for number, status in enumerate(STATUSES, start=1):
        await make_episode(db, season, number, status=status)
    await db.commit()
    return request


def _overseerr(episodes: list[dict] | None) -> AsyncMock:
    overseerr = AsyncMock()
    overseerr.get_media_details.return_value = {"seasons": [{"seasonNumber": 1}]}
    overseerr.get_season_details.return_value = None if episodes is None else {"episodes": episodes}
    return overseerr


PAYLOAD = [{"episodeNumber": n, "airDate": "2020-01-01"} for n in range(1, len(STATUSES) + 1)]


def _plex(availability: dict, *, authoritative: bool) -> AsyncMock:
    plex = AsyncMock()
    plex.get_episode_availability_result.return_value = PlexEpisodeAvailabilityResult(
        availability=availability, authoritative=authoritative
    )
    return plex


async def _statuses(db) -> list[S]:
    result = await db.execute(select(Episode.status).order_by(Episode.episode_number))
    return list(result.scalars().all())


async def test_inconclusive_plex_preserves_every_episode_status(db, show):
    plex = _plex({}, authoritative=False)

    await EpisodeSyncService(db, overseerr=_overseerr(PAYLOAD), plex=plex).sync_request(show.id)

    assert await _statuses(db) == STATUSES


async def test_authoritative_removal_resets_only_completed_episodes(db, show):
    plex = _plex({(1, n): False for n in range(1, 7)}, authoritative=True)

    await EpisodeSyncService(db, overseerr=_overseerr(PAYLOAD), plex=plex).sync_request(show.id)

    assert await _statuses(db) == [*STATUSES[:-1], S.PENDING]


async def test_failed_season_fetch_keeps_derived_statuses_consistent(db, show):
    seasons = await EpisodeSyncService(db, overseerr=_overseerr(None)).sync_request(show.id)

    assert seasons[0].status == S.SEARCHING

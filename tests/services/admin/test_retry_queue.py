"""Tests for the pending queue: what gets searched, how often, and how much."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy import select

from app.siftarr.models.episode import Episode
from app.siftarr.models.request import MediaType, Request, RequestStatus
from app.siftarr.models.staged_torrent import StagedTorrent
from app.siftarr.services.admin import scheduler_service, settings_service
from app.siftarr.services.admin.scheduler_service import SchedulerService
from app.siftarr.services.decisions.tv_decision_service import (
    MAX_AUTOMATIC_QUERIES,
    TVDecisionService,
)
from app.siftarr.services.integrations import prowlarr_service
from app.siftarr.services.integrations.prowlarr_service import ProwlarrSearchResult
from app.siftarr.services.lifecycle.pending_queue_service import PendingQueueService
from tests.factories import make_episode, make_request, make_season, make_staged_torrent

LONG_AGO = datetime(2020, 1, 1)


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


@pytest.fixture
def searched(monkeypatch):
    """Fake both decision services. Returns the request IDs they searched."""
    calls: list[int] = []

    class FakeDecisionService:
        def __init__(self, db, prowlarr, qbittorrent):
            pass

        async def process_request(self, request_id, **_kwargs):
            calls.append(request_id)
            await asyncio.sleep(0)
            return {"status": "pending", "message": "nothing passed"}

    monkeypatch.setattr(scheduler_service, "MovieDecisionService", FakeDecisionService)
    monkeypatch.setattr(scheduler_service, "TVDecisionService", FakeDecisionService)
    return calls


async def _reload(session_maker, request_id: int) -> Request:
    async with session_maker() as session:
        request = await session.get(Request, request_id)
        assert request is not None
        return request


async def test_imported_request_is_queued_and_searched(monkeypatch, session_maker, db, searched):
    class FakeOverseerrService:
        def __init__(self, settings=None):
            pass

        async def get_all_requests(self, status=None):
            return [{"id": 7, "status": "approved", "media": {"tmdbId": 42}}]

        def normalize_request_status(self, status):
            return status

        def normalize_media_status(self, status):
            return "unknown"

    async def prepare(*_args):
        return MagicMock(
            overseerr_request_id=7,
            external_id="42",
            media_type=MediaType.MOVIE,
            tmdb_id=42,
            tvdb_id=None,
            title="Imported Movie",
            year=2024,
            requester_username=None,
            requester_email=None,
            created_at=LONG_AGO,
            media_details=None,
        )

    monkeypatch.setattr(settings_service, "OverseerrService", FakeOverseerrService)
    monkeypatch.setattr(settings_service, "PlexService", MagicMock())
    monkeypatch.setattr(settings_service, "evaluate_imported_request", AsyncMock())
    monkeypatch.setattr(settings_service, "prepare_overseerr_import", prepare)

    await settings_service.import_overseerr_requests(db, MagicMock(overseerr_sync_concurrency=1))
    await SchedulerService(session_maker)._retry_pending_jobs()

    request_id = await db.scalar(select(Request.id))
    assert searched == [request_id]


async def test_run_is_capped_oldest_first_and_does_not_overlap(session_maker, db, searched):
    requests = [
        await make_request(
            db,
            external_id=str(n),
            tmdb_id=n,
            year=2024,
            next_retry_at=_now() - timedelta(minutes=n),
        )
        for n in range(1, 13)
    ]
    await db.commit()
    service = SchedulerService(session_maker)

    counts = await asyncio.gather(service._retry_ready_pending_items(), service.trigger_retry_now())

    assert sorted(counts, key=str) == [10, None]
    assert searched == [request.id for request in reversed(requests)][:10]


async def test_orphaned_pending_requests_are_queued_unless_waiting_on_the_user(db):
    stale = {"updated_at": LONG_AGO}
    movie = await make_request(db, external_id="1", tmdb_id=1, **stale)
    staged_movie = await make_request(db, external_id="2", tmdb_id=2, **stale)
    await make_staged_torrent(db, staged_movie)
    show = await make_request(db, external_id="3", tmdb_id=3, media_type=MediaType.TV, **stale)
    await make_season(db, show, 1, episodes=2)
    covered_show = await make_request(
        db, external_id="4", tmdb_id=4, media_type=MediaType.TV, **stale
    )
    await make_season(db, covered_show, 1, episodes=2)
    await make_staged_torrent(db, covered_show, title="Example Show S01 1080p WEB-DL")
    await db.commit()

    assert await PendingQueueService(db).queue_orphaned() == 2

    assert movie.next_retry_at is not None
    assert show.next_retry_at is not None
    assert staged_movie.next_retry_at is None
    assert covered_show.next_retry_at is None


@pytest.mark.parametrize("media_type", [MediaType.MOVIE, MediaType.TV])
async def test_unreachable_prowlarr_does_not_use_an_attempt(
    monkeypatch, session_maker, db, media_type
):
    client = MagicMock()
    client.get = AsyncMock(side_effect=httpx.ConnectError("All connection attempts failed"))
    monkeypatch.setattr(prowlarr_service, "get_shared_client", AsyncMock(return_value=client))
    prowlarr_service.clear_search_cache()
    request = await make_request(
        db, media_type=media_type, next_retry_at=_now() - timedelta(minutes=1), retry_count=6
    )
    if media_type == MediaType.TV:
        # One wholly missing season (sweep) and one partly owned (exact episode).
        await make_season(db, request, 1, episodes=2)
        season = await make_season(db, request, 2, episodes=1)
        await make_episode(db, season, 2, status=RequestStatus.COMPLETED)
    await db.commit()

    await SchedulerService(session_maker)._retry_pending_jobs()

    refreshed = await _reload(session_maker, request.id)
    assert refreshed.status == RequestStatus.PENDING
    assert refreshed.retry_count == 6
    assert refreshed.next_retry_at is not None
    assert refreshed.next_retry_at <= _now() + timedelta(hours=24)


async def test_partly_staged_show_stays_queued(monkeypatch, session_maker, db):
    request = await make_request(
        db, media_type=MediaType.TV, next_retry_at=_now() - timedelta(minutes=1), retry_count=9
    )
    await make_season(db, request, 1, episodes=2)
    await db.commit()

    class StagingOneEpisode:
        def __init__(self, db, prowlarr, qbittorrent):
            self.db = db

        async def process_request(self, request_id, **_kwargs):
            episode = await self.db.scalar(select(Episode).where(Episode.episode_number == 1))
            episode.status = RequestStatus.STAGED
            await PendingQueueService(self.db).remove_from_queue(request_id)
            return {"status": "staged", "selected_releases": [{"title": "S01E01"}]}

    monkeypatch.setattr(scheduler_service, "TVDecisionService", StagingOneEpisode)

    await SchedulerService(session_maker)._retry_pending_jobs()

    refreshed = await _reload(session_maker, request.id)
    assert refreshed.retry_count == 10
    assert refreshed.next_retry_at is not None
    assert timedelta(hours=23) < refreshed.next_retry_at - _now() <= timedelta(hours=24)


def _recording_prowlarr():
    """Prowlarr that finds nothing and records each season and episode query."""
    prowlarr = MagicMock()
    prowlarr.episodes = []
    prowlarr.seasons = []

    async def exact(*, season, episode, **_kwargs):
        prowlarr.episodes.append((season, episode))
        return ProwlarrSearchResult(releases=[], query_time_ms=0)

    async def sweep(*, season, **_kwargs):
        prowlarr.seasons.append(season)
        return ProwlarrSearchResult(releases=[], query_time_ms=0)

    prowlarr.search_tv_episode_exact = exact
    prowlarr.search_tv_season_sweep = sweep
    return prowlarr


async def test_automatic_tv_search_is_capped_and_reaches_old_episodes(db):
    request = await make_request(db, media_type=MediaType.TV)
    season = await make_season(db, request, 1)
    for number in range(1, 61):
        await make_episode(db, season, number, air_date=date(2020, 1, 1) + timedelta(days=number))
    # An owned episode rules out a season pack.
    await make_episode(db, season, 61, status=RequestStatus.COMPLETED)
    await db.commit()

    reached: set[int] = set()
    for turn in range(3):
        request.retry_count = turn
        await db.commit()
        prowlarr = _recording_prowlarr()
        result = await TVDecisionService(db, prowlarr, MagicMock()).process_request(
            request.id, automatic=True
        )
        # Tells the scheduler how long to stay on the normal interval.
        assert result["full_pass_runs"] == 3
        numbers = {episode for _, episode in prowlarr.episodes}
        assert len(prowlarr.episodes) == MAX_AUTOMATIC_QUERIES
        assert set(range(56, 61)) <= numbers
        reached |= numbers

    assert reached == set(range(1, 61))

    manual = _recording_prowlarr()
    await TVDecisionService(db, manual, MagicMock()).process_request(request.id)
    assert len(manual.episodes) == 60


async def test_automatic_tv_search_limits_season_packs_and_rotates(db):
    request = await make_request(db, media_type=MediaType.TV)
    for number in range(1, 21):
        await make_season(db, request, number, episodes=2)
    await db.commit()

    reached: set[int] = set()
    for turn in range(3):
        request.retry_count = turn
        await db.commit()
        prowlarr = _recording_prowlarr()
        await TVDecisionService(db, prowlarr, MagicMock()).process_request(
            request.id, automatic=True
        )
        assert len(prowlarr.seasons) + len(prowlarr.episodes) == MAX_AUTOMATIC_QUERIES
        assert {19, 20} <= set(prowlarr.seasons)
        reached |= set(prowlarr.seasons)

    assert reached == set(range(1, 21))


async def test_staged_episodes_are_not_searched_or_restaged(db):
    request = await make_request(db, media_type=MediaType.TV)
    # An episode sync can put staged episodes back to PENDING.
    await make_season(db, request, 1, episodes=2)
    torrent = await make_staged_torrent(db, request, title="Example Show S01 1080p WEB-DL")
    await db.commit()
    prowlarr = _recording_prowlarr()

    for _ in range(2):
        await TVDecisionService(db, prowlarr, MagicMock()).process_request(
            request.id, automatic=True
        )

    assert prowlarr.seasons == [] and prowlarr.episodes == []
    stages = (await db.execute(select(StagedTorrent.id, StagedTorrent.status))).all()
    assert stages == [(torrent.id, "staged")]

    # A later episode cannot be in that pack, so it is still searched.
    season_id = await db.scalar(select(Episode.season_id).limit(1))
    db.add(Episode(season_id=season_id, episode_number=3, air_date=date.today()))
    torrent.created_at = datetime.now(UTC) - timedelta(days=2)
    await db.commit()
    request_id = request.id
    db.expire_all()

    await TVDecisionService(db, prowlarr, MagicMock()).process_request(request_id, automatic=True)

    assert prowlarr.episodes == [(1, 3)]


async def test_large_show_stays_daily_until_every_episode_had_a_turn(
    monkeypatch, session_maker, db
):
    request = await make_request(db, media_type=MediaType.TV)
    await make_season(db, request, 1, episodes=1)
    request.retry_count = 19
    request.next_retry_at = _now()
    await db.commit()
    monkeypatch.setattr(
        TVDecisionService,
        "process_request",
        AsyncMock(return_value={"status": "pending", "message": "none", "full_pass_runs": 30}),
    )

    await SchedulerService(session_maker)._retry_ready_pending_items()

    request = await _reload(session_maker, request.id)
    assert request.retry_count == 20
    assert request.next_retry_at is not None
    assert request.next_retry_at < _now() + timedelta(days=2)

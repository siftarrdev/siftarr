"""Single-episode search history and approved-torrent display state."""

from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.siftarr.models import DownloadHealth, Episode, StagedTorrent
from app.siftarr.models.download_health import HEALTH_STATUS_MISSING
from app.siftarr.models.request import MediaType
from app.siftarr.models.request import RequestStatus as S
from app.siftarr.services.dashboard import search_service
from app.siftarr.services.dashboard.tv_enrichment_service import TVEnrichmentService
from app.siftarr.services.integrations.prowlarr_service import ProwlarrRelease, ProwlarrSearchResult
from app.siftarr.services.releases import staging_service
from app.siftarr.services.releases.release_serializers import serialize_active_staged_torrent
from app.siftarr.services.request_service import load_request_or_404
from tests.factories import make_episode, make_request, make_season, make_staged_torrent


@pytest.fixture
async def show(db):
    request = await make_request(db, media_type=MediaType.TV, title="Show", year=None)
    season = await make_season(db, request, 1)
    await make_episode(db, season, 1)
    await make_episode(db, season, 2)
    await db.commit()
    return await load_request_or_404(db, request.id)


@pytest.fixture
def prowlarr(monkeypatch, tmp_path) -> AsyncMock:
    service = AsyncMock()
    monkeypatch.setattr(search_service, "ProwlarrService", lambda settings: service)
    monkeypatch.setattr(staging_service, "STAGING_DIR", tmp_path)
    return service


async def _search(db, show):
    return await search_service.SearchService(db).search_episode(
        show, season_number=1, episode_number=1
    )


async def _episodes(db, request_id) -> list[dict[str, Any]]:
    torrents = (await db.execute(select(StagedTorrent))).scalars().all()
    info = await TVEnrichmentService(db).load_tv_info(
        request_id=request_id,
        background_tasks=None,
        releases=[],
        active_staged_torrents=[
            serialize_active_staged_torrent(t, media_type=MediaType.TV) for t in torrents
        ],
    )
    return info.seasons[0]["episodes"]  # ty: ignore[invalid-return-type]


async def test_zero_result_search_is_reported_as_last_search(db, show, prowlarr):
    prowlarr.search_tv_episode_exact.return_value = ProwlarrSearchResult(
        releases=[], query_time_ms=1
    )

    await _search(db, show)

    searched, other = await _episodes(db, show.id)
    last = searched["last_search"]
    assert (last["status"], last["results_count"], last["passed_count"]) == ("completed", 0, 0)
    assert last["searched_at"].endswith("+00:00")
    assert other["last_search"] is None


async def test_crashed_search_is_recorded_as_failed(db, show, prowlarr):
    prowlarr.search_tv_episode_exact.side_effect = RuntimeError("indexer down")
    request_id = show.id

    with pytest.raises(RuntimeError):
        await _search(db, show)

    searched, _ = await _episodes(db, request_id)
    assert searched["last_search"]["status"] == "failed"


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Show.S01E01.1080p.WEB-DL", ["downloading", "pending"]),
        ("Show.S01E01E02.1080p.WEB-DL", ["downloading", "downloading"]),
        ("Show.S01.1080p.WEB-DL", ["downloading", "downloading"]),
        ("Show 1080p WEB-DL", ["pending", "pending"]),  # unresolved scope
    ],
)
async def test_approved_torrent_displays_covered_episodes_as_downloading(db, show, title, expected):
    await make_staged_torrent(db, show, title=title, status="approved")

    assert [episode["status"] for episode in await _episodes(db, show.id)] == expected


async def test_downloading_beats_staged_and_missing_torrent_is_not_downloading(db, show):
    await make_staged_torrent(db, show, title="Show.S01.1080p.WEB-DL", status="staged")
    approved = await make_staged_torrent(
        db, show, title="Show.S01E01.1080p.WEB-DL", status="approved"
    )
    assert [e["status"] for e in await _episodes(db, show.id)] == ["downloading", "staged"]

    db.add(
        DownloadHealth(
            staged_torrent_id=approved.id, title=approved.title, status=HEALTH_STATUS_MISSING
        )
    )
    await db.flush()

    assert [e["status"] for e in await _episodes(db, show.id)] == ["staged", "staged"]


@pytest.mark.parametrize("episode_status", [S.DOWNLOADING, S.PENDING])
async def test_research_does_not_stage_over_an_approved_download(
    db, show, prowlarr, episode_status
):
    episode = await db.scalar(select(Episode).where(Episode.episode_number == 1))
    episode.status = episode_status
    await make_staged_torrent(db, show, title="Show.S01.1080p.WEB-DL", status="approved")
    await db.commit()
    prowlarr.search_tv_episode_exact.return_value = ProwlarrSearchResult(
        releases=[
            ProwlarrRelease(
                title="Show.S01E01.1080p.WEB-DL",
                size=1024**3,
                indexer="Indexer",
                download_url="https://example.test/1",
                seeders=10,
                leechers=0,
            )
        ],
        query_time_ms=1,
    )

    result = await _search(db, show)

    assert len(result.releases) == 1
    await db.refresh(episode)
    assert episode.status == episode_status
    torrents = (await db.execute(select(StagedTorrent.status))).scalars().all()
    assert torrents == ["approved"]

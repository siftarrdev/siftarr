"""A torrent removed from qBittorrent is a problem only while its media is missing."""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from app.siftarr.models.activity_log import ActivityLog
from app.siftarr.models.episode import Episode
from app.siftarr.models.request import MediaType, RequestStatus
from app.siftarr.services.lifecycle.download_health_service import DownloadHealthService
from tests.factories import make_episode, make_request, make_season, make_staged_torrent

S = RequestStatus
NOW = datetime(2026, 6, 10, tzinfo=UTC)
AIRED = date(2026, 1, 1)
AFTER_PICK = date(2026, 6, 5)
HASH = "a" * 40


async def _show(db, *episodes, status=S.PENDING):
    request = await make_request(db, media_type=MediaType.TV, status=status)
    season = await make_season(db, request)
    for number, (episode_status, air_date) in enumerate(episodes, start=1):
        await make_episode(db, season, number, status=episode_status, air_date=air_date)
    return request


async def _approved(db, request, title="Show.S01E01.1080p"):
    row = await make_staged_torrent(
        db,
        request,
        title=title,
        info_hash=HASH,
        status="approved",
        created_at=datetime(2026, 6, 1),
    )
    await db.commit()
    return row


async def _observe(db, *torrents, now=NOW):
    """Run one monitoring cycle and return the titles on the health list."""
    qbit = AsyncMock()
    qbit.get_all_active_torrents_or_raise.return_value = list(torrents)
    service = DownloadHealthService(db, qbit)
    await service.observe(now)
    await db.commit()
    return [problem["title"] for problem in await service.list_problems(now=now)]


async def _events(db):
    return await db.scalar(select(func.count()).select_from(ActivityLog))


async def test_finished_download_removed_after_import_is_not_reported(db):
    # The unreleased episode keeps the request open, so monitoring continues.
    request = await _show(db, (S.COMPLETED, AIRED), (S.UNRELEASED, date(2026, 12, 1)))
    request.status = S.UNRELEASED
    await _approved(db, request)

    assert await _observe(db, {"hash": HASH, "progress": 1, "state": "stalledUP"}) == []
    assert await _observe(db, now=NOW + timedelta(minutes=1)) == []
    assert await _events(db) == 0


async def test_vanished_download_is_reported_until_its_media_arrives(db):
    request = await _show(db, (S.DOWNLOADING, AIRED), (S.PENDING, AIRED))
    row = await _approved(db, request)

    assert await _observe(db) == [row.title]

    episode = await db.scalar(select(Episode).where(Episode.episode_number == 1))
    episode.status = S.COMPLETED
    await db.commit()
    assert await _observe(db) == []


@pytest.mark.parametrize(
    ("title", "episodes", "reported"),
    [
        pytest.param("Show.S01.1080p", [(S.COMPLETED, AIRED)] * 2, False, id="pack-complete"),
        pytest.param(
            "Show.S01.1080p", [(S.COMPLETED, AIRED), (S.PENDING, AIRED)], True, id="pack-partial"
        ),
        pytest.param(
            "Show.S01.1080p",
            [(S.COMPLETED, AIRED), (S.PENDING, AFTER_PICK), (S.UNRELEASED, None)],
            False,
            id="pack-picked-before-episode-aired",
        ),
        pytest.param("Show.S01-S02.1080p", [(S.COMPLETED, AIRED)], True, id="pack-unknown-season"),
        pytest.param(
            "Show.S01E01E02.1080p",
            [(S.COMPLETED, AIRED), (S.PENDING, AIRED)],
            True,
            id="multi-episode-partial",
        ),
        pytest.param("Show.S01E09.1080p", [(S.COMPLETED, AIRED)], True, id="unknown-episode"),
        pytest.param("Show 1080p", [(S.COMPLETED, AIRED)], True, id="unparsed-title"),
    ],
)
async def test_every_targeted_episode_must_be_available(db, title, episodes, reported):
    await _approved(db, await _show(db, *episodes), title)

    assert await _observe(db) == ([title] if reported else [])


@pytest.mark.parametrize("status", [S.COMPLETED, S.DENIED])
async def test_ended_request_clears_only_when_its_media_is_available(db, status):
    request = await make_request(db, status=S.DOWNLOADING)
    row = await _approved(db, request, "Movie 2025")
    assert await _observe(db) == [row.title]

    request.status = status
    await db.commit()

    assert await _observe(db) == ([] if status == S.COMPLETED else [row.title])


async def test_superseded_torrent_leaves_the_list(db):
    row = await _approved(db, await make_request(db, status=S.DOWNLOADING), "Movie 2025")
    assert await _observe(db) == [row.title]

    await db.delete(row)
    await db.commit()

    assert await _observe(db) == []

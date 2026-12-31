"""Episode state when a TV torrent is staged, discarded, superseded or dies."""

from datetime import UTC, date, datetime, timedelta
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.siftarr.config import get_settings
from app.siftarr.models import Episode, Season
from app.siftarr.models.download_health import HEALTH_STATUS_MISSING, DownloadHealth
from app.siftarr.models.request import MediaType, RequestStatus
from app.siftarr.routers import staged
from app.siftarr.services.dashboard.search_service import SearchService
from app.siftarr.services.dashboard.tv_enrichment_service import TVEnrichmentService
from app.siftarr.services.lifecycle.download_queue_service import DownloadQueueService
from app.siftarr.services.lifecycle.lifecycle_service import LifecycleService
from app.siftarr.services.releases import staging_service
from app.siftarr.services.releases.release_serializers import serialize_active_staged_torrent
from app.siftarr.services.releases.staging_service import StagingService
from tests.factories import (
    make_episode,
    make_release,
    make_request,
    make_season,
    make_staged_torrent,
)

S = RequestStatus
AIRED = date(2020, 1, 1)
FUTURE = date.today() + timedelta(days=30)


@pytest.fixture(autouse=True)
def _environment(monkeypatch, tmp_path):
    monkeypatch.setenv("SECRET_KEY", "test-only")
    monkeypatch.setenv("STAGING_MODE_ENABLED", "true")
    get_settings.cache_clear()
    monkeypatch.setattr(staging_service, "STAGING_DIR", tmp_path)
    monkeypatch.setattr(staged, "log_manual_discard_decision", MagicMock())
    yield
    get_settings.cache_clear()


async def show(db, *episodes: tuple[RequestStatus, date]):
    """A one-season show with the given (status, air date) episodes."""
    request = await make_request(db, media_type=MediaType.TV, title="Show", status=S.PENDING)
    season = await make_season(db, request)
    for number, (status, air_date) in enumerate(episodes, 1):
        await make_episode(db, season, number, status=status, air_date=air_date)
    await db.commit()
    return request


async def statuses(db, request) -> list[RequestStatus]:
    result = await db.scalars(
        select(Episode.status)
        .join(Season)
        .where(Season.request_id == request.id)
        .order_by(Episode.episode_number)
    )
    return list(result)


async def torrent(db, request, title, **overrides):
    row = await make_staged_torrent(db, request, title=title, **overrides)
    await db.commit()
    return row


async def discard(db, row):
    await staged.discard_staged_torrent(row.id, http_request=MagicMock(headers={}), db=db)


async def bulk(db, action, ids):
    return await staged.bulk_staged_action(
        action=action,
        torrent_ids=ids,
        http_request=MagicMock(headers={"accept": "application/json"}),
        db=db,
        confirm_identity=True,
        confirm_rules=True,
        confirm_seeders=True,
        confirm_rejected=True,
    )


async def use(db, request, title, source="manual"):
    release = await make_release(db, request, title=title)
    await StagingService(db).use_releases(request, [release], selection_source=source)


async def overlay(db, request, *rows) -> list[object]:
    info = await TVEnrichmentService(db).load_tv_info(
        request_id=request.id,
        background_tasks=None,
        releases=[],
        active_staged_torrents=[
            serialize_active_staged_torrent(row, media_type=MediaType.TV) for row in rows
        ],
    )
    return [episode["status"] for episode in cast(list[dict], info.seasons[0]["episodes"])]


async def test_discard_releases_staged_episodes_by_air_date(db):
    request = await show(db, (S.STAGED, AIRED), (S.STAGED, FUTURE))

    await discard(db, await torrent(db, request, "Show.S01.1080p"))

    assert await statuses(db, request) == [S.PENDING, S.UNRELEASED]
    assert request.status == S.PENDING


async def test_discard_keeps_episodes_another_torrent_covers(db):
    request = await show(db, (S.STAGED, AIRED), (S.STAGED, AIRED), (S.STAGED, AIRED))
    pack = await torrent(db, request, "Show.S01.1080p")
    await torrent(db, request, "Show.S01E02.1080p")
    await torrent(db, request, "Show.S01E03.1080p", status="approved")

    await discard(db, pack)

    assert await statuses(db, request) == [S.PENDING, S.STAGED, S.DOWNLOADING]


async def test_superseded_torrent_releases_uncovered_episodes(db):
    request = await show(db, (S.STAGED, AIRED), (S.STAGED, AIRED))
    await torrent(db, request, "Show.S01.1080p")

    await use(db, request, "Show.S01E01.720p")

    assert await statuses(db, request) == [S.STAGED, S.PENDING]


@pytest.mark.parametrize("source", ["rule", "manual"])
async def test_pack_leaves_unreleased_episodes_unreleased(db, source):
    request = await show(db, (S.PENDING, AIRED), (S.UNRELEASED, FUTURE))

    await use(db, request, "Show.S01.1080p", source)

    assert await statuses(db, request) == [S.STAGED, S.UNRELEASED]


async def test_manual_single_episode_pick_stages_unreleased_episode(db):
    request = await show(db, (S.UNRELEASED, FUTURE))

    await use(db, request, "Show.S01E01.1080p")

    assert await statuses(db, request) == [S.STAGED]


async def test_pack_overlay_skips_unreleased_and_later_aired_episodes(db):
    aired_since = date.today() - timedelta(days=1)
    request = await show(db, (S.PENDING, AIRED), (S.UNRELEASED, FUTURE), (S.PENDING, aired_since))
    pack = await torrent(
        db,
        request,
        "Show.S01.1080p",
        created_at=datetime.now(UTC) - timedelta(days=10),
    )

    assert await overlay(db, request, pack) == ["staged", "unreleased", "pending"]
    pack.status = "approved"
    await db.commit()
    assert await overlay(db, request, pack) == ["downloading", "unreleased", "pending"]
    assert not await SearchService(db)._is_episode_downloading(request.id, 1, 3)


async def test_multi_episode_release_affects_only_named_episodes(db):
    request = await show(db, *[(S.PENDING, AIRED)] * 3)
    other = await torrent(db, request, "Show.S01E03.1080p")

    await use(db, request, "Show.S01E01E02.1080p")

    assert await statuses(db, request) == [S.STAGED, S.STAGED, S.PENDING]
    # Staging it must not supersede a torrent for another episode.
    assert await db.get(type(other), other.id) is not None
    rows = list(await db.scalars(select(type(other)).where(type(other).id != other.id)))
    assert await overlay(db, request, *rows) == ["staged", "staged", "pending"]

    await LifecycleService(db).transition(
        request.id, S.DOWNLOADING, coverage_title="Show.S01E01E02.1080p"
    )
    assert await statuses(db, request) == [S.DOWNLOADING, S.DOWNLOADING, S.PENDING]


async def test_bulk_discard_failure_spares_other_items_and_files(db, tmp_path, monkeypatch):
    request = await show(db, (S.STAGED, AIRED), (S.STAGED, AIRED))
    files = [tmp_path / "one.torrent", tmp_path / "two.torrent"]
    rows = []
    for number, path in enumerate(files, 1):
        path.touch()
        rows.append(
            await torrent(
                db,
                request,
                f"Show.S01E0{number}.1080p",
                torrent_path=str(path),
                json_path=str(path),
            )
        )
    ids, request_id = [row.id for row in rows], request.id
    model = type(rows[0])
    monkeypatch.setattr(
        staged,
        "log_manual_discard_decision",
        MagicMock(side_effect=[None, RuntimeError("boom")]),
    )

    response = await bulk(db, "discard", ids)

    assert b'"processed":1' in response.body
    assert [(await db.get(model, i)).status for i in ids] == ["discarded", "staged"]
    assert [path.exists() for path in files] == [False, True]
    await db.refresh(request)
    assert request.id == request_id
    assert await statuses(db, request) == [S.PENDING, S.STAGED]


@pytest.mark.parametrize("action", ["approve", "discard"])
async def test_only_staged_torrents_can_be_approved_or_discarded(db, monkeypatch, action):
    request = await show(db, (S.DOWNLOADING, AIRED))
    row = await torrent(db, request, "Show.S01E01.1080p", status="approved")
    qbit = AsyncMock()
    qbit.add_torrents_bulk.return_value = []
    monkeypatch.setattr(staged, "QbittorrentService", MagicMock(return_value=qbit))

    response = await bulk(db, action, [row.id])
    await db.refresh(row)

    assert b'"processed":0' in response.body
    assert b"Only staged torrents" in response.body
    qbit.add_torrents_bulk.assert_not_awaited()
    with pytest.raises(HTTPException) as error:
        if action == "approve":
            await staged.approve_staged_torrent(row.id, http_request=MagicMock(), db=db)
        else:
            await discard(db, row)
    assert error.value.status_code == 400


@pytest.mark.parametrize(
    ("health", "blocked"),
    [
        pytest.param("none", True, id="no-health-data"),
        pytest.param("missing", False, id="missing"),
        pytest.param("no-torrent", False, id="no-torrent"),
    ],
)
async def test_downloading_episode_blocks_only_with_a_live_torrent(db, health, blocked):
    request = await show(db, (S.DOWNLOADING, AIRED))
    if health != "no-torrent":
        row = await torrent(db, request, "Show.S01E01.1080p", status="approved")
        if health == "missing":
            db.add(
                DownloadHealth(
                    staged_torrent_id=row.id,
                    request_id=request.id,
                    status=HEALTH_STATUS_MISSING,
                    title=row.title,
                )
            )
            await db.commit()

    assert await SearchService(db)._is_episode_downloading(request.id, 1, 1) is blocked


async def test_delete_download_releases_only_uncovered_episodes(db):
    request = await show(db, (S.COMPLETED, AIRED), (S.DOWNLOADING, AIRED), (S.DOWNLOADING, AIRED))
    pack = await torrent(db, request, "Show.S01.1080p", status="approved")
    await torrent(db, request, "Show.S01E03.1080p", status="approved")
    qbit = AsyncMock()
    qbit.get_torrent_info_or_raise.return_value = None
    qbit.get_torrent_info_by_name_or_raise.return_value = None

    assert (await DownloadQueueService(db, qbit).delete_download(pack)).success

    assert await statuses(db, request) == [S.COMPLETED, S.PENDING, S.DOWNLOADING]

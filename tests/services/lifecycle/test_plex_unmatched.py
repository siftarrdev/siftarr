"""Finished downloads that Plex never matched are surfaced, nothing else."""

import json
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

from app.siftarr.models.activity_log import ActivityLog, EventType
from app.siftarr.models.download_health import DownloadHealth
from app.siftarr.models.request import MediaType, RequestStatus
from app.siftarr.services.admin.plex_polling_service import PlexPollingService
from app.siftarr.services.lifecycle.download_health_service import DownloadHealthService
from tests.factories import make_episode, make_request, make_season, make_staged_torrent

NOW = datetime(2026, 6, 10, tzinfo=UTC)
LONG_AGO = NOW - timedelta(days=30)


async def _download(db, request, *, title="Example", completed_at=None, logged_at=None):
    torrent = await make_staged_torrent(db, request, title=title, status="approved")
    db.add(
        DownloadHealth(
            staged_torrent_id=torrent.id,
            request_id=request.id,
            title=title,
            status="missing",
            missing_since=LONG_AGO,
            completed_at=completed_at,
        )
    )
    if logged_at:
        db.add(
            ActivityLog(
                request_id=request.id,
                event_type=EventType.DOWNLOAD_COMPLETED.value,
                details=json.dumps({"done_torrents": [{"torrent_id": torrent.id}]}),
                created_at=logged_at,
            )
        )
    await db.commit()
    return torrent


async def _movie(db, number, status=RequestStatus.DOWNLOADING):
    return await make_request(db, external_id=f"movie-{number}", status=status)


async def test_only_finished_unmatched_movies_past_the_grace_period_are_listed(db):
    by_health = await _download(db, await _movie(db, 1), completed_at=LONG_AGO)
    by_log = await _download(db, await _movie(db, 2), logged_at=LONG_AGO)
    await _download(db, await _movie(db, 3))  # vanished before finishing
    await _download(db, await _movie(db, 4), completed_at=NOW - timedelta(hours=23))
    await _download(db, await _movie(db, 5, RequestStatus.COMPLETED), completed_at=LONG_AGO)

    items = await DownloadHealthService(db).list_unmatched_in_plex(now=NOW)

    assert {item["torrent_id"] for item in items} == {by_health.id, by_log.id}
    assert {item["finished_on"] for item in items} == {LONG_AGO.date().isoformat()}


async def _show(db, episodes):
    """Create a one-season TV request from (status, air_date) pairs."""
    request = await make_request(db, media_type=MediaType.TV)
    season = await make_season(db, request)
    for number, (status, air_date) in enumerate(episodes, start=1):
        await make_episode(db, season, number, status=status, air_date=air_date)
    await db.commit()
    return request


async def test_tv_flags_only_incomplete_episodes_the_release_could_contain(db):
    before, after = date(2026, 1, 1), date(2026, 6, 1)
    request = await _show(
        db,
        [
            (RequestStatus.COMPLETED, before),
            (RequestStatus.PENDING, before),
            (RequestStatus.PENDING, after),  # aired after the pack finished
        ],
    )
    pack = await _download(db, request, title="Show.S01.1080p", completed_at=LONG_AGO)
    # Its only episode is already complete, so this one must stay quiet.
    await _download(db, request, title="Show.S01E01.1080p", completed_at=LONG_AGO)

    items = await DownloadHealthService(db).list_unmatched_in_plex(now=NOW)

    assert [(item["torrent_id"], item["episodes"]) for item in items] == [(pack.id, ["S01E02"])]


async def test_full_plex_poll_completes_downloaded_episodes_while_others_stay_pending(
    db, monkeypatch
):
    request = await _show(
        db,
        [(RequestStatus.DOWNLOADING, date(2026, 1, 1)), (RequestStatus.PENDING, date(2026, 1, 8))],
    )
    await _download(db, request, title="Show.S01E01.1080p", completed_at=LONG_AGO)
    plex = AsyncMock()
    plex.get_episode_availability.return_value = {(1, 1): True}
    polling = PlexPollingService(db, plex)
    monkeypatch.setattr(polling, "_find_show", AsyncMock(return_value={"rating_key": "1"}))

    await polling.poll()

    assert await DownloadHealthService(db).list_unmatched_in_plex(now=NOW) == []

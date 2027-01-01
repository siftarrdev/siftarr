"""One local request per movie or show, with every Seerr request linked to it."""

from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select, update

from app.siftarr.models.episode import Episode
from app.siftarr.models.request import MediaType, RequestStatus
from app.siftarr.models.request import Request as RequestModel
from app.siftarr.models.request_overseerr_link import RequestOverseerrLink
from app.siftarr.models.season import Season
from app.siftarr.services.admin import settings_service
from app.siftarr.services.lifecycle.overseerr_sync_service import (
    approve_overseerr_request_best_effort,
)
from app.siftarr.services.lifecycle.request_link_service import add_overseerr_link
from tests.factories import make_episode, make_season


@pytest.fixture
def session(db):
    return db


def _seerr_request(request_id: int, tmdb_id: int, media_type: str = "tv") -> dict[str, Any]:
    return {
        "id": request_id,
        "status": "approved",
        "media": {"tmdbId": tmdb_id, "mediaType": media_type, "status": "pending"},
    }


async def _prepare(ov_req, *_args, **_kwargs):
    media = ov_req["media"]
    return settings_service.PreparedOverseerrImport(
        external_id=str(media["tmdbId"]),
        media_type=MediaType.TV if media["mediaType"] == "tv" else MediaType.MOVIE,
        tmdb_id=media["tmdbId"],
        tvdb_id=None,
        title=f"Media {media['tmdbId']}",
        year=None,
        requester_username=ov_req.get("requester"),
        requester_email=None,
        overseerr_request_id=ov_req["id"],
        media_details=None,
        created_at=ov_req.get("created_at"),
    )


async def _run_import(
    db,
    upstream: list[dict[str, Any]],
    *,
    deleted_upstream_ids: frozenset[int] = frozenset(),
    media_details: dict[str, Any] | None = None,
):
    class FakeOverseerrService:
        def __init__(self, settings=None):
            self.settings = settings

        async def get_all_requests(self, status=None):
            return upstream

        async def request_exists(self, request_id):
            return False if request_id in deleted_upstream_ids else None

        async def get_media_details(self, media_type, external_id):
            return media_details

        def normalize_request_status(self, status):
            return str(status).lower()

        def normalize_media_status(self, status):
            return str(status).lower() if status is not None else "unknown"

    class NoopPlexService:
        def __init__(self, settings=None):
            pass

    class ResettingEpisodeSync:
        """Like the real sync, rewrites every episode status from Seerr data."""

        def __init__(self, sync_db, *_args, **_kwargs):
            self.db = sync_db

        async def sync_request(self, request_id):
            season_ids = select(Season.id).where(Season.request_id == request_id)
            await self.db.execute(
                update(Episode)
                .where(Episode.season_id.in_(season_ids))
                .values(status=RequestStatus.PENDING)
            )
            return []

    with (
        patch(
            "app.siftarr.services.lifecycle.episode_sync_service.EpisodeSyncService",
            ResettingEpisodeSync,
        ),
        patch.multiple(
            settings_service,
            OverseerrService=FakeOverseerrService,
            PlexService=NoopPlexService,
            evaluate_imported_request=AsyncMock(return_value=None),
            prepare_overseerr_import=_prepare,
        ),
    ):
        return await settings_service.import_overseerr_requests(
            db, MagicMock(overseerr_sync_concurrency=1)
        )


async def _add_request(db, *, tmdb_id: int, overseerr_request_id: int, **fields) -> RequestModel:
    fields.setdefault("media_type", MediaType.TV)
    fields.setdefault("status", RequestStatus.PENDING)
    request = RequestModel(
        external_id=f"{tmdb_id}-{overseerr_request_id}",
        tmdb_id=tmdb_id,
        title="Show",
        **fields,
    )
    db.add(request)
    await db.flush()
    await add_overseerr_link(db, request, overseerr_request_id)
    await db.commit()
    return request


async def _links(db) -> dict[int, int]:
    rows = await db.execute(
        select(RequestOverseerrLink.overseerr_request_id, RequestOverseerrLink.request_id)
    )
    return dict(rows.tuples().all())


@pytest.mark.asyncio
async def test_second_season_request_links_to_existing_show(session):
    show = await _add_request(session, tmdb_id=136315, overseerr_request_id=32)

    await make_season(session, show, 5, status=RequestStatus.DOWNLOADING, episodes=1)
    await session.commit()

    await _run_import(session, [_seerr_request(32, 136315), _seerr_request(264, 136315)])

    rows = (await session.execute(select(RequestModel))).scalars().all()
    assert [row.id for row in rows] == [show.id]
    assert await _links(session) == {32: show.id, 264: show.id}
    # Resyncing would reset episode statuses, so an active show is left alone.
    episode = (await session.execute(select(Episode))).scalar_one()
    assert episode.status == RequestStatus.DOWNLOADING


@pytest.mark.asyncio
async def test_two_new_requests_for_same_show_in_one_sync_create_one_row(session):
    await _run_import(session, [_seerr_request(279, 211288), _seerr_request(294, 211288)])

    rows = (await session.execute(select(RequestModel))).scalars().all()
    assert len(rows) == 1
    assert set(await _links(session)) == {279, 294}
    synced_at = await settings_service.SettingsStore(session).get(
        settings_service.OVERSEERR_LAST_SYNC_SUCCESS_KEY
    )
    assert synced_at


@pytest.mark.asyncio
async def test_new_request_reactivates_denied_show(session):
    show = await _add_request(
        session,
        tmdb_id=66134,
        overseerr_request_id=102,
        status=RequestStatus.DENIED,
        rejection_reason="Removed from Overseerr",
    )
    season = await make_season(session, show, 1, status=RequestStatus.DENIED, episodes=1)
    await make_episode(session, season, 2, status=RequestStatus.COMPLETED)
    await session.commit()

    await _run_import(session, [_seerr_request(400, 66134)])

    await session.refresh(show)
    assert show.status == RequestStatus.PENDING
    assert show.rejection_reason is None
    episodes = (await session.execute(select(Episode).order_by(Episode.episode_number))).scalars()
    assert RequestStatus.DENIED not in {ep.status for ep in episodes}
    assert (await session.execute(select(RequestModel))).scalars().all() == [show]


@pytest.mark.asyncio
@pytest.mark.parametrize(("requested_season", "imported"), [(5, True), (6, True), (4, False)])
async def test_season_request_for_available_show_depends_on_season(
    session, requested_season, imported
):
    """Seerr keeps a fully owned show "available" when a new season is requested."""
    show = await _add_request(
        session, tmdb_id=82596, overseerr_request_id=10, status=RequestStatus.COMPLETED
    )
    request = _seerr_request(20, 82596)
    request["media"]["status"] = "available"
    request["seasons"] = [{"seasonNumber": requested_season}]
    # Season 6 has no Seerr row at all until some of it exists.
    seasons = [
        {"seasonNumber": 4, "status": "available"},
        {"seasonNumber": 5, "status": "processing"},
    ]

    await _run_import(session, [request], media_details={"mediaInfo": {"seasons": seasons}})

    await session.refresh(show)
    assert (20 in await _links(session)) is imported
    assert show.status == (RequestStatus.PENDING if imported else RequestStatus.COMPLETED)


@pytest.mark.asyncio
async def test_new_season_request_resyncs_unreleased_show(session):
    show = await _add_request(
        session, tmdb_id=82596, overseerr_request_id=10, status=RequestStatus.UNRELEASED
    )
    await make_season(session, show, 6, status=RequestStatus.UNRELEASED, episodes=1)
    await session.commit()

    await _run_import(session, [_seerr_request(20, 82596)])

    # The fake sync marks episodes PENDING, which shows that the resync ran.
    episode = (await session.execute(select(Episode))).scalar_one()
    await session.refresh(episode)
    assert episode.status == RequestStatus.PENDING


@pytest.mark.asyncio
@pytest.mark.parametrize("already_linked", [False, True])
async def test_show_takes_date_and_requester_of_newest_request(session, already_linked):
    """Rows linked before this rule existed must also move up the dashboard."""
    show = await _add_request(
        session,
        tmdb_id=82596,
        overseerr_request_id=68,
        created_at=datetime(2025, 12, 18),
        requester_username="first",
    )
    if already_linked:
        await add_overseerr_link(session, show, 396)
        await session.commit()
    newest = _seerr_request(396, 82596) | {
        "created_at": datetime.fromisoformat("2026-12-28T08:52:22+00:00"),
        "requester": "second",
    }
    oldest = _seerr_request(68, 82596) | {
        "created_at": datetime.fromisoformat("2025-12-18T00:00:00+00:00"),
        "requester": "first",
    }

    await _run_import(session, [newest, oldest])

    await session.refresh(show)
    assert show.created_at.replace(tzinfo=None) == datetime(2026, 12, 28, 8, 52, 22)
    assert show.requester_username == "second"


@pytest.mark.asyncio
async def test_movie_and_show_with_same_tmdb_number_stay_separate(session):
    await _add_request(session, tmdb_id=500, overseerr_request_id=1, media_type=MediaType.MOVIE)

    await _run_import(session, [_seerr_request(1, 500, "movie"), _seerr_request(2, 500, "tv")])

    rows = (await session.execute(select(RequestModel))).scalars().all()
    assert sorted(row.media_type for row in rows) == [MediaType.MOVIE, MediaType.TV]


@pytest.mark.asyncio
async def test_deleting_one_season_request_keeps_show_active(session):
    show = await _add_request(session, tmdb_id=211288, overseerr_request_id=279)
    await add_overseerr_link(session, show, 294)
    await session.commit()

    await _run_import(session, [_seerr_request(294, 211288)], deleted_upstream_ids=frozenset({279}))

    await session.refresh(show)
    assert show.status == RequestStatus.PENDING
    assert show.overseerr_request_id == 294
    assert await _links(session) == {294: show.id}


@pytest.mark.asyncio
async def test_deleting_every_linked_request_denies_show_without_reimport(session):
    show = await _add_request(session, tmdb_id=211288, overseerr_request_id=279)
    await add_overseerr_link(session, show, 294)
    await session.commit()

    await _run_import(session, [], deleted_upstream_ids=frozenset({279, 294}))
    await session.refresh(show)
    assert show.status == RequestStatus.DENIED

    # Seerr can still list a request it has deleted for a short time; it must not
    # come back as a new row.
    await _run_import(session, [_seerr_request(294, 211288)])
    assert len((await session.execute(select(RequestModel))).scalars().all()) == 1


@pytest.mark.asyncio
async def test_approval_approves_every_linked_seerr_request(session):
    show = await _add_request(session, tmdb_id=136315, overseerr_request_id=32)
    await add_overseerr_link(session, show, 264)
    await session.commit()

    service = MagicMock()
    service.approve_request = AsyncMock(return_value=True)
    with patch(
        "app.siftarr.services.lifecycle.overseerr_sync_service.OverseerrService",
        return_value=service,
    ):
        assert await approve_overseerr_request_best_effort(session, show, reason="test")

    approved = sorted(call.args[0] for call in service.approve_request.await_args_list)
    assert approved == [32, 264]


@pytest.mark.asyncio
async def test_webhook_season_request_links_to_existing_show(session):
    from fastapi import BackgroundTasks

    from app.siftarr.routers.webhooks import OverseerrWebhookPayload, receive_overseerr_webhook

    show = await _add_request(session, tmdb_id=211288, overseerr_request_id=279)
    payload = OverseerrWebhookPayload.model_validate(
        {
            "event": "mediarequested",
            "media": {"media_type": "tv", "tmdbid": 211288, "requested_seasons": [4]},
            "request": {"id": 294},
        }
    )
    background = BackgroundTasks()

    result = await receive_overseerr_webhook(payload, background, session)

    assert result == {"status": "linked", "request_id": show.id}
    assert len((await session.execute(select(RequestModel))).scalars().all()) == 1
    assert await _links(session) == {279: show.id, 294: show.id}
    # The show is already active, so the new link must not start another search.
    assert background.tasks == []


@pytest.mark.parametrize(
    ("synced_id", "status", "links"), [(279, "linked", {279, 294}), (294, "duplicate", {294})]
)
async def test_webhook_uses_row_that_a_sync_adds_during_the_metadata_fetch(
    session, session_maker, monkeypatch, synced_id, status, links
):
    from fastapi import BackgroundTasks

    from app.siftarr.routers import webhooks

    async def fetch_while_sync_imports(*_args):
        async with session_maker() as sync_session:
            await _add_request(sync_session, tmdb_id=211288, overseerr_request_id=synced_id)
            await sync_session.commit()
        return "Show", 2024

    monkeypatch.setattr(webhooks, "extract_media_title_and_year", fetch_while_sync_imports)
    payload = webhooks.OverseerrWebhookPayload.model_validate(
        {
            "event": "mediarequested",
            "media": {"media_type": "tv", "tmdbid": 211288},
            "request": {"id": 294},
        }
    )

    result = await webhooks.receive_overseerr_webhook(payload, BackgroundTasks(), session)

    assert result["status"] == status
    (show,) = (await session.execute(select(RequestModel))).scalars().all()
    assert await _links(session) == dict.fromkeys(links, show.id)

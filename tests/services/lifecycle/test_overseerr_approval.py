"""Seerr approval is sent once per linked request and backs off on failure."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.siftarr.models import ActivityLog, Base, RequestOverseerrLink
from app.siftarr.models.request import MediaType, Request, RequestStatus
from app.siftarr.services.lifecycle import overseerr_sync_service as sync
from app.siftarr.services.lifecycle.request_link_service import add_overseerr_link


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'approval.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def seerr(monkeypatch):
    service = MagicMock()
    service.approve_request = AsyncMock(return_value=True)
    service.get_request = AsyncMock(return_value=None)
    monkeypatch.setattr(sync, "OverseerrService", MagicMock(return_value=service))
    monkeypatch.setattr(sync, "_retry_after", {})
    return service


async def _add_request(sessions, *, link=True):
    async with sessions() as db:
        request = Request(
            external_id="1",
            title="Show",
            media_type=MediaType.TV,
            status=RequestStatus.DOWNLOADING,
            overseerr_request_id=32,
        )
        db.add(request)
        await db.flush()
        if link:
            await add_overseerr_link(db, request, 32)
        await db.commit()
    return request


async def _approve(sessions, request, **kwargs):
    """Approve in a session that never commits, like the download check."""
    async with sessions() as db:
        await sync.approve_overseerr_request_best_effort(db, request, reason="test", **kwargs)


async def _log_statuses(sessions):
    async with sessions() as db:
        logs = await db.scalars(select(ActivityLog).order_by(ActivityLog.id))
        return [log.event_type for log in logs]


def _posted(seerr):
    return [call.args[0] for call in seerr.approve_request.await_args_list]


@pytest.mark.parametrize("link", [True, False])
async def test_approved_request_is_not_posted_again(sessions, seerr, link):
    request = await _add_request(sessions, link=link)

    await _approve(sessions, request)
    await _approve(sessions, request, ignore_backoff=True)

    assert _posted(seerr) == [32]
    assert await _log_statuses(sessions) == ["request_status_changed"]


@pytest.mark.parametrize("seerr_status", [2, 5])
async def test_rejection_of_an_approved_request_writes_no_error(sessions, seerr, seerr_status):
    request = await _add_request(sessions)
    seerr.approve_request.return_value = False
    seerr.get_request.return_value = {"status": seerr_status}

    await _approve(sessions, request)
    await _approve(sessions, request)

    assert _posted(seerr) == [32]
    assert await _log_statuses(sessions) == []


@pytest.mark.parametrize("upstream", [None, {"status": 1}])
async def test_real_failure_backs_off_but_not_for_the_user(sessions, seerr, monkeypatch, upstream):
    clock = 1000.0
    monkeypatch.setattr(sync, "monotonic", lambda: clock)
    request = await _add_request(sessions)
    seerr.approve_request.return_value = False
    seerr.get_request.return_value = upstream

    await _approve(sessions, request)
    await _approve(sessions, request)
    assert _posted(seerr) == [32]
    assert await _log_statuses(sessions) == ["error"]

    await _approve(sessions, request, ignore_backoff=True)
    assert _posted(seerr) == [32, 32]

    clock += 3601
    seerr.approve_request.return_value = True
    await _approve(sessions, request)
    assert _posted(seerr) == [32, 32, 32]
    assert (await _log_statuses(sessions))[-1] == "request_status_changed"


async def test_request_linked_later_is_approved(sessions, seerr):
    request = await _add_request(sessions)
    await _approve(sessions, request)

    async with sessions() as db:
        await add_overseerr_link(db, request, 264)
        await db.commit()
    await _approve(sessions, request)

    assert _posted(seerr) == [32, 264]


async def test_approval_does_not_commit_the_callers_changes(sessions, seerr):
    request = await _add_request(sessions)

    async with sessions() as db:
        row = await db.get(Request, request.id)
        row.title = "Uncommitted"
        await sync.approve_overseerr_request_best_effort(db, row, reason="test")
        await db.rollback()

    async with sessions() as db:
        assert (await db.get(Request, request.id)).title == "Show"
        assert (await db.scalars(select(RequestOverseerrLink.approved_at))).all() == [None]

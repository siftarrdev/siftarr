"""Search streams stay alive, report failures and clean up on disconnect."""

import asyncio
import json
from collections.abc import Callable

import pytest
from sqlalchemy import select

from app.siftarr import database
from app.siftarr.models import SearchRun
from app.siftarr.models.request import MediaType
from app.siftarr.models.request import RequestStatus as S
from app.siftarr.routers import search_sse
from app.siftarr.services.integrations.prowlarr_service import ProwlarrSearchResult, ProwlarrService
from app.siftarr.services.request_service import load_request_or_404
from tests.factories import make_episode, make_request, make_season


@pytest.fixture(autouse=True)
def detached_sessions(monkeypatch, session_maker):
    monkeypatch.setattr(database, "async_session_maker", session_maker)
    monkeypatch.setattr(search_sse, "HEARTBEAT_SECONDS", 0.02)


class Indexer:
    """Stands in for ProwlarrService._search."""

    def __init__(self) -> None:
        self.error_for: Callable[[str], str | None] = lambda query: None
        self.block_for: Callable[[str], bool] = lambda query: False
        self.release = asyncio.Event()
        self.blocked = asyncio.Event()
        self.cancelled = False

    async def search(self, params, **_kwargs) -> ProwlarrSearchResult:
        query = str(params["query"])
        if self.block_for(query):
            self.blocked.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        return ProwlarrSearchResult(releases=[], query_time_ms=1, error=self.error_for(query))


@pytest.fixture
def indexer(monkeypatch) -> Indexer:
    fake = Indexer()

    async def _search(_self, params, **kwargs):
        return await fake.search(params, **kwargs)

    monkeypatch.setattr(ProwlarrService, "_search", _search)
    return fake


@pytest.fixture
async def show(db):
    request = await make_request(db, media_type=MediaType.TV, title="Show", year=2020, tvdb_id=1)
    for number in (1, 2):
        season = await make_season(db, request, number)
        await make_episode(db, season, 1)
    await db.commit()
    return await load_request_or_404(db, request.id)


def _event(chunk: str) -> dict:
    return json.loads(chunk.removeprefix("data: "))


async def _events(response) -> list[dict]:
    async with asyncio.timeout(5):
        return [_event(chunk) async for chunk in response.body_iterator]


async def _read_until(response, *phases: str) -> list[dict]:
    seen: list[dict] = []
    wanted = set(phases)
    async with asyncio.timeout(5):
        async for chunk in response.body_iterator:
            seen.append(_event(chunk))
            wanted.discard(seen[-1]["phase"])
            if not wanted:
                return seen
    raise AssertionError(f"stream ended without {wanted}")


async def _run_statuses(session_maker) -> list[str]:
    async with session_maker() as session:
        return list((await session.scalars(select(SearchRun.status))).all())


async def test_slow_targeted_search_sends_progress_and_heartbeats(db, show, indexer):
    indexer.block_for = lambda query: "S02" in query
    response = await search_sse.stream_tv_multi_season_search(show.id, db)

    await _read_until(response, "pack_query_done", "heartbeat")

    indexer.release.set()
    assert (await _events(response))[-1]["phase"] == "complete"


@pytest.mark.parametrize("kind", ["episode", "season"])
async def test_indexer_failure_is_an_error_not_an_empty_result(db, show, indexer, kind):
    indexer.error_for = lambda query: "HTTP 500"
    response = await (
        search_sse.stream_tv_episode_search(show.id, 1, 1, db)
        if kind == "episode"
        else search_sse.stream_tv_season_pack_search(show.id, 1, db)
    )

    last = (await _events(response))[-1]

    assert last["phase"] == "error"
    assert "HTTP 500" in last["message"]


async def test_empty_season_search_completes(db, show, indexer):
    events = await _events(await search_sse.stream_tv_season_pack_search(show.id, 1, db))

    assert events[-1]["phase"] == "complete"
    assert events[-1]["releases"] == []


async def test_disconnect_cancels_an_episode_search_and_finalizes_its_run(
    db, show, indexer, session_maker
):
    indexer.block_for = lambda query: True
    response = await search_sse.stream_tv_episode_search(show.id, 1, 1, db)

    async def consume() -> None:
        async for _ in response.body_iterator:
            pass

    client = asyncio.create_task(consume())
    async with asyncio.timeout(5):
        await indexer.blocked.wait()
        client.cancel()
        await asyncio.gather(client, return_exceptions=True)
        await asyncio.gather(*search_sse._search_tasks, return_exceptions=True)

    assert indexer.cancelled
    assert await _run_statuses(session_maker) == ["failed"]


@pytest.mark.parametrize(
    ("failing", "phase", "run_status"),
    [("Show", "error", "failed"), ("S01", "complete", "completed")],
    ids=["every query fails", "some queries fail"],
)
async def test_whole_show_search_reports_indexer_failures(
    db, show, indexer, session_maker, failing, phase, run_status
):
    indexer.error_for = lambda query: "HTTP 500" if failing in query else None

    last = (await _events(await search_sse.stream_search_request(show.id, db=db)))[-1]

    assert last["phase"] == phase
    assert "indexer queries failed: HTTP 500" in last["message"]
    assert await _run_statuses(session_maker) == [run_status]


async def test_failed_movie_search_is_an_error(db, indexer):
    movie = await make_request(db, title="Film", year=2020, tmdb_id=5)
    await db.commit()
    indexer.error_for = lambda query: "HTTP 500"

    last = (await _events(await search_sse.stream_search_request(movie.id, db=db)))[-1]

    assert last["phase"] == "error"
    assert "HTTP 500" in last["message"]


async def test_crashed_movie_search_does_not_stay_searching(db, indexer, session_maker):
    movie = await make_request(db, title="Film", year=2020, tmdb_id=5)
    await db.commit()

    def crash(query):
        raise RuntimeError("boom")

    indexer.error_for = crash

    last = (await _events(await search_sse.stream_search_request(movie.id, db=db)))[-1]

    assert last["phase"] == "error"
    async with session_maker() as session:
        assert (await load_request_or_404(session, movie.id)).status == S.PENDING
    assert await _run_statuses(session_maker) == ["failed"]


async def test_bulk_search_reports_each_item_as_it_finishes(db, indexer):
    ids = []
    for index, title in enumerate(("First", "Second")):
        movie = await make_request(
            db, title=title, year=2020, tmdb_id=10 + index, external_id=title
        )
        ids.append(movie.id)
    await db.commit()
    indexer.block_for = lambda query: "Second" in query
    response = await search_sse.stream_bulk_search(ids, False, db)

    progress = await _read_until(response, "searching", "heartbeat")

    assert [e["title"] for e in progress if e["phase"] == "searching"] == ["First"]
    indexer.release.set()
    assert (await _events(response))[-1]["phase"] == "complete"

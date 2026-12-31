"""SSE streaming endpoints for search and TV inspect operations."""

import asyncio
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import AsyncSession

from app.siftarr import database
from app.siftarr.database import get_db
from app.siftarr.models.request import MediaType
from app.siftarr.models.request import Request as RequestModel
from app.siftarr.routers.dashboard_actions import _load_all_pending_search_requests
from app.siftarr.services.admin.settings_service import build_sse_progress, serialize_sse
from app.siftarr.services.dashboard.dashboard_service import (
    serialize_tv_search_response,
)
from app.siftarr.services.dashboard.search_service import SearchService
from app.siftarr.services.request_service import load_request_or_404, validate_tv_request
from app.siftarr.services.utils.sse import sse_response

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/requests", tags=["search-sse"])

_tv_search_cancel_events: dict[int, asyncio.Event] = {}

# The dashboard gives up on a stream after 60 s without an event.
HEARTBEAT_SECONDS = 15.0

# Strong references: a search may outlive the stream that started it.
_search_tasks: set[asyncio.Task] = set()


def _start_search(coroutine) -> asyncio.Task:
    task = asyncio.create_task(coroutine)
    _search_tasks.add(task)
    task.add_done_callback(_search_tasks.discard)
    return task


async def _with_heartbeats(events: AsyncGenerator[str]) -> AsyncIterator[str]:
    """Add a ``data:`` heartbeat whenever ``events`` is quiet.

    SSE comments never reach ``onmessage``, so the heartbeat is a real event.
    """
    pending: asyncio.Future[str] | None = None
    try:
        while True:
            pending = pending or asyncio.ensure_future(anext(events))
            done, _ = await asyncio.wait({pending}, timeout=HEARTBEAT_SECONDS)
            if not done:
                yield serialize_sse(build_sse_progress("heartbeat"))
                continue
            finished, pending = pending, None
            try:
                event = finished.result()
            except StopAsyncIteration:
                return
            yield event
    finally:
        # Client disconnect: cancelling the pending step, or closing the idle
        # generator, runs its cleanup.
        if pending is not None:
            pending.cancel()
        else:
            await events.aclose()


async def _progress_until_done(task: asyncio.Task, queue: asyncio.Queue[dict]):
    """Yield queued progress events while ``task`` runs."""
    while not task.done() or not queue.empty():
        try:
            yield serialize_sse(await asyncio.wait_for(queue.get(), timeout=0.1))
        except TimeoutError:
            continue


def _failure_message(result: dict) -> str | None:
    """Return why a request search failed, or ``None`` when it ran."""
    if result.get("search_failed"):
        return f"Search failed: {result['search_failed']}"
    if result.get("status") in {"error", "failed"}:
        return f"Search failed: {result.get('message') or 'unknown error'}"
    return None


async def _new_detached_session() -> AsyncSession:
    if database.async_session_maker is None:
        database.init_engine()
    assert database.async_session_maker is not None
    return database.async_session_maker()


@asynccontextmanager
async def _stream_session(fallback_db: AsyncSession) -> AsyncIterator[AsyncSession]:
    """Yield a session that stays usable for the life of a streaming response.

    A ``Depends(get_db)`` session is closed before the StreamingResponse body
    runs, so any ORM work inside the generator fails with ``greenlet_spawn has
    not been called``. Streams therefore run on their own detached session, and
    only fall back to the request-scoped one when no session maker is
    configured (unit tests injecting a session directly).
    """
    if database.async_session_maker is None:
        yield fallback_db
        return
    async with await _new_detached_session() as db:
        yield db
        # Detached sessions are not committed by the request lifecycle, so any
        # work the stream left pending would be rolled back on close.
        await db.commit()


async def _run_request_search_detached(
    request_id: int,
    fallback_db: AsyncSession,
    progress_callback=None,
    search_mode: str = "new",
    cancellation_check=None,
) -> dict:
    async with _stream_session(fallback_db) as db:
        request = await load_request_or_404(db, request_id)
        service = SearchService(db)
        if request.media_type == MediaType.TV:
            result = await service.process_request_search(
                request,
                progress_callback=progress_callback,
                search_mode=search_mode,
                cancellation_check=cancellation_check,
            )
        else:
            result = await service.process_request_search(
                request, progress_callback=progress_callback
            )
        return {
            "request_id": request_id,
            "title": request.title,
            "media_type": request.media_type.value,
            **result,
        }


async def _run_bulk_search_detached(
    request_ids: list[int],
    *,
    search_all_pending: bool = False,
    fallback_db: AsyncSession | None = None,
    fallback_request_items: list[tuple[int | None, RequestModel | None]] | None = None,
    on_result: Callable[[dict], Awaitable[None]] | None = None,
    stop_check: Callable[[], bool] | None = None,
) -> list[dict]:
    if database.async_session_maker is None and fallback_db is not None:
        return await _run_bulk_search_with_session(
            request_ids,
            fallback_db,
            search_all_pending=search_all_pending,
            commit_each=False,
            request_items=fallback_request_items,
            on_result=on_result,
            stop_check=stop_check,
        )

    async with await _new_detached_session() as db:
        return await _run_bulk_search_with_session(
            request_ids,
            db,
            search_all_pending=search_all_pending,
            commit_each=True,
            on_result=on_result,
            stop_check=stop_check,
        )


async def _run_bulk_search_with_session(
    request_ids: list[int],
    db: AsyncSession,
    *,
    search_all_pending: bool = False,
    commit_each: bool = True,
    request_items: list[tuple[int | None, RequestModel | None]] | None = None,
    on_result: Callable[[dict], Awaitable[None]] | None = None,
    stop_check: Callable[[], bool] | None = None,
) -> list[dict]:
    if request_items is not None:
        pass
    elif search_all_pending is True:
        requests = await _load_all_pending_search_requests(db)
        request_items: list[tuple[int | None, RequestModel | None]] = [
            (request.id, request) for request in requests
        ]
    else:
        request_items = [(req_id, None) for req_id in request_ids]

    results: list[dict] = []
    # A rollback expires every loaded row, so read ids and titles up front.
    labels = [(r.id, r.title) if r else (req_id, None) for req_id, r in request_items]
    for (req_id, loaded_request), (label_id, title) in zip(request_items, labels, strict=True):
        if stop_check is not None and stop_check():
            break
        try:
            if loaded_request is not None:
                await _refresh_if_expired(db, loaded_request)
            request = loaded_request or await load_request_or_404(db, req_id or 0)
            label_id, title = request.id, request.title
            service = SearchService(db)
            result = await service.process_request_search(request)
            if commit_each:
                await db.commit()
        except Exception as exc:
            logger.exception("Detached bulk search failed for request_id=%s", req_id)
            result = {"status": "failed", "message": str(exc)}
            if commit_each:
                await db.rollback()
        results.append({"request_id": label_id, "title": title, **result})
        if on_result is not None:
            await on_result(results[-1])
    return results


async def _refresh_if_expired(db: AsyncSession, request: RequestModel) -> None:
    """Reload a row that an earlier rollback expired."""
    state = inspect(request, raiseerr=False)
    if state is not None and state.expired_attributes:
        await db.refresh(request)


def _tv_search_mode_label(search_mode: str) -> str:
    return "Full search" if search_mode == "full" else "Search for new"


async def _search_request_generator(request_id: int, db: AsyncSession, *, search_mode: str = "new"):
    cancel_event = asyncio.Event()
    search_task: asyncio.Task | None = None
    previous_event = _tv_search_cancel_events.get(request_id)
    if previous_event is not None:
        previous_event.set()
    _tv_search_cancel_events[request_id] = cancel_event
    try:
        request = await load_request_or_404(db, request_id)
        progress_queue: asyncio.Queue[dict] = asyncio.Queue()

        async def progress_callback(payload: dict) -> None:
            await progress_queue.put(payload)

        is_tv = request.media_type == MediaType.TV
        search_task = _start_search(
            _run_request_search_detached(
                request_id,
                db,
                progress_callback=progress_callback if is_tv else None,
                search_mode=search_mode,
                cancellation_check=cancel_event.is_set,
            )
        )
        if is_tv:
            mode_label = _tv_search_mode_label(search_mode)
            logger.info(
                "TV %s stream started: request_id=%s title=%s source=prowlarr",
                mode_label,
                request_id,
                request.title,
            )
            async for event in _progress_until_done(search_task, progress_queue):
                yield event

            result = await asyncio.shield(search_task)
            complete_message = (
                result.get("message")
                if result.get("cancelled")
                else (
                    f"TV {mode_label} complete: evaluated releases, applied auto-stage/select rules "
                    "for actionable episodes, and refreshed DB-backed buckets."
                )
            )
            logger.info(
                "TV %s stream done: request_id=%s title=%s status=%s source=prowlarr",
                mode_label,
                request_id,
                request.title,
                result.get("status"),
            )
            failure = None if result.get("cancelled") else _failure_message(result)
            if failure:
                yield serialize_sse(
                    build_sse_progress("error", percent=100, message=failure, result=result)
                )
                return
            if result.get("warning"):
                complete_message = f"Results are incomplete. {result['warning']}"
            yield serialize_sse(
                build_sse_progress(
                    "complete",
                    percent=100,
                    warning=result.get("warning"),
                    message=complete_message,
                    result=result,
                    reload_details=True,
                    buckets_source="db",
                )
            )
            return

        yield serialize_sse(
            build_sse_progress(
                "starting",
                percent=5,
                message=f"Starting search for {request.title}…",
            )
        )
        if request.year is None and (request.tmdb_id or request.tvdb_id):
            yield serialize_sse(
                build_sse_progress(
                    "backfilling",
                    percent=15,
                )
            )
        yield serialize_sse(
            build_sse_progress(
                "searching",
                percent=50,
                message="Querying indexers and evaluating releases…",
            )
        )

        result = await asyncio.shield(search_task)
        failure = _failure_message(result)
        if failure:
            yield serialize_sse(
                build_sse_progress("error", percent=100, message=failure, result=result)
            )
            return
        yield serialize_sse(
            build_sse_progress(
                "complete",
                percent=100,
                message=result.get("message", "Search complete"),
                result=result,
            )
        )
    except Exception as exc:
        logger.exception("SSE search failed for request_id=%s", request_id)
        yield serialize_sse(
            build_sse_progress(
                "error",
                percent=100,
                message=f"Search failed: {str(exc) or type(exc).__name__}",
            )
        )
    finally:
        cancel_event.set()

        def remove_cancel_event(_task=None) -> None:
            if _tv_search_cancel_events.get(request_id) is cancel_event:
                _tv_search_cancel_events.pop(request_id, None)

        if search_task is not None and not search_task.done():
            search_task.add_done_callback(remove_cancel_event)
        else:
            remove_cancel_event()


async def _bulk_search_generator(
    request_ids: list[int], db: AsyncSession, *, search_all_pending: bool = False
):
    stopped = asyncio.Event()  # Set on disconnect: start no further searches.
    try:
        if search_all_pending is True:
            requests = await _load_all_pending_search_requests(db)
            request_items: list[tuple[int | None, RequestModel | None]] = [
                (request.id, request) for request in requests
            ]
        else:
            request_items: list[tuple[int | None, RequestModel | None]] = [
                (req_id, None) for req_id in request_ids
            ]

        total = len(request_items)
        progress_queue: asyncio.Queue[dict] = asyncio.Queue()
        finished = 0

        async def on_result(result: dict) -> None:
            nonlocal finished
            finished += 1
            await progress_queue.put(
                build_sse_progress(
                    "searching",
                    percent=int(5 + finished / total * 90),
                    current=finished,
                    total=total,
                    title=result.get("title"),
                )
            )

        yield serialize_sse(
            build_sse_progress(
                "starting",
                percent=5,
                total=total,
            )
        )
        search_task = _start_search(
            _run_bulk_search_detached(
                request_ids,
                search_all_pending=search_all_pending,
                fallback_db=db,
                fallback_request_items=request_items,
                on_result=on_result,
                stop_check=stopped.is_set,
            )
        )
        async for event in _progress_until_done(search_task, progress_queue):
            yield event
        results = await asyncio.shield(search_task)
        failures = [message for result in results if (message := _failure_message(result))]
        if results and len(failures) == len(results):
            yield serialize_sse(
                build_sse_progress(
                    "error",
                    percent=100,
                    message=f"All {len(results)} searches failed. {failures[0]}",
                    results=results,
                )
            )
            return
        warning = (
            f"{len(failures)} of {len(results)} searches failed. {failures[0]}"
            if failures
            else None
        )
        yield serialize_sse(
            build_sse_progress(
                "complete",
                percent=100,
                results=results,
                warning=warning,
            )
        )
    except Exception as exc:
        logger.exception("SSE bulk search failed")
        yield serialize_sse(
            build_sse_progress(
                "error",
                percent=100,
                message=str(exc),
            )
        )
    finally:
        stopped.set()


async def _tv_targeted_search_generator(
    request_id: int,
    db: AsyncSession,
    search: Callable[
        [SearchService, RequestModel, Callable[[dict], Awaitable[None]]], Awaitable[Any]
    ],
    error_log: tuple[Any, ...],
    *,
    include_known_total_seasons: bool = False,
):
    """Stream a targeted TV search (season pack, multi-season, or single episode).

    ``error_log`` is ``(format, *args)`` for the failure log message. The search
    is cancelled when the client disconnects.
    """
    progress_queue: asyncio.Queue[dict] = asyncio.Queue()

    async def run_search() -> dict[str, object]:
        # The task owns the session, so cancellation cleans up inside the task.
        async with _stream_session(db) as session:
            request = await load_request_or_404(session, request_id)
            validate_tv_request(request)
            data = await search(SearchService(session), request, progress_queue.put)
            return serialize_tv_search_response(data)

    search_task: asyncio.Task | None = None
    try:
        yield serialize_sse(build_sse_progress("starting", percent=5))
        search_task = _start_search(run_search())
        yield serialize_sse(
            build_sse_progress("searching", percent=10, message="Querying indexers…")
        )
        async for event in _progress_until_done(search_task, progress_queue):
            yield event
        serialized = await search_task
        if serialized.get("error"):
            yield serialize_sse(
                build_sse_progress(
                    "error", percent=100, message=f"Search failed: {serialized['error']}"
                )
            )
            return
        extra: dict[str, Any] = (
            {"known_total_seasons": serialized.get("known_total_seasons")}
            if include_known_total_seasons
            else {}
        )
        if serialized.get("warning"):
            extra["warning"] = serialized["warning"]
            extra["message"] = f"Results are incomplete. {serialized['warning']}"
        yield serialize_sse(
            build_sse_progress(
                "complete",
                percent=100,
                releases=serialized.get("releases", []),
                scope=serialized.get("scope"),
                **extra,
            )
        )
    except Exception as exc:
        logger.exception(*error_log)
        yield serialize_sse(
            build_sse_progress(
                "error",
                percent=100,
                message=f"Search failed: {str(exc) or type(exc).__name__}",
            )
        )
    finally:
        if search_task is not None and not search_task.done():
            search_task.cancel()


def _tv_season_pack_generator(request_id: int, season_number: int, db: AsyncSession):
    """Stream a targeted season-pack search."""
    return _tv_targeted_search_generator(
        request_id,
        db,
        lambda service, request, progress_callback: service.search_season_packs(
            request, season_number=season_number, progress_callback=progress_callback
        ),
        (
            "SSE season-pack search failed for request_id=%s season=%s",
            request_id,
            season_number,
        ),
    )


def _tv_multi_season_generator(request_id: int, db: AsyncSession):
    """Stream a targeted multi-season pack search."""
    return _tv_targeted_search_generator(
        request_id,
        db,
        lambda service, request, progress_callback: service.search_multi_season_packs(
            request, request_id=request_id, progress_callback=progress_callback
        ),
        ("SSE multi-season search failed for request_id=%s", request_id),
        include_known_total_seasons=True,
    )


def _tv_episode_generator(
    request_id: int, season_number: int, episode_number: int, db: AsyncSession
):
    """Stream a targeted single-episode search."""
    return _tv_targeted_search_generator(
        request_id,
        db,
        lambda service, request, progress_callback: service.search_episode(
            request,
            season_number=season_number,
            episode_number=episode_number,
            progress_callback=progress_callback,
        ),
        (
            "SSE episode search failed for request_id=%s season=%s episode=%s",
            request_id,
            season_number,
            episode_number,
        ),
    )


@router.get("/bulk/search/stream")
async def stream_bulk_search(
    request_ids: list[int] = Query(default=[]),
    search_all_pending: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
):
    return sse_response(
        _with_heartbeats(
            _bulk_search_generator(request_ids, db, search_all_pending=search_all_pending)
        ),
    )


@router.get("/{request_id}/search/stream")
async def stream_search_request(
    request_id: int,
    search_mode: str = "new",
    db: AsyncSession = Depends(get_db),
):
    """Primary dashboard search stream; TV uses Search for new by default."""
    if search_mode not in {"new", "full"}:
        raise HTTPException(status_code=422, detail="search_mode must be 'new' or 'full'")
    return sse_response(
        _with_heartbeats(_search_request_generator(request_id, db, search_mode=search_mode)),
    )


@router.post("/{request_id}/search/cancel")
async def cancel_search_request(request_id: int) -> dict[str, object]:
    """Ask an active whole-request TV search to stop scheduling new queries."""
    cancel_event = _tv_search_cancel_events.get(request_id)
    if cancel_event is None:
        raise HTTPException(status_code=409, detail="No active TV search found.")
    cancel_event.set()
    return {"cancelled": True, "message": "Cancellation requested."}


@router.get("/{request_id}/seasons/{season_number}/season-packs/search/stream")
async def stream_tv_season_pack_search(
    request_id: int,
    season_number: int,
    db: AsyncSession = Depends(get_db),
):
    """Stream a targeted TV search; whole-request searches use /{id}/search/stream."""
    return sse_response(
        _with_heartbeats(_tv_season_pack_generator(request_id, season_number, db)),
    )


@router.get("/{request_id}/multi-season-packs/search/stream")
async def stream_tv_multi_season_search(
    request_id: int,
    db: AsyncSession = Depends(get_db),
):
    """Stream a targeted TV search; whole-request searches use /{id}/search/stream."""
    return sse_response(
        _with_heartbeats(_tv_multi_season_generator(request_id, db)),
    )


@router.get("/{request_id}/seasons/{season_number}/episodes/{episode_number}/search/stream")
async def stream_tv_episode_search(
    request_id: int,
    season_number: int,
    episode_number: int,
    db: AsyncSession = Depends(get_db),
):
    """Stream a targeted TV search; whole-request searches use /{id}/search/stream."""
    return sse_response(
        _with_heartbeats(_tv_episode_generator(request_id, season_number, episode_number, db)),
    )

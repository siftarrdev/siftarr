"""The migration that merges duplicate requests before adding the unique index."""

import sqlite3
from datetime import UTC, date, datetime

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

from app.siftarr.models import (
    ActivityLog,
    Base,
    DownloadHealth,
    Episode,
    MediaType,
    Release,
    ReleaseDisposition,
    Request,
    RequestOverseerrLink,
    RequestStatus,
    SearchRun,
    SearchRunCandidate,
    Season,
    StagedTorrent,
    StatsReleaseFact,
    StatsRuleOutcome,
    StatsTimingEvent,
)

S = RequestStatus


def _request(external_id: str, status: S, **values) -> Request:
    return Request(
        external_id=external_id,
        media_type=MediaType.TV,
        tmdb_id=7,
        title="Show",
        status=status,
        **values,
    )


def _season(request: Request, number: int, *episodes: tuple[int, S, str | None]) -> Season:
    return Season(
        request=request,
        season_number=number,
        episodes=[
            Episode(
                episode_number=n,
                status=status,
                title=title,
                air_date=date(2020, 1, 1) if title else None,
            )
            for n, status, title in episodes
        ],
    )


def _children(request: Request, tag: str) -> list:
    """One row in every table that points at a request."""
    run = SearchRun(request_id=request.id)
    return [
        StagedTorrent(
            request_id=request.id,
            torrent_path="",
            json_path="",
            original_filename=tag,
            title=tag,
            size=1,
            indexer="i",
        ),
        ActivityLog(request_id=request.id, event_type="error"),
        Release(request_id=request.id, title=tag, size=1, download_url="u", indexer="i"),
        run,
        StatsReleaseFact(request_id=request.id, title=tag, selection_source="rule"),
        StatsRuleOutcome(
            request_id=request.id, release_title=tag, rule_name="r", matched=1, outcome="pass"
        ),
        StatsTimingEvent(request_id=request.id, event_name="search"),
    ]


def test_merges_duplicates_without_orphans_and_enforces_one_active_row(tmp_path):
    path = tmp_path / "duplicates.db"
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", f"sqlite:///{path}")
    command.upgrade(config, "e3f4a5b6c7d8")
    engine = create_engine(f"sqlite:///{path}")

    with Session(engine) as db:
        db.execute(text("DROP INDEX uq_requests_active_media"))
        old = _request(
            "7", S.PENDING, created_at=datetime(2025, 1, 1, tzinfo=UTC), plex_rating_key="key"
        )
        linked = _request("7-292", S.PENDING, overseerr_request_id=292)
        denied = _request("7-1", S.DENIED)
        _season(old, 1, (1, S.COMPLETED, "Pilot"), (2, S.PENDING, "Two"))
        _season(old, 2, (1, S.DOWNLOADING, "Return"))
        _season(linked, 1, (1, S.PENDING, None), (2, S.COMPLETED, None))
        db.add_all([old, linked, denied])
        db.flush()
        db.add(RequestOverseerrLink(request_id=linked.id, overseerr_request_id=292))
        for request, tag in ((old, "old"), (linked, "new")):
            rows = _children(request, tag)
            db.add_all(rows)
            db.flush()
            run, torrent = rows[3], rows[0]
            db.add_all(
                [
                    SearchRunCandidate(
                        search_run_id=run.id, request_id=request.id, title=tag, status="passed"
                    ),
                    DownloadHealth(staged_torrent_id=torrent.id, request_id=request.id, title=tag),
                ]
            )
        # The same release identity on both rows: the permanent rejection wins.
        db.add_all(
            [
                ReleaseDisposition(request_id=old.id, release_key="k", kind="rejected"),
                ReleaseDisposition(
                    request_id=linked.id,
                    release_key="k",
                    kind="cooldown",
                    expires_at=datetime(2030, 1, 1, tzinfo=UTC),
                ),
            ]
        )
        db.commit()
        keeper_id, denied_id = linked.id, denied.id

    command.upgrade(config, "head")

    with Session(engine) as db:
        keeper, other = db.scalars(select(Request).order_by(Request.status != S.PENDING)).all()
        assert (keeper.id, other.id) == (keeper_id, denied_id)
        assert keeper.plex_rating_key == "key"
        assert keeper.created_at.year == 2025
        assert keeper.status == S.PENDING
        assert {
            (s.season_number, e.episode_number): (e.status, e.title)
            for s in keeper.seasons
            for e in s.episodes
        } == {
            (1, 1): (S.COMPLETED, "Pilot"),
            (1, 2): (S.COMPLETED, "Two"),
            (2, 1): (S.DOWNLOADING, "Return"),
        }
        assert {s.season_number: s.status for s in keeper.seasons} == {
            1: S.COMPLETED,
            2: S.DOWNLOADING,
        }
        [disposition] = db.scalars(select(ReleaseDisposition)).all()
        assert disposition.expires_at is None
        assert db.scalar(select(RequestOverseerrLink.request_id)) == keeper_id
        # Every table that points at a request now points at the keeper.
        for table in Base.metadata.sorted_tables:
            if "request_id" not in table.c:
                continue
            owners = set(db.scalars(select(table.c.request_id).distinct()))
            assert owners == {keeper_id}, table.name
        assert db.scalar(select(func.count()).select_from(StagedTorrent)) == 2
        assert db.scalar(select(func.count()).select_from(Episode)) == 3
    engine.dispose()

    with sqlite3.connect(path) as raw:
        insert = (
            "INSERT INTO requests (external_id, media_type, tmdb_id, title, status, retry_count, "
            "created_at, updated_at) VALUES (?, 'TV', 7, 'x', ?, 0, '2026-01-01', '2026-01-01')"
        )
        raw.execute(insert, ("denied-2", "DENIED"))
        with pytest.raises(sqlite3.IntegrityError):
            raw.execute(insert, ("active-2", "COMPLETED"))

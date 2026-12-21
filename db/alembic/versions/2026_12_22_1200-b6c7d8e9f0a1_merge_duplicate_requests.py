"""Merge duplicate requests and allow one active row per movie or show.

Older versions created several rows for the same media. This moves all child
rows to one keeper (the row with a Seerr link, else the newest) and adds a
partial unique index. DENIED rows are left alone. Downgrade drops the index
only; merged rows are not restored.

The status rules are copied from episode_derive.py on purpose, so later changes
to the application do not change this migration.

Revision ID: b6c7d8e9f0a1
Revises: a5b6c7d8e9f0
"""

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "b6c7d8e9f0a1"
down_revision: str | None = "a5b6c7d8e9f0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX_NAME = "uq_requests_active_media"
# Most advanced first. Enum columns store the upper case name.
STATUS_ORDER = (
    "COMPLETED",
    "DOWNLOADING",
    "STAGED",
    "SEARCHING",
    "PENDING",
    "UNRELEASED",
    "FAILED",
    "DENIED",
)
# Tables where request_id can move without a unique conflict.
PLAIN_CHILD_TABLES = (
    "staged_torrents",
    "activity_logs",
    "releases",
    "search_runs",
    "search_run_candidates",
    "stats_release_facts",
    "stats_rule_outcomes",
    "stats_timing_events",
    "download_health",
    "request_overseerr_links",
)


def _most_advanced(statuses: list[str]) -> str:
    return min(statuses, key=lambda s: STATUS_ORDER.index(s) if s in STATUS_ORDER else 99)


def _season_status(statuses: set[str]) -> str:
    for candidate in ("SEARCHING", "DOWNLOADING", "STAGED"):
        if candidate in statuses:
            return candidate
    if statuses == {"COMPLETED"}:
        return "COMPLETED"
    if "COMPLETED" in statuses:
        if statuses - {"COMPLETED", "FAILED", "DENIED", "UNRELEASED"}:
            return "PENDING"
        if "UNRELEASED" in statuses:
            return "UNRELEASED"
    for candidate in ("PENDING", "FAILED", "DENIED", "UNRELEASED"):
        if candidate in statuses:
            return candidate
    return "PENDING"


def _request_status(statuses: set[str]) -> str:
    for only in ("COMPLETED", "DOWNLOADING", "STAGED", "SEARCHING"):
        if statuses == {only}:
            return only
    if "PENDING" in statuses:
        return "PENDING"
    if "COMPLETED" in statuses:
        return "UNRELEASED" if statuses <= {"COMPLETED", "UNRELEASED"} else "PENDING"
    return _season_status(statuses)


def _rows(bind: sa.Connection, sql: str, **params: Any) -> list[dict[str, Any]]:
    statement = sa.text(sql)
    for name, value in params.items():
        if isinstance(value, list):
            statement = statement.bindparams(sa.bindparam(name, expanding=True))
    return [dict(row) for row in bind.execute(statement, params).mappings()]


def _run(bind: sa.Connection, sql: str, **params: Any) -> None:
    bind.execute(sa.text(sql), params)


def _duplicate_groups(bind: sa.Connection) -> list[list[dict[str, Any]]]:
    """Return each group of duplicate requests, keeper first."""
    rows = _rows(
        bind,
        """
        SELECT r.*,
               (r.overseerr_request_id IS NOT NULL OR EXISTS (
                   SELECT 1 FROM request_overseerr_links l WHERE l.request_id = r.id
               )) AS has_link
        FROM requests r
        WHERE r.status != 'DENIED' AND (r.media_type, r.tmdb_id) IN (
            SELECT media_type, tmdb_id FROM requests
            WHERE tmdb_id IS NOT NULL AND status != 'DENIED'
            GROUP BY media_type, tmdb_id HAVING COUNT(*) > 1
        )
        ORDER BY r.media_type, r.tmdb_id, has_link DESC, r.id DESC
        """,
    )
    groups: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault((row["media_type"], row["tmdb_id"]), []).append(row)
    return list(groups.values())


def _merge_seasons(bind: sa.Connection, keeper_id: int, member_ids: list[int]) -> list[str]:
    """Merge seasons and episodes onto the keeper. Return all episode statuses."""
    seasons = _rows(
        bind,
        "SELECT * FROM seasons WHERE request_id IN :ids ORDER BY season_number, id",
        ids=member_ids,
    )
    by_number: dict[int, list[dict[str, Any]]] = {}
    for season in seasons:
        by_number.setdefault(season["season_number"], []).append(season)

    all_statuses: list[str] = []
    for group in by_number.values():
        group.sort(key=lambda s: (s["request_id"] != keeper_id, s["id"]))
        keeper = group[0]
        episodes = _rows(
            bind,
            "SELECT * FROM episodes WHERE season_id IN :ids ORDER BY id",
            ids=[s["id"] for s in group],
        )
        by_episode: dict[int, list[dict[str, Any]]] = {}
        for episode in episodes:
            by_episode.setdefault(episode["episode_number"], []).append(episode)

        statuses: list[str] = []
        for copies in by_episode.values():
            copies.sort(key=lambda e: (e["season_id"] != keeper["id"], e["id"]))
            kept = copies[0]
            status = _most_advanced([e["status"] for e in copies])
            statuses.append(status)
            for extra in copies[1:]:
                _run(bind, "DELETE FROM episodes WHERE id = :id", id=extra["id"])
            _run(
                bind,
                "UPDATE episodes SET season_id = :season_id, status = :status, "
                "title = :title, air_date = :air_date WHERE id = :id",
                id=kept["id"],
                season_id=keeper["id"],
                status=status,
                title=next((e["title"] for e in copies if e["title"]), None),
                air_date=next((e["air_date"] for e in copies if e["air_date"]), None),
            )
        all_statuses.extend(statuses)

        for extra in group[1:]:
            _run(bind, "DELETE FROM seasons WHERE id = :id", id=extra["id"])
        _run(
            bind,
            "UPDATE seasons SET request_id = :request_id, status = :status, "
            "synced_at = :synced_at WHERE id = :id",
            id=keeper["id"],
            request_id=keeper_id,
            status=_season_status(set(statuses))
            if statuses
            else _most_advanced([s["status"] for s in group]),
            synced_at=max((s["synced_at"] for s in group if s["synced_at"]), default=None),
        )
    return all_statuses


def _merge_dispositions(bind: sa.Connection, keeper_id: int, member_ids: list[int]) -> None:
    """Keep the strongest decision per release identity, then move it."""
    rows = _rows(
        bind,
        "SELECT * FROM release_dispositions WHERE request_id IN :ids",
        ids=member_ids,
    )
    # A permanent rejection wins, then the latest expiry, then the newest row.
    rows.sort(
        key=lambda d: (d["expires_at"] is None, d["expires_at"] or "", d["id"]),
        reverse=True,
    )
    seen: set[tuple[str, str]] = set()
    for row in rows:
        identity = (row["release_key"], row["target_scope"])
        if identity in seen:
            _run(bind, "DELETE FROM release_dispositions WHERE id = :id", id=row["id"])
        seen.add(identity)
    for row_id in member_ids:
        _run(
            bind,
            "UPDATE release_dispositions SET request_id = :keeper WHERE request_id = :id",
            keeper=keeper_id,
            id=row_id,
        )


def _merge_request_row(
    bind: sa.Connection, group: list[dict[str, Any]], episode_statuses: list[str]
) -> None:
    keeper = group[0]

    def first(column: str) -> Any:
        return next((r[column] for r in group if r[column] not in (None, "")), None)

    status = (
        _request_status(set(episode_statuses))
        if keeper["media_type"] == "TV" and episode_statuses
        else _most_advanced([r["status"] for r in group])
    )
    next_retry_at = keeper["next_retry_at"]
    if next_retry_at is None and status == "PENDING":
        next_retry_at = min((r["next_retry_at"] for r in group if r["next_retry_at"]), default=None)
    _run(
        bind,
        "UPDATE requests SET status = :status, next_retry_at = :next_retry_at, "
        "created_at = :created_at, last_plex_check_at = :last_plex_check_at, "
        "overseerr_request_id = :overseerr_request_id, plex_rating_key = :plex_rating_key, "
        "tvdb_id = :tvdb_id, title = :title, year = :year, "
        "requester_username = :requester_username, requester_email = :requester_email "
        "WHERE id = :id",
        id=keeper["id"],
        status=status,
        next_retry_at=next_retry_at,
        created_at=min((r["created_at"] for r in group if r["created_at"]), default=None),
        last_plex_check_at=max(
            (r["last_plex_check_at"] for r in group if r["last_plex_check_at"]), default=None
        ),
        overseerr_request_id=first("overseerr_request_id"),
        plex_rating_key=first("plex_rating_key"),
        tvdb_id=first("tvdb_id"),
        title=first("title") or "",
        year=first("year"),
        requester_username=first("requester_username"),
        requester_email=first("requester_email"),
    )


def _merge_duplicates(bind: sa.Connection) -> None:
    groups = _duplicate_groups(bind)
    if not groups:
        return

    _run(
        bind,
        "CREATE TEMP TABLE request_merge (loser_id INTEGER PRIMARY KEY, keeper_id INTEGER)",
    )
    for group in groups:
        keeper_id = group[0]["id"]
        member_ids = [r["id"] for r in group]
        for loser in group[1:]:
            _run(
                bind,
                "INSERT INTO request_merge VALUES (:loser, :keeper)",
                loser=loser["id"],
                keeper=keeper_id,
            )
            # Keep a Seerr ID that only the merged row's column holds.
            if loser["overseerr_request_id"] is not None:
                _run(
                    bind,
                    "INSERT OR IGNORE INTO request_overseerr_links "
                    "(request_id, overseerr_request_id, created_at) "
                    "VALUES (:keeper, :seerr, CURRENT_TIMESTAMP)",
                    keeper=keeper_id,
                    seerr=loser["overseerr_request_id"],
                )
        episode_statuses = _merge_seasons(bind, keeper_id, member_ids)
        _merge_dispositions(bind, keeper_id, member_ids)
        _merge_request_row(bind, group, episode_statuses)

    # One set-based statement per table: activity_logs can hold millions of rows.
    for table in PLAIN_CHILD_TABLES:
        _run(
            bind,
            f"UPDATE {table} SET request_id = "
            f"(SELECT keeper_id FROM request_merge WHERE loser_id = {table}.request_id) "
            "WHERE request_id IN (SELECT loser_id FROM request_merge)",
        )
    _run(bind, "DELETE FROM requests WHERE id IN (SELECT loser_id FROM request_merge)")
    _run(bind, "DROP TABLE request_merge")


def upgrade() -> None:
    bind = op.get_bind()
    _merge_duplicates(bind)
    # A fresh database already has the index from the model metadata.
    op.create_index(
        INDEX_NAME,
        "requests",
        ["media_type", "tmdb_id"],
        unique=True,
        sqlite_where=sa.text("tmdb_id IS NOT NULL AND status != 'DENIED'"),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="requests", if_exists=True)

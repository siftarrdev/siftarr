"""Merge duplicate requests and allow one request per movie or show.

An old Seerr sync denied requests that were missing from the fetched list, cleared
their Seerr ID, and imported them again as new rows. This merges each set of rows
for the same media into one, then adds a unique index.

Revision ID: b6c7d8e9f0a1
Revises: a5b6c7d8e9f0
"""

import logging
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b6c7d8e9f0a1"
down_revision: str | None = "a5b6c7d8e9f0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

# A row that is not denied wins, then a row with a Seerr link, then the newest row.
_DUPLICATES = """
    SELECT r.id, r.media_type, r.tmdb_id FROM requests r
    WHERE r.tmdb_id IS NOT NULL AND EXISTS (
        SELECT 1 FROM requests o
        WHERE o.media_type = r.media_type AND o.tmdb_id = r.tmdb_id AND o.id != r.id
    )
    ORDER BY r.media_type, r.tmdb_id,
        r.status = 'DENIED',
        r.id NOT IN (SELECT request_id FROM request_overseerr_links),
        r.id DESC
"""

# Tables whose rows move to the kept request unchanged.
_HISTORY_TABLES = (
    "request_overseerr_links",
    "releases",
    "staged_torrents",
    "download_health",
    "search_runs",
    "search_run_candidates",
    "activity_logs",
    "stats_release_facts",
    "stats_rule_outcomes",
    "stats_timing_events",
)

_MERGE_STEPS = (
    *(
        f"UPDATE {table} SET request_id = :keep WHERE request_id = :drop"
        for table in _HISTORY_TABLES
    ),
    # Both rows can reject the same release. A rejection that never expires wins.
    """
    DELETE FROM release_dispositions AS kept
    WHERE request_id = :keep AND expires_at IS NOT NULL AND EXISTS (
        SELECT 1 FROM release_dispositions d
        WHERE d.request_id = :drop AND d.expires_at IS NULL
          AND d.release_key = kept.release_key AND d.target_scope = kept.target_scope
    )
    """,
    "UPDATE OR IGNORE release_dispositions SET request_id = :keep WHERE request_id = :drop",
    "DELETE FROM release_dispositions WHERE request_id = :drop",
    # The staged and active torrents moved above, so their state moves too.
    """
    UPDATE episodes SET status = dropped.status
    FROM seasons ks, seasons ds, episodes dropped
    WHERE ks.id = episodes.season_id AND ks.request_id = :keep
      AND ds.request_id = :drop AND ds.season_number = ks.season_number
      AND dropped.season_id = ds.id AND dropped.episode_number = episodes.episode_number
      AND episodes.status = 'PENDING' AND dropped.status IN ('STAGED', 'DOWNLOADING')
    """,
    """
    UPDATE requests SET status = (SELECT status FROM requests WHERE id = :drop)
    WHERE id = :keep AND media_type = 'MOVIE' AND status = 'PENDING'
      AND (SELECT status FROM requests WHERE id = :drop) IN ('STAGED', 'DOWNLOADING')
    """,
    # Keep episodes that only the other row has. The next episode sync adds the
    # denied ones again with the correct status.
    """
    UPDATE episodes SET season_id = ks.id
    FROM seasons ks, seasons ds
    WHERE ds.id = episodes.season_id AND ds.request_id = :drop
      AND ks.request_id = :keep AND ks.season_number = ds.season_number
      AND episodes.status != 'DENIED'
      AND NOT EXISTS (
          SELECT 1 FROM episodes e
          WHERE e.season_id = ks.id AND e.episode_number = episodes.episode_number
      )
    """,
    """
    UPDATE seasons SET request_id = :keep
    WHERE request_id = :drop AND status != 'DENIED' AND season_number NOT IN (
        SELECT season_number FROM seasons WHERE request_id = :keep
    )
    """,
    """
    UPDATE seasons SET status = CASE
        WHEN id IN (SELECT season_id FROM episodes WHERE status = 'DOWNLOADING')
        THEN 'DOWNLOADING' ELSE 'STAGED' END
    WHERE request_id = :keep AND status NOT IN ('SEARCHING', 'DOWNLOADING')
      AND id IN (SELECT season_id FROM episodes WHERE status IN ('STAGED', 'DOWNLOADING'))
    """,
    "DELETE FROM episodes WHERE season_id IN (SELECT id FROM seasons WHERE request_id = :drop)",
    "DELETE FROM seasons WHERE request_id = :drop",
    """
    UPDATE requests SET
        overseerr_request_id = COALESCE(
            overseerr_request_id, (SELECT overseerr_request_id FROM requests WHERE id = :drop)
        ),
        plex_rating_key = COALESCE(
            plex_rating_key, (SELECT plex_rating_key FROM requests WHERE id = :drop)
        )
    WHERE id = :keep
    """,
    "DELETE FROM requests WHERE id = :drop",
)


def upgrade() -> None:
    connection = op.get_bind()
    kept: dict[tuple[str, int], int] = {}
    for request_id, media_type, tmdb_id in connection.execute(sa.text(_DUPLICATES)).all():
        keep = kept.setdefault((media_type, tmdb_id), request_id)
        if keep == request_id:
            continue
        for step in _MERGE_STEPS:
            connection.execute(sa.text(step), {"keep": keep, "drop": request_id})
        logger.info("Merged duplicate request %s into %s", request_id, keep)

    # A fresh database already has the index: the first migration uses the models.
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_requests_media ON requests (media_type, tmdb_id)"
    )


def downgrade() -> None:
    """Drop the index. Merged rows are not split again."""
    op.drop_index("uq_requests_media", table_name="requests")

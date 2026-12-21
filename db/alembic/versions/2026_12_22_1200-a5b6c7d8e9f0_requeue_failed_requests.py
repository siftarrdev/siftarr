"""Return requests that ran out of retries to the pending queue.

Revision ID: a5b6c7d8e9f0
Revises: f4a5b6c7d8e9
"""

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision: str = "a5b6c7d8e9f0"
down_revision: str | None = "f4a5b6c7d8e9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

requests = sa.table(
    "requests",
    sa.column("id", sa.Integer),
    sa.column("media_type", sa.String),
    sa.column("status", sa.String),
    sa.column("tmdb_id", sa.Integer),
    sa.column("next_retry_at", sa.DateTime),
    sa.column("retry_count", sa.Integer),
)
seasons = sa.table(
    "seasons",
    sa.column("id", sa.Integer),
    sa.column("request_id", sa.Integer),
    sa.column("status", sa.String),
)
episodes = sa.table("episodes", sa.column("season_id", sa.Integer), sa.column("status", sa.String))

# Enum columns store the member name.
OPEN_TV_STATUSES = ("SEARCHING", "PENDING", "UNRELEASED", "STAGED", "DOWNLOADING", "FAILED")


def upgrade() -> None:
    bind = op.get_bind()
    queued = {
        "status": "PENDING",
        "next_retry_at": datetime.now(UTC).replace(tzinfo=None),
        "retry_count": 0,
    }
    # A movie without a TMDB ID failed because it cannot be searched. Leave it.
    bind.execute(
        requests.update()
        .where(
            requests.c.media_type == "MOVIE",
            requests.c.status == "FAILED",
            requests.c.tmdb_id.is_not(None),
        )
        .values(queued)
    )

    rows = bind.execute(
        sa.select(seasons.c.id, seasons.c.request_id)
        .distinct()
        .join_from(seasons, episodes, episodes.c.season_id == seasons.c.id)
        .join(requests, requests.c.id == seasons.c.request_id)
        .where(
            episodes.c.status == "FAILED",
            requests.c.media_type == "TV",
            requests.c.status.in_(OPEN_TV_STATUSES),
        )
    ).all()
    if not rows:
        return
    season_ids = [row[0] for row in rows]
    bind.execute(
        episodes.update()
        .where(episodes.c.season_id.in_(season_ids), episodes.c.status == "FAILED")
        .values(status="PENDING")
    )
    # Active work outranks a pending episode in the cached season status.
    bind.execute(
        seasons.update()
        .where(
            seasons.c.id.in_(season_ids),
            seasons.c.status.not_in(("SEARCHING", "STAGED", "DOWNLOADING")),
        )
        .values(status="PENDING")
    )
    # A request with a pending episode is pending.
    bind.execute(
        requests.update().where(requests.c.id.in_([row[1] for row in rows])).values(queued)
    )


def downgrade() -> None:
    """Data repair only; there is nothing to restore."""

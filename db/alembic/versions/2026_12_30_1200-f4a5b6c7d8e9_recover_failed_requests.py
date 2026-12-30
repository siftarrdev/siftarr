"""Put FAILED requests and episodes back in the pending retry queue.

Retries used to give up and set FAILED, which no dashboard tab lists. The first
retry is one day away so that a Plex check can complete available items first.
Denied requests are left alone.

Revision ID: f4a5b6c7d8e9
Revises: e3f4a5b6c7d8
"""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from alembic import op

revision: str = "f4a5b6c7d8e9"
down_revision: str | None = "e3f4a5b6c7d8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Requests that are FAILED themselves or own a FAILED episode.
_RECOVERED_REQUEST_IDS = """
    SELECT id FROM requests WHERE status = 'FAILED'
    UNION
    SELECT seasons.request_id FROM seasons
    JOIN episodes ON episodes.season_id = seasons.id
    WHERE episodes.status = 'FAILED'
"""


def upgrade() -> None:
    next_retry_at = datetime.now(UTC) + timedelta(days=1)

    # A show with UNRELEASED or COMPLETED status can still hold FAILED episodes.
    # It has pending work again once they are recovered.
    op.get_bind().execute(
        sa.text(
            f"""
            UPDATE requests
            SET status = CASE
                    WHEN status IN ('FAILED', 'UNRELEASED', 'COMPLETED') THEN 'PENDING'
                    ELSE status
                END,
                retry_count = 0,
                next_retry_at = :next_retry_at
            WHERE status != 'DENIED' AND id IN ({_RECOVERED_REQUEST_IDS})
            """
        ).bindparams(sa.bindparam("next_retry_at", next_retry_at, type_=sa.DateTime()))
    )
    # Seasons first: the season filter needs the episodes to still be FAILED.
    op.execute(
        """
        UPDATE seasons SET status = 'PENDING'
        WHERE request_id IN (SELECT id FROM requests WHERE status != 'DENIED')
          AND (
              status = 'FAILED'
              OR (
                  status IN ('UNRELEASED', 'COMPLETED')
                  AND id IN (SELECT season_id FROM episodes WHERE status = 'FAILED')
              )
          )
        """
    )
    op.execute(
        """
        UPDATE episodes SET status = 'PENDING'
        WHERE status = 'FAILED'
          AND season_id IN (
              SELECT seasons.id FROM seasons
              JOIN requests ON requests.id = seasons.request_id
              WHERE requests.status != 'DENIED'
          )
        """
    )


def downgrade() -> None:
    """The previous FAILED state is not restored."""

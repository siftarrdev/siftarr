"""dedupe overseerr_approve activity rows

Revision ID: f4a5b6c7d8e9
Revises: e3f4a5b6c7d8
Create Date: 2026-12-22 12:00:00

The download poll wrote one row per approval attempt, millions in total. Keep
the earliest row for each (request_id, event_type, details) group.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f4a5b6c7d8e9"
down_revision: str | Sequence[str] | None = "e3f4a5b6c7d8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_INDEX = "ix_activity_logs_request_id"
_NEW_INDEX = "ix_activity_logs_request_id_created_at"
_OTHER_INDEXES = {
    "ix_activity_logs_created_at": ["created_at"],
    "ix_activity_logs_event_type": ["event_type"],
}

# CASE keeps json_extract away from rows that are not valid JSON.
_IS_APPROVAL = """
    CASE WHEN json_valid(details)
         THEN json_extract(details, '$.action') = 'overseerr_approve'
    END
"""


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("activity_logs"):
        return

    # Delete without indexes, then build them once over the rows that remain.
    existing = {index["name"] for index in inspector.get_indexes("activity_logs")}
    for name in {_OLD_INDEX, _NEW_INDEX, *_OTHER_INDEXES} & existing:
        op.drop_index(name, table_name="activity_logs")

    # Both subqueries are uncorrelated, so SQLite runs each one once. Rows that
    # stats_timing_events references stay. Approval rows never are today.
    referenced = ""
    if inspector.has_table("stats_timing_events"):
        referenced = """
            AND id NOT IN (
                SELECT activity_log_id FROM stats_timing_events
                WHERE activity_log_id IS NOT NULL
            )
        """
    op.execute(
        f"""
        DELETE FROM activity_logs
        WHERE {_IS_APPROVAL}
          AND id NOT IN (
              SELECT min(id) FROM activity_logs
              WHERE {_IS_APPROVAL}
              GROUP BY request_id, event_type, details
          )
          {referenced}
        """
    )

    op.create_index(_NEW_INDEX, "activity_logs", ["request_id", "created_at"])
    for name, columns in _OTHER_INDEXES.items():
        op.create_index(name, "activity_logs", columns)


def downgrade() -> None:
    """No-op: deleted duplicate rows cannot be restored, and the new index is harmless."""

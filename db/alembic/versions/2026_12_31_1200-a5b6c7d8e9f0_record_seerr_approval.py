"""Record Seerr approval per link and remove repeated approval log rows.

Siftarr approved every linked Seerr request on each download check, which wrote
millions of identical rows. This keeps the first row for each request, event
type, reason and status. The table is rebuilt because copying the few kept rows
is much faster than deleting the rest.

Revision ID: a5b6c7d8e9f0
Revises: f4a5b6c7d8e9
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a5b6c7d8e9f0"
down_revision: str | None = "f4a5b6c7d8e9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _detail(key: str) -> str:
    """SQL for one key of ``details``, NULL when the column is not valid JSON."""
    return f"CASE WHEN json_valid(details) THEN json_extract(details, '$.{key}') END"


def upgrade() -> None:
    columns = sa.inspect(op.get_bind()).get_columns("request_overseerr_links")
    # A fresh database already has the column: the first migration uses the models.
    if "approved_at" not in {column["name"] for column in columns}:
        op.add_column(
            "request_overseerr_links", sa.Column("approved_at", sa.DateTime(), nullable=True)
        )

    # Do not zero the freed pages, which would copy the whole old table to the WAL.
    op.execute("PRAGMA secure_delete = OFF")
    # Left behind only if an earlier run stopped before the swap.
    op.execute("DROP TABLE IF EXISTS activity_logs_new")
    op.create_table(
        "activity_logs_new",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("request_id", sa.Integer(), sa.ForeignKey("requests.id"), nullable=True),
        sa.Column("event_type", sa.String(50), nullable=False),
        sa.Column("details", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    # The copy runs in id order, so this index lets only the first approval row of
    # each group in. A NULL request_id never conflicts, so those rows all stay.
    op.execute(
        f"""
        CREATE UNIQUE INDEX tmp_first_approval ON activity_logs_new
        (request_id, event_type, quote({_detail("reason")}), quote({_detail("status")}))
        WHERE {_detail("action")} = 'overseerr_approve'
        """
    )
    # This INSERT opens the transaction that makes the swap below atomic.
    op.execute(
        """
        INSERT INTO activity_logs_new (id, request_id, event_type, details, created_at)
        SELECT id, request_id, event_type, details, created_at FROM activity_logs
        WHERE true ORDER BY id
        ON CONFLICT DO NOTHING
        """
    )
    op.execute(
        """
        UPDATE stats_timing_events SET activity_log_id = NULL
        WHERE activity_log_id NOT IN (SELECT id FROM activity_logs_new)
        """
    )
    op.execute("DROP INDEX tmp_first_approval")
    op.drop_table("activity_logs")
    op.rename_table("activity_logs_new", "activity_logs")
    for column in ("request_id", "created_at", "event_type"):
        op.create_index(f"ix_activity_logs_{column}", "activity_logs", [column])

    # VACUUM cannot run in a transaction. The checkpoint shrinks the files on disk.
    with op.get_context().autocommit_block():
        op.execute("VACUUM")
        op.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def downgrade() -> None:
    """Drop the column. The removed activity_logs rows cannot be restored."""
    op.drop_column("request_overseerr_links", "approved_at")

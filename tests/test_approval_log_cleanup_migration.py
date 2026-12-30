"""The migration that removes repeated Seerr approval rows from activity_logs."""

import json

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text

from app.siftarr.models import Base

ERROR, CHANGED = "error", "request_status_changed"


def _approval(reason="qbit_present_evidence", status="failed"):
    return json.dumps({"action": "overseerr_approve", "reason": reason, "status": status})


def test_keeps_first_approval_rows_and_every_other_row(tmp_path):
    url = f"sqlite:///{tmp_path / 'cleanup.db'}"
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "head")
    command.downgrade(config, "f4a5b6c7d8e9")

    other = json.dumps({"action": "other"})
    # (id, request_id, event_type, details, kept)
    rows = [
        (1, 1, ERROR, _approval(), True),
        (2, 1, ERROR, _approval(), False),
        (3, 1, ERROR, _approval("qbit_completion_evidence"), True),
        (4, 1, CHANGED, _approval(status="ok"), True),
        (5, 1, CHANGED, _approval(status="ok"), False),
        (6, 1, ERROR, _approval(status="exception"), True),
        (7, 2, ERROR, _approval(), True),
        (8, 1, ERROR, other, True),
        (9, 1, ERROR, other, True),
        (10, 1, ERROR, "not json {", True),
        (11, 1, ERROR, "not json {", True),
        (12, 1, ERROR, None, True),
        (13, None, ERROR, _approval(), True),
        (14, None, ERROR, _approval(), True),
        (15, 1, ERROR, _approval(), False),
    ]
    engine = create_engine(url)
    with engine.begin() as db:
        for row_id, request_id, event_type, details, _kept in rows:
            db.execute(
                text(
                    "INSERT INTO activity_logs VALUES (:id, :request_id, :event_type,"
                    " :details, '2026-01-01 00:00:00')"
                ),
                {
                    "id": row_id,
                    "request_id": request_id,
                    "event_type": event_type,
                    "details": details,
                },
            )
        db.execute(
            text(
                "INSERT INTO stats_timing_events (id, activity_log_id, event_name, created_at)"
                " VALUES (1, 2, 'x', '2026-01-01'), (2, 8, 'x', '2026-01-01')"
            )
        )

    command.upgrade(config, "head")

    with engine.connect() as db:
        kept = db.execute(
            text("SELECT id, request_id, event_type, details FROM activity_logs ORDER BY id")
        ).all()
        assert [tuple(row) for row in kept] == [row[:4] for row in rows if row[4]]
        links = db.execute(text("SELECT activity_log_id FROM stats_timing_events ORDER BY id"))
        assert links.scalars().all() == [None, 8]
        assert db.execute(text("PRAGMA foreign_key_check(stats_timing_events)")).all() == []
        # The rebuilt table and its indexes match the models.
        differences = compare_metadata(MigrationContext.configure(db), Base.metadata)
        assert "activity_logs" not in repr(differences)
        assert "request_overseerr_links" not in repr(differences)
        referred = {
            fk["referred_table"] for fk in inspect(db).get_foreign_keys("stats_timing_events")
        }
        assert referred == {"activity_logs", "requests"}
        version = db.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        assert version != "f4a5b6c7d8e9"
    engine.dispose()

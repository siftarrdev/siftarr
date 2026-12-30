"""The in-process startup migration must not break application logging.

Each case runs in a subprocess so it starts from real process logging state and
cannot leak configuration into other tests.
"""

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run(script: str, tmp_path: Path) -> str:
    env = {
        **os.environ,
        "PYTHONPATH": str(REPO_ROOT),
        "SIFTARR_DB_PATH": str(tmp_path / "startup.db"),
        "DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'startup.db'}",
        "SECRET_KEY": "test-secret",
    }
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,  # alembic.ini has a relative script_location
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout + result.stderr


def test_app_and_uvicorn_still_log_at_info_after_startup_migration(tmp_path):
    output = _run(
        """
import asyncio, logging, logging.config
from uvicorn.config import LOGGING_CONFIG

logging.config.dictConfig(LOGGING_CONFIG)  # uvicorn does this before importing the app
import app.siftarr.main
from app.siftarr.database import init_db

app_logger = logging.getLogger("app.siftarr.services.admin.scheduler_service")
asyncio.run(init_db())
app_logger.info("app-after-migration")
logging.getLogger("uvicorn.error").info("uvicorn-error-after-migration")
logging.getLogger("uvicorn.access").info(
    '%s - "%s %s HTTP/%s" %d', "client", "GET", "/access-after-migration", "1.1", 200
)
""",
        tmp_path,
    )

    assert "INFO [app.siftarr.services.admin.scheduler_service] app-after-migration" in output
    assert "uvicorn-error-after-migration" in output
    assert "/access-after-migration" in output
    assert "Running upgrade" in output


def test_entrypoint_migration_still_prints_alembic_output(tmp_path):
    """docker/entrypoint.sh calls init_db() in a process with no logging set up."""
    output = _run(
        "import asyncio\nfrom app.siftarr.database import init_db\nasyncio.run(init_db())\n",
        tmp_path,
    )

    assert "INFO  [alembic.runtime.migration] Running upgrade" in output

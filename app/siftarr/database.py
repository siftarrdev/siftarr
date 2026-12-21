"""Database configuration and session management."""

import logging
import os
import shutil
import sqlite3
import time
from collections.abc import AsyncGenerator
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import event
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.siftarr.config import get_settings

ALEMBIC_INI_PATH = Path(__file__).resolve().parents[2] / "alembic.ini"

# VACUUM only when free pages exceed both limits.
VACUUM_MIN_FREE_BYTES = 100 * 1024 * 1024
VACUUM_MIN_FREE_RATIO = 0.25

logger = logging.getLogger(__name__)


def _get_sync_sqlite_url(database_url: str) -> str:
    """Convert an async SQLite URL into the sync URL Alembic expects."""

    return database_url.replace("+aiosqlite", "")


# Module-level sentinels — initialized lazily by init_engine().
engine: AsyncEngine | None = None
_IS_SQLITE: bool = False
async_session_maker: async_sessionmaker[AsyncSession] | None = None
_engine_initialized: bool = False


def init_engine() -> None:
    """Create the async engine, configure SQLite pragmas, and build the session factory.

    Safe to call multiple times — subsequent calls are no-ops.
    """
    global engine, _IS_SQLITE, async_session_maker, _engine_initialized

    if _engine_initialized:
        return

    settings = get_settings()

    engine = create_async_engine(
        settings.database_url,
        echo=False,
    )

    # Enable SQLite WAL mode and busy timeout for better concurrency.
    # WAL allows concurrent reads during writes; busy_timeout makes writers
    # wait for locks instead of immediately raising "database is locked".
    _IS_SQLITE = settings.database_url.startswith("sqlite")

    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record):
        """Set SQLite pragmas on every new connection."""
        if not _IS_SQLITE:
            return
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()

    async_session_maker = async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    _engine_initialized = True


async def get_db() -> AsyncGenerator[AsyncSession]:
    """Dependency that provides a database session."""
    if async_session_maker is None:
        init_engine()
    assert async_session_maker is not None  # Help type checker narrow after lazy init
    async with async_session_maker() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


def get_alembic_head_revision() -> str:
    """Return the repository's current Alembic head revision."""

    config = Config(str(ALEMBIC_INI_PATH))
    head = ScriptDirectory.from_config(config).get_current_head()
    if head is None:
        raise RuntimeError("Alembic head revision is not defined")
    return head


def _run_alembic_upgrade_head(sync_url: str) -> None:
    """Apply all pending Alembic migrations to the configured database."""

    config = Config(str(ALEMBIC_INI_PATH))
    config.set_main_option("sqlalchemy.url", sync_url)
    config.attributes["configure_logger"] = False
    command.upgrade(config, "head")


def _sqlite_temp_dir() -> str:
    """Return the directory SQLite uses for the temporary copy made by VACUUM."""
    candidates = (os.getenv("SQLITE_TMPDIR"), os.getenv("TMPDIR"), "/var/tmp", "/usr/tmp", "/tmp")
    return next((path for path in candidates if path and os.path.isdir(path)), ".")


def _vacuum_if_bloated(sync_url: str) -> None:
    """Shrink the SQLite file when much of it is free pages. Never raises."""
    path = make_url(sync_url).database
    if not path or path == ":memory:":
        return
    try:
        # Autocommit: VACUUM cannot run inside a transaction.
        connection = sqlite3.connect(path, isolation_level=None)
        try:
            page_size = connection.execute("PRAGMA page_size").fetchone()[0]
            pages = connection.execute("PRAGMA page_count").fetchone()[0]
            free_pages = connection.execute("PRAGMA freelist_count").fetchone()[0]
            free_bytes = free_pages * page_size
            if free_bytes <= VACUUM_MIN_FREE_BYTES or free_pages <= pages * VACUUM_MIN_FREE_RATIO:
                return

            # VACUUM writes a temporary copy, then the same data to the journal or WAL.
            live_bytes = (pages - free_pages) * page_size
            db_dir = os.path.dirname(os.path.abspath(path))
            temp_dir = _sqlite_temp_dir()
            if (
                shutil.disk_usage(db_dir).free < 2 * live_bytes
                or shutil.disk_usage(temp_dir).free < live_bytes
            ):
                logger.warning(
                    "Skipping SQLite VACUUM: need %d bytes free in %s and %d in %s",
                    2 * live_bytes,
                    db_dir,
                    live_bytes,
                    temp_dir,
                )
                return

            size_before = os.path.getsize(path)
            logger.info(
                "SQLite VACUUM started: size=%d bytes, free=%d bytes", size_before, free_bytes
            )
            started = time.monotonic()
            connection.execute("VACUUM")
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            logger.info(
                "SQLite VACUUM finished in %.1fs: size %d -> %d bytes",
                time.monotonic() - started,
                size_before,
                os.path.getsize(path),
            )
        finally:
            connection.close()
    except Exception:
        logger.warning("SQLite VACUUM failed; continuing startup", exc_info=True)


async def init_db() -> None:
    """Ensure database schema is current at startup.

    SQLite deployments use Alembic migrations so production databases are
    upgraded incrementally instead of being stamped over old schemas.
    """
    init_engine()

    database_url = get_settings().database_url
    if not database_url.startswith("sqlite"):
        return

    sync_url = _get_sync_sqlite_url(database_url)
    _run_alembic_upgrade_head(sync_url)
    _vacuum_if_bloated(sync_url)

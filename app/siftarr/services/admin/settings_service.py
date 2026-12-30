"""Consolidated settings service helpers."""

import asyncio
import contextlib
import json
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.siftarr import database as db_mod
from app.siftarr.config import (
    PLACEHOLDER_API_KEY,
    generate_api_key,
    get_settings,
    reload_settings,
)
from app.siftarr.models.app_setting import AppSetting
from app.siftarr.models.request import MediaType, RequestStatus
from app.siftarr.models.request import Request as RequestModel
from app.siftarr.models.request_overseerr_link import RequestOverseerrLink
from app.siftarr.services.admin.plex_polling_service import PlexPollingService
from app.siftarr.services.integrations.overseerr_service import OverseerrService
from app.siftarr.services.integrations.plex_service import PlexService
from app.siftarr.services.lifecycle.lifecycle_service import LifecycleService
from app.siftarr.services.lifecycle.pending_queue_service import PendingQueueService
from app.siftarr.services.lifecycle.request_link_service import (
    add_overseerr_link,
    apply_latest_request_info,
    attach_overseerr_request,
    find_request_for_media,
    get_linked_overseerr_request_ids,
    linked_overseerr_request_ids,
)
from app.siftarr.services.lifecycle.unreleased_service import evaluate_imported_request
from app.siftarr.services.utils.async_utils import maybe_await
from app.siftarr.version import __version__

logger = logging.getLogger(__name__)

OVERSEERR_LAST_SYNC_SUCCESS_KEY = "overseerr_last_sync_success_at"
PLEX_LAST_SYNC_SUCCESS_KEY = "plex_last_sync_success_at"
SYNC_STALE_AFTER = 24 * 60 * 60
STALE_OVERSEERR_CLEANUP_STATUSES: tuple[RequestStatus, ...] = (
    RequestStatus.PENDING,
    RequestStatus.SEARCHING,
    RequestStatus.FAILED,
)

_FULL_PLEX_SYNC_LOCK = asyncio.Lock()
_INITIAL_PLEX_SYNC_COMPLETIONS: set[tuple[str, str]] = set()


def record_initial_plex_sync_completion(gate_id: str | None, user_id: str | None) -> None:
    """Record server-side proof that a gated initial full sync completed."""
    if gate_id and user_id:
        _INITIAL_PLEX_SYNC_COMPLETIONS.add((gate_id, user_id))


def pop_initial_plex_sync_completion(gate_id: str | None, user_id: str | None) -> bool:
    """Consume server-side proof for a gated initial full sync completion."""
    if not gate_id or not user_id:
        return False
    key = (gate_id, user_id)
    if key not in _INITIAL_PLEX_SYNC_COMPLETIONS:
        return False
    _INITIAL_PLEX_SYNC_COMPLETIONS.discard(key)
    return True


# ── Runtime-to-environment key mapping ────────────────────────────────────

ENV_KEY_MAP: dict[str, str] = {
    "overseerr_url": "OVERSEERR_URL",
    "overseerr_api_key": "OVERSEERR_API_KEY",
    "prowlarr_url": "PROWLARR_URL",
    "prowlarr_api_key": "PROWLARR_API_KEY",
    "qbittorrent_url": "QBITTORRENT_URL",
    "qbittorrent_api_key": "QBITTORRENT_API_KEY",
    "qbittorrent_move_enabled": "QBITTORRENT_MOVE_ENABLED",
    "qbittorrent_move_completed_dir": "QBITTORRENT_MOVE_COMPLETED_DIR",
    "qbittorrent_move_movie_root": "QBITTORRENT_MOVE_MOVIE_ROOT",
    "qbittorrent_move_tv_root": "QBITTORRENT_MOVE_TV_ROOT",
    "qbittorrent_move_unmanaged_fallback_enabled": "QBITTORRENT_MOVE_UNMANAGED_FALLBACK_ENABLED",
    "qbittorrent_move_retention_weeks": "QBITTORRENT_MOVE_RETENTION_WEEKS",
    "plex_url": "PLEX_URL",
    "plex_token": "PLEX_TOKEN",
    "api_key": "SIFTARR_API_KEY",
    "tz": "TZ",
    "staging_mode_enabled": "STAGING_MODE_ENABLED",
    "overseerr_poll_interval_minutes": "OVERSEERR_POLL_INTERVAL_MINUTES",
    "qbittorrent_completion_poll_interval_seconds": "QBITTORRENT_COMPLETION_POLL_INTERVAL_SECONDS",
    "plex_fast_sync_interval_minutes": "PLEX_FAST_SYNC_INTERVAL_MINUTES",
    "plex_full_sync_frequency": "PLEX_FULL_SYNC_FREQUENCY",
    "plex_full_sync_time": "PLEX_FULL_SYNC_TIME",
}

# Keys that are persisted and used as runtime connection/scheduling settings.
SETTINGS_KEYS = frozenset(ENV_KEY_MAP)
SECRET_SETTING_KEYS = frozenset(
    {
        "overseerr_api_key",
        "prowlarr_api_key",
        "qbittorrent_api_key",
        "plex_token",
        "api_key",
        "plex_claimed_id",
        "plex_username",
        "plex_thumb",
        OVERSEERR_LAST_SYNC_SUCCESS_KEY,
        PLEX_LAST_SYNC_SUCCESS_KEY,
    }
)
RESTORABLE_SETTING_KEYS = SETTINGS_KEYS - SECRET_SETTING_KEYS
SETTINGS_BACKUP_VERSION = 1


class SettingsBackupError(ValueError):
    """Raised when a settings backup cannot be parsed or restored."""


class SettingsStore:
    """Key-value settings persistence backed by the ``app_settings`` table.

    Writes go to the database so they survive restarts.  Reads merge
    DB-stored values on top of environment-variable defaults, with env
    vars taking precedence for any key not present in the DB.

    Usage (inside an async request handler)::

        store = SettingsStore(db)
        await store.set("overseerr_url", "http://…")
        value = await store.get("overseerr_url")
        all_settings = await store.get_effective_dict()
    """

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def get(self, key: str) -> str | None:
        """Return the DB-stored value for *key*, or ``None``."""
        result = await self.db.execute(select(AppSetting).where(AppSetting.key == key))
        setting = result.scalar_one_or_none()
        if setting is not None:
            return str(setting.value)
        return None

    async def set(self, key: str, value: str) -> None:
        """Upsert a single setting.

        If *value* is empty the row is **not** deleted — callers that wish
        to clear a setting should invoke :meth:`delete` explicitly.
        """
        result = await self.db.execute(select(AppSetting).where(AppSetting.key == key))
        setting = result.scalar_one_or_none()
        if setting is not None:
            setting.value = value
            setting.updated_at = datetime.now(UTC)
        else:
            self.db.add(AppSetting(key=key, value=value, updated_at=datetime.now(UTC)))

    async def delete(self, *keys: str) -> None:
        """Remove one or more settings from the database."""
        if not keys:
            return
        await self.db.execute(sa_delete(AppSetting).where(AppSetting.key.in_(keys)))

    async def get_all(self) -> dict[str, str]:
        """Return **all** DB-stored settings as a plain dict."""
        result = await self.db.execute(select(AppSetting))
        rows = result.scalars().all()
        return {str(row.key): str(row.value) for row in rows}

    async def get_effective_dict(self) -> dict[str, Any]:
        """Build a flat dict of effective settings (secrets masked).

        DB-stored values override env-var defaults.  The returned dict
        contains **every** key in :data:`SETTINGS_KEYS` so callers always
        get a complete payload.  Secret values (API keys, tokens, passwords)
        are masked via :func:`mask_secret`.
        """
        base = _masked_settings_payload(get_settings())
        db_overrides = await self.get_all()
        for key, value in db_overrides.items():
            if key in base and value:
                base[key] = (
                    mask_secret(value)
                    if key == "plex_token"
                    else _coerce_setting_type(base[key], value)
                )
        base.update(await self.get_plex_sso_status(db_overrides))
        return base

    async def export_backup(self) -> dict[str, Any]:
        """Return a versioned JSON-serializable backup of restorable non-secrets."""
        values = await self.get_all()
        settings = {
            key: value for key, value in sorted(values.items()) if key in RESTORABLE_SETTING_KEYS
        }
        return {
            "version": SETTINGS_BACKUP_VERSION,
            "exported_at": datetime.now(UTC).isoformat(),
            "settings": settings,
        }

    async def preview_backup(self, payload: bytes | str) -> dict[str, Any]:
        """Validate a backup and return safe preview metadata."""
        backup_settings = parse_settings_backup(payload)
        current = await self.get_all()
        rows = []
        for key, value in sorted(backup_settings.items()):
            current_value = current.get(key)
            rows.append(
                {
                    "key": key,
                    "value": value,
                    "current_value": current_value,
                    "status": "new"
                    if current_value is None
                    else "changed"
                    if current_value != value
                    else "unchanged",
                }
            )
        return {"version": SETTINGS_BACKUP_VERSION, "settings": backup_settings, "rows": rows}

    async def restore_backup(self, payload: bytes | str, *, mode: str) -> dict[str, Any]:
        """Restore a validated backup in update or full-replace mode."""
        if mode not in {"update", "replace"}:
            raise SettingsBackupError("Choose a valid restore mode.")
        backup_settings = parse_settings_backup(payload)
        if mode == "replace":
            await self.delete(*RESTORABLE_SETTING_KEYS)
            for key in RESTORABLE_SETTING_KEYS:
                os.environ.pop(ENV_KEY_MAP[key], None)
        for key, value in backup_settings.items():
            await self.set(key, str(value))
        await self.load_into_environ(clear_existing=False)
        return {"mode": mode, "restored": len(backup_settings)}

    async def get_plex_sso_status(self, db_values: dict[str, str]) -> dict[str, Any]:
        """Return Plex SSO claim metadata without exposing the stored token."""
        token = db_values.get("plex_token") or os.environ.get("PLEX_TOKEN")
        return {
            "plex_claimed_id": db_values.get("plex_claimed_id")
            or os.environ.get("PLEX_CLAIMED_ID"),
            "plex_username": db_values.get("plex_username") or os.environ.get("PLEX_USERNAME"),
            "plex_thumb": db_values.get("plex_thumb") or os.environ.get("PLEX_THUMB"),
            "plex_token_present": bool(token),
        }

    async def load_into_environ(self, clear_existing: bool = False) -> None:
        """Load all DB-stored settings into ``os.environ``.

        Call this once at startup so services that read from
        ``os.environ`` / :func:`get_settings` see the persisted
        values.  DB values override existing process environment values, but
        missing DB rows must not erase values provided by Docker/Compose.
        """
        if clear_existing:
            for env_name in ENV_KEY_MAP.values():
                os.environ.pop(env_name, None)

        db_values = await self.get_all()
        for key, value in db_values.items():
            env_name = ENV_KEY_MAP.get(key, key.upper())
            if value:
                os.environ[env_name] = value

        # Invalidate the cached Settings singleton so the next caller of
        # get_settings() re-reads from the updated environ.
        reload_settings()

    async def ensure_runtime_api_key(self) -> str:
        """Load settings and ensure runtime auth never uses the placeholder key.

        A non-placeholder ``SIFTARR_API_KEY`` explicitly supplied in the process
        environment wins for API auth. Otherwise, the DB-stored key is used; if
        it is missing or still the placeholder, a random key is generated and
        persisted.
        """
        explicit_api_key = os.environ.get("SIFTARR_API_KEY")
        explicit_override_key: str | None = None
        if explicit_api_key and explicit_api_key != PLACEHOLDER_API_KEY:
            explicit_override_key = explicit_api_key

        await self.load_into_environ(clear_existing=False)

        if explicit_override_key is not None:
            os.environ["SIFTARR_API_KEY"] = explicit_override_key
            reload_settings()
            return explicit_override_key

        effective_api_key = get_settings().api_key.strip()
        if not effective_api_key or effective_api_key == PLACEHOLDER_API_KEY:
            effective_api_key = generate_api_key()
            await self.set("api_key", effective_api_key)
            os.environ["SIFTARR_API_KEY"] = effective_api_key
            reload_settings()

        return effective_api_key

    async def get_last_sync_success_at(self, service: str) -> datetime | None:
        """Return the persisted last successful sync timestamp for *service*."""
        return parse_sync_timestamp(await self.get(_sync_success_key(service)))

    async def record_sync_success(self, service: str, when: datetime | None = None) -> datetime:
        """Persist a successful sync timestamp for *service*."""
        synced_at = when or datetime.now(UTC)
        await self.set(_sync_success_key(service), serialize_sync_timestamp(synced_at))
        return synced_at

    async def is_sync_stale(self, service: str, now: datetime | None = None) -> bool:
        """Return True when *service* has never synced or is older than 24 hours."""
        return is_sync_timestamp_stale(await self.get_last_sync_success_at(service), now=now)


def _new_session() -> AsyncSession:
    """Open a session from the app session maker, looked up at call time."""
    assert db_mod.async_session_maker is not None
    return db_mod.async_session_maker()


def _sync_success_key(service: str) -> str:
    if service == "overseerr":
        return OVERSEERR_LAST_SYNC_SUCCESS_KEY
    if service == "plex":
        return PLEX_LAST_SYNC_SUCCESS_KEY
    raise ValueError(f"Unknown sync service: {service}")


def serialize_sync_timestamp(value: datetime) -> str:
    """Serialize a sync timestamp as UTC ISO-8601."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def parse_sync_timestamp(value: str | None) -> datetime | None:
    """Parse a persisted sync timestamp, returning None for missing/invalid values."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def is_sync_timestamp_stale(
    last_success_at: datetime | None,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True when timestamp is missing or more than 24 hours old."""
    if last_success_at is None:
        return True
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    if last_success_at.tzinfo is None:
        last_success_at = last_success_at.replace(tzinfo=UTC)
    return current.astimezone(UTC) - last_success_at.astimezone(UTC) > timedelta(
        seconds=SYNC_STALE_AFTER
    )


def mask_secret(value: str | None, visible_chars: int = 4) -> str | None:
    """Mask a secret value, showing only the last *visible_chars* characters.

    Returns ``None`` if *value* is ``None`` or empty.
    Returns the original value unchanged if it is shorter than *visible_chars* + 1.
    """
    if not value:
        return None
    if len(value) <= visible_chars:
        return value
    return f"{'*' * (len(value) - visible_chars)}{value[-visible_chars:]}"


def _coerce_setting_type(current: Any, raw: str) -> Any:
    """Coerce a string *raw* value to match the type of *current*."""
    if isinstance(current, bool):
        return raw.lower() in ("true", "1", "yes")
    if isinstance(current, int):
        try:
            return int(raw)
        except ValueError, TypeError:
            return current
    return raw


def _masked_settings_payload(settings: Any) -> dict[str, Any]:
    """Build the flat effective settings dict from *settings* with secrets masked."""
    return {
        "overseerr_url": str(settings.overseerr_url or ""),
        "overseerr_api_key": mask_secret(settings.overseerr_api_key) or "",
        "prowlarr_url": str(settings.prowlarr_url or ""),
        "prowlarr_api_key": mask_secret(settings.prowlarr_api_key) or "",
        "qbittorrent_url": str(settings.qbittorrent_url or ""),
        "qbittorrent_api_key": mask_secret(settings.qbittorrent_api_key) or "",
        "qbittorrent_move_enabled": settings.qbittorrent_move_enabled,
        "qbittorrent_move_completed_dir": settings.qbittorrent_move_completed_dir,
        "qbittorrent_move_movie_root": settings.qbittorrent_move_movie_root,
        "qbittorrent_move_tv_root": settings.qbittorrent_move_tv_root,
        "qbittorrent_move_unmanaged_fallback_enabled": settings.qbittorrent_move_unmanaged_fallback_enabled,
        "qbittorrent_move_retention_weeks": settings.qbittorrent_move_retention_weeks,
        "plex_url": str(settings.plex_url or ""),
        "plex_token": mask_secret(settings.plex_token) or "",
        "plex_token_present": bool(settings.plex_token),
        "api_key": mask_secret(settings.api_key) or "",
        "tz": settings.tz,
        "staging_mode_enabled": settings.staging_mode_enabled,
        "overseerr_poll_interval_minutes": settings.overseerr_poll_interval_minutes,
        "qbittorrent_completion_poll_interval_seconds": settings.qbittorrent_completion_poll_interval_seconds,
        "plex_fast_sync_interval_minutes": settings.plex_fast_sync_interval_minutes,
        "plex_full_sync_frequency": settings.plex_full_sync_frequency,
        "plex_full_sync_time": settings.plex_full_sync_time,
    }


async def build_settings_page_context(
    request,
    db: AsyncSession,
    *,
    effective_settings: dict[str, Any],
) -> dict[str, Any]:
    """Build the shared context required by the settings page."""
    staging_enabled = get_settings().staging_mode_enabled

    queue_service = PendingQueueService(db)
    pending_count = len(await queue_service.get_ready_for_retry())

    return {
        "request": request,
        "app_version": __version__,
        "staging_enabled": staging_enabled,
        "pending_count": pending_count,
        "scheduler_status": await build_scheduler_status(),
        "env": effective_settings,
    }


def serialize_datetime(value: datetime | None) -> str | None:
    """Serialize datetimes for compact status rendering."""
    return value.isoformat(sep=" ", timespec="seconds") if value is not None else None


def _coerce_int(value: Any) -> int:
    return value if isinstance(value, int) else 0


def parse_settings_backup(payload: bytes | str) -> dict[str, str]:
    """Parse and validate a settings backup, rejecting secrets and unknown keys."""
    try:
        raw = payload.decode("utf-8") if isinstance(payload, bytes) else payload
        data = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SettingsBackupError("Upload a valid JSON settings backup.") from exc
    if not isinstance(data, dict) or data.get("version") != SETTINGS_BACKUP_VERSION:
        raise SettingsBackupError("Unsupported settings backup version.")
    settings = data.get("settings")
    if not isinstance(settings, dict):
        raise SettingsBackupError("Settings backup is missing a settings object.")

    invalid = sorted(set(settings) - RESTORABLE_SETTING_KEYS)
    if invalid:
        raise SettingsBackupError(
            f"Backup contains non-restorable setting(s): {', '.join(invalid)}"
        )

    parsed: dict[str, str] = {}
    for key, value in settings.items():
        if isinstance(value, bool):
            parsed[key] = "true" if value else "false"
        elif isinstance(value, (int, float, str)):
            parsed[key] = str(value)
        elif value is None:
            parsed[key] = ""
        else:
            raise SettingsBackupError(f"Setting {key} must be a scalar value.")
    return parsed


def build_manual_plex_job_message(job_label: str, result: Any) -> tuple[str, str]:
    """Build a concise manual-trigger status message for Plex jobs."""
    if result.status == "locked":
        return f"{job_label} is already in progress.", "error"
    if result.status != "completed":
        return f"{job_label} failed: {result.error}", "error"

    transitioned = f"Transitioned {result.completed_requests} request(s)."
    message = f"{job_label} completed. {transitioned}"
    metrics = result.metrics_payload
    if isinstance(metrics, dict):
        scanned = metrics.get("scanned_items")
        matched = metrics.get("matched_requests")
        skipped = _coerce_int(metrics.get("skipped_on_error_items"))
        completed = _coerce_int(metrics.get("completed_requests"))
        if scanned is None:
            message = f"{job_label} completed. Transitioned {completed} request(s)."
        elif skipped:
            details = (
                f"completed {completed}, matched {matched or 0}, "
                f"scanned {scanned}, errors {max(skipped, 1)}"
            )
            message = f"{job_label} completed partially. {transitioned} {details.capitalize()}."
        else:
            message = (
                f"{message} Recent scan completed; completed {completed}, "
                f"matched {matched or 0}, scanned {scanned}."
            )

    return message, "success"


async def build_scheduler_status() -> dict[str, Any]:
    """Build scheduler health and scheduled job rows for Settings."""
    from app.siftarr.main import scheduler_service
    from app.siftarr.services.admin.scheduler_service import (
        PLEX_POLL_JOB_NAME,
        PLEX_RECENT_SCAN_JOB_NAME,
    )

    if scheduler_service is None:
        return {"available": False, "running": False, "jobs": [], "active_jobs": []}
    snapshot = await scheduler_service.get_status_snapshot()
    plex_state = snapshot.get("plex_state", {}) if isinstance(snapshot, dict) else {}
    plex_labels = {
        PLEX_RECENT_SCAN_JOB_NAME: "Recent Plex Scan",
        PLEX_POLL_JOB_NAME: "Plex Poll",
    }
    job_rows = []
    for job in snapshot.get("jobs", []):
        state = plex_state.get(job.get("id"), {})
        job_rows.append(
            {
                "id": job.get("id"),
                "name": job.get("name") or job.get("id"),
                "label": plex_labels.get(job.get("id"), job.get("name") or job.get("id")),
                "trigger": job.get("trigger"),
                "next_run": serialize_datetime(job.get("next_run")),
                "last_run": serialize_datetime(state.get("last_run")),
                "last_success": serialize_datetime(state.get("last_success")),
                "last_error": state.get("last_error"),
                "locked": bool(state.get("locked"))
                or (
                    job.get("id") == "check_download_completion"
                    and snapshot.get("download_completion_locked")
                ),
                "lock_owner": state.get("lock_owner"),
                "manual_action": {
                    PLEX_RECENT_SCAN_JOB_NAME: "/settings/run-recent-plex-scan",
                    PLEX_POLL_JOB_NAME: "/settings/run-plex-poll",
                    "check_download_completion": "/settings/run-qbit-move",
                    "retry_pending": "/settings/retry-pending",
                }.get(job.get("id")),
            }
        )
    return {
        "available": bool(snapshot.get("available")),
        "running": bool(snapshot.get("running")),
        "jobs": job_rows,
        "active_jobs": snapshot.get("active_jobs", []),
    }


def build_sse_progress(
    phase: str,
    *,
    current: int | None = None,
    total: int | None = None,
    title: str | None = None,
    active: list[str] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Build a progress payload for SSE consumers."""
    payload: dict[str, Any] = {"phase": phase}
    if current is not None:
        payload["current"] = current
    if total is not None:
        payload["total"] = total
    if title is not None:
        payload["title"] = title
    if active is not None:
        payload["active"] = active[:16]
    payload.update(extra)
    return payload


def add_overall_progress(
    payload: dict[str, Any],
    *,
    current: float,
    total: int,
    terminal: bool = False,
) -> dict[str, Any]:
    """Attach weighted overall progress fields for SSE consumers."""
    safe_total = max(1, total)
    maximum = safe_total if terminal else max(0, safe_total - 0.01)
    safe_current = max(0.0, min(float(current), float(maximum)))
    payload["overall_current"] = round(safe_current, 2)
    payload["overall_total"] = safe_total
    payload["overall_percent"] = round((safe_current / safe_total) * 100, 1)
    return payload


def serialize_sse(data: dict[str, Any]) -> str:
    """Serialize a payload as an SSE event."""
    return f"data: {json.dumps(data)}\n\n"


async def run_bounded_with_progress(
    items: list[Any],
    limit: int,
    worker,
    *,
    on_event,
    phase: str,
) -> list[Any]:
    """Run async work with bounded concurrency and progress callbacks."""
    total = len(items)
    semaphore = asyncio.Semaphore(max(1, limit))
    active_titles: list[str] = []
    active_lock = asyncio.Lock()
    started = 0
    finished = 0

    async def emit(payload: dict[str, Any]) -> None:
        await maybe_await(on_event(payload))

    if total == 0:
        await emit(
            build_sse_progress(
                phase,
                current=0,
                total=1,
                started=0,
                completed=0,
                active=[],
            )
        )
        return []

    async def run(item: Any) -> Any:
        nonlocal started, finished
        title = getattr(item, "title", None) or f"Request #{getattr(item, 'id', '?')}"

        async with semaphore:
            async with active_lock:
                started += 1
                active_titles.append(title)
                active_snapshot = active_titles[:16]

            await emit(
                build_sse_progress(
                    phase,
                    current=finished,
                    total=total,
                    started=started,
                    completed=finished,
                    title=title,
                    active=active_snapshot,
                )
            )

            try:
                return await worker(item)
            finally:
                async with active_lock:
                    with contextlib.suppress(ValueError):
                        active_titles.remove(title)
                    finished += 1
                    active_snapshot = active_titles[:16]

                await emit(
                    build_sse_progress(
                        phase,
                        current=finished,
                        total=total,
                        started=started,
                        completed=finished,
                        title=title,
                        active=active_snapshot,
                    )
                )

    return await asyncio.gather(*(run(item) for item in items))


async def rescan_plex_tv_request(
    request_id: int,
    plex,
    runtime_settings,
) -> bool:
    """Resync one TV request on an isolated DB session."""
    from app.siftarr.services.lifecycle.episode_sync_service import EpisodeSyncService

    async with _new_session() as worker_db:
        overseerr = OverseerrService(settings=runtime_settings)
        episode_sync = EpisodeSyncService(worker_db, overseerr=overseerr, plex=plex)
        try:
            await episode_sync.sync_request(request_id)
        except Exception:
            await worker_db.rollback()
            logger.exception(
                "Plex TV resync failed for request_id=%s during settings rescan",
                request_id,
            )
            return False

    return True


async def rescan_plex_requests(
    db,
    runtime_settings,
    plex,
    *,
    on_event=None,
    shallow: bool = False,
) -> tuple[int, int, int]:
    """Run the manual Plex rescan path."""
    mode = "partial" if shallow else "full"
    polling_service = PlexPollingService(db, plex)

    if shallow:
        # ── Partial sync: scan recently added Plex items only ──
        if on_event is not None:
            await on_event(
                build_sse_progress(
                    "connecting",
                    mode=mode,
                    message="Scanning recently added Plex items for matching requests...",
                )
            )

        async def emit_scan_progress(payload: dict[str, Any]) -> None:
            if on_event is None:
                return
            await on_event(
                build_sse_progress(
                    "processing",
                    current=payload.get("current", 0),
                    total=payload.get("total"),
                    title=payload.get("title"),
                    active=payload.get("active", []),
                    mode=mode,
                    message=(f"Checking recently added Plex items: {payload.get('title', '')}"),
                )
            )

        result = await polling_service.scan_recent(on_progress=emit_scan_progress)

        matched = result.metrics.matched_requests
        skipped = result.metrics.skipped_on_error_items
        completed = result.completed_requests
        return matched, skipped, completed

    # ── Full sync: resync all active TV requests + poll all ──
    active_requests = await polling_service.get_active_requests()
    active_requests = [req for req in active_requests if req.status != RequestStatus.COMPLETED]

    def title_for(req: RequestModel) -> str:
        return req.title or f"Request #{req.id}"

    tv_requests = [req for req in active_requests if req.media_type == MediaType.TV]
    overall_total = max(1, 1 + len(tv_requests) + len(active_requests))

    configured_concurrency = getattr(runtime_settings, "plex_sync_concurrency", 1)
    sync_concurrency = (
        configured_concurrency
        if isinstance(configured_concurrency, int) and configured_concurrency > 0
        else 1
    )

    if on_event is not None:
        await on_event(
            add_overall_progress(
                build_sse_progress(
                    "fetching",
                    current=0,
                    total=max(1, len(active_requests)),
                    title="Finding active Plex requests for full sync...",
                    active=[title_for(req) for req in active_requests[:16]],
                    mode=mode,
                    message="Full Plex sync: refreshing active non-completed TV metadata.",
                ),
                current=1,
                total=overall_total,
            )
        )

    async def emit_tv_resync_progress(payload: dict[str, Any]) -> None:
        if on_event is None:
            return
        completed_count = payload.get("completed", payload.get("current", 0))
        if not isinstance(completed_count, int):
            completed_count = 0
        await on_event(
            add_overall_progress(
                payload,
                current=1 + completed_count,
                total=overall_total,
            )
        )

    async def resync_worker(request: RequestModel) -> bool:
        return await rescan_plex_tv_request(
            request.id,
            plex,
            runtime_settings,
        )

    if tv_requests:
        resync_results = await run_bounded_with_progress(
            tv_requests,
            sync_concurrency,
            resync_worker,
            on_event=emit_tv_resync_progress,
            phase="processing",
        )
    else:
        resync_results = []

    tv_resynced = sum(1 for result in resync_results if result)
    tv_failed = len(resync_results) - tv_resynced

    if on_event is not None:
        await on_event(
            add_overall_progress(
                build_sse_progress(
                    "polling",
                    current=0,
                    total=max(1, len(active_requests)),
                    title="Refreshing metadata and polling Plex availability...",
                    active=[],
                    mode=mode,
                    message="Running full Plex metadata refresh and availability poll...",
                ),
                current=1 + len(tv_requests),
                total=overall_total,
            )
        )

    async def emit_polling_progress(payload: dict[str, Any]) -> None:
        if on_event is None:
            return
        phase = "polling" if payload.get("phase") == "poll" else payload.get("phase", "polling")
        completed_count = payload.get("completed", payload.get("current", 0))
        item_progress = payload.get("item_progress", 0)
        if not isinstance(item_progress, (int, float)):
            item_progress = 0
        poll_current = completed_count if isinstance(completed_count, int) else 0
        poll_total = (
            payload.get("total") if isinstance(payload.get("total"), int) else len(active_requests)
        )
        detail = payload.get("detail") if isinstance(payload.get("detail"), str) else None
        message = "Running full Plex metadata refresh and availability poll..."
        if detail == "tv_episode_availability":
            message = "Checking TV episode availability in Plex..."
        elif detail == "tv_show_lookup":
            message = "Matching TV shows in Plex..."
        elif detail == "movie_lookup":
            message = "Checking movie availability in Plex..."
        await on_event(
            add_overall_progress(
                build_sse_progress(
                    str(phase),
                    current=poll_current,
                    total=poll_total,
                    title=payload.get("title") if isinstance(payload.get("title"), str) else None,
                    active=payload.get("active") if isinstance(payload.get("active"), list) else [],
                    mode=mode,
                    started=payload.get("started"),
                    completed=completed_count,
                    detail=detail,
                    media_type=payload.get("media_type"),
                    concurrency_limit=payload.get("concurrency_limit"),
                    message=message,
                ),
                current=1 + len(tv_requests) + poll_current + float(item_progress),
                total=overall_total,
            )
        )

    completed = await polling_service.poll(on_progress=emit_polling_progress)
    return tv_resynced, tv_failed, completed


def _start_event_task(
    run: Callable[[Callable[[dict[str, Any]], Awaitable[None]]], Awaitable[Any]],
) -> tuple[asyncio.Task[Any], asyncio.Queue[dict[str, Any] | None]]:
    """Run *run* as a task that queues its progress events.

    The queue receives a ``None`` sentinel after the task finishes, whether it
    returns or raises. The task itself is not awaited here; the caller awaits it
    after draining so exceptions propagate as before.
    """
    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

    async def emit(payload: dict[str, Any]) -> None:
        await queue.put(payload)

    async def run_and_signal_done() -> Any:
        try:
            return await run(emit)
        finally:
            await queue.put(None)

    return asyncio.create_task(run_and_signal_done()), queue


async def _drain_task_events(
    queue: asyncio.Queue[dict[str, Any] | None],
) -> AsyncIterator[str]:
    """Yield queued progress payloads as SSE events until the task signals done."""
    while (payload := await queue.get()) is not None:
        yield serialize_sse(payload)


async def rescan_plex_generator(
    *,
    shallow: bool = False,
    on_full_sync_complete=None,
):
    """Yield SSE events for Plex re-scan progress."""
    mode = "partial" if shallow else "full"
    lock_acquired = False
    try:
        yield serialize_sse({"phase": "connecting", "mode": mode})

        if not shallow:
            if _FULL_PLEX_SYNC_LOCK.locked():
                yield serialize_sse(
                    build_sse_progress(
                        "locked",
                        mode=mode,
                        active=[],
                        message="A full Plex sync is already running. Please wait and retry.",
                    )
                )
                return
            await _FULL_PLEX_SYNC_LOCK.acquire()
            lock_acquired = True

        async with _new_session() as db:
            runtime_settings = get_settings()
            plex = PlexService(settings=runtime_settings)
            task, queue = _start_event_task(
                lambda on_event: rescan_plex_requests(
                    db,
                    runtime_settings,
                    plex,
                    on_event=on_event,
                    shallow=shallow,
                )
            )
            async for event in _drain_task_events(queue):
                yield event

            scanned, errors, completed = await task
            if shallow:
                message = (
                    f"Partial Plex sync completed. "
                    f"Scanned {scanned} matching request(s), "
                    f"{errors} error(s), "
                    f"{completed} transitioned to completed."
                )
            else:
                message = (
                    f"Full Plex sync completed. "
                    f"Re-synced {scanned} TV request(s), "
                    f"{errors} failed, "
                    f"{completed} transitioned to completed."
                )
            if not shallow and on_full_sync_complete is not None:
                on_full_sync_complete()
            yield serialize_sse(
                build_sse_progress(
                    "complete",
                    mode=mode,
                    resynced=scanned,
                    failed=errors,
                    completed=completed,
                    active=[],
                    message=message,
                )
            )

    except Exception as exc:
        logger.exception("Plex SSE re-scan failed")
        yield serialize_sse({"phase": "error", "message": f"Plex re-scan error: {exc}"})
    finally:
        if lock_acquired:
            _FULL_PLEX_SYNC_LOCK.release()


@dataclass(slots=True)
class PreparedOverseerrImport:
    external_id: str
    media_type: MediaType
    tmdb_id: int | None
    tvdb_id: int | None
    title: str
    year: int | None
    requester_username: str | None
    requester_email: str | None
    overseerr_request_id: int | None
    media_details: dict | None
    created_at: datetime | None = None


def extract_title_and_year_from_media_details(
    media_details: dict | None,
) -> tuple[str, int | None]:
    """Extract title and year from already-fetched Overseerr media details."""
    if not media_details:
        return "", None

    title = media_details.get("title") or media_details.get("name") or ""
    date_str = media_details.get("releaseDate") or media_details.get("firstAirDate") or ""
    year = None
    if date_str and len(date_str) >= 4:
        with contextlib.suppress(ValueError, TypeError):
            year = int(date_str[:4])
    return title, year


async def prepare_overseerr_import(
    ov_req: dict[str, Any],
    overseerr_service,
    semaphore: asyncio.Semaphore,
    media_details_tasks: dict[tuple[str, int], asyncio.Task[dict | None]],
    media_details_lock: asyncio.Lock,
) -> PreparedOverseerrImport | None:
    """Collect per-request metadata before serial DB writes."""
    media = ov_req.get("media") or {}
    tmdb_id = media.get("tmdbId")
    tvdb_id = media.get("tvdbId")
    overseerr_request_id = ov_req.get("id")

    if tmdb_id is None and tvdb_id is None:
        return None

    external_id = str(tmdb_id) if tmdb_id is not None else str(tvdb_id)
    media_type = MediaType.MOVIE if media.get("mediaType", "") == "movie" else MediaType.TV

    requested_by = ov_req.get("requestedBy") or {}
    username = (
        requested_by.get("username")
        or requested_by.get("plexUsername")
        or requested_by.get("displayName")
    )
    email = requested_by.get("email")

    media_details = None
    media_external_id = tmdb_id if tmdb_id is not None else tvdb_id
    if media_external_id is not None:
        media_type_for_api = "movie" if media_type == MediaType.MOVIE else "tv"
        key = (media_type_for_api, media_external_id)

        async with media_details_lock:
            media_details_task = media_details_tasks.get(key)
            if media_details_task is None:

                async def fetch_media_details() -> dict | None:
                    async with semaphore:
                        return await overseerr_service.get_media_details(
                            media_type_for_api,
                            media_external_id,
                        )

                media_details_task = asyncio.create_task(fetch_media_details())
                media_details_tasks[key] = media_details_task

        media_details = await media_details_task

    title, year = extract_title_and_year_from_media_details(media_details)

    created_at = None
    raw = ov_req.get("createdAt")
    if raw:
        with contextlib.suppress(ValueError, TypeError):
            created_at = datetime.fromisoformat(raw.replace("Z", "+00:00"))

    return PreparedOverseerrImport(
        external_id=external_id,
        media_type=media_type,
        tmdb_id=tmdb_id,
        tvdb_id=tvdb_id,
        title=title,
        year=year,
        requester_username=username,
        requester_email=email,
        overseerr_request_id=overseerr_request_id,
        media_details=media_details,
        created_at=created_at,
    )


async def _has_unavailable_requested_season(
    ov_req: dict[str, Any], overseerr_service: OverseerrService
) -> bool:
    """Return whether a TV request asks for a season that Seerr does not have yet.

    Seerr keeps a fully available show "available" when someone requests a new
    season, so the show status alone cannot tell whether the request is fulfilled.
    """
    media = ov_req.get("media") or {}
    tmdb_id = media.get("tmdbId")
    requested = {season.get("seasonNumber") for season in ov_req.get("seasons") or []}
    if media.get("mediaType") != "tv" or tmdb_id is None or not requested:
        return False
    details = await overseerr_service.get_media_details("tv", tmdb_id)
    if not details:
        # The request stays unlinked, so the next sync checks it again.
        return False
    available = {
        season.get("seasonNumber")
        for season in (details.get("mediaInfo") or {}).get("seasons") or []
        if overseerr_service.normalize_media_status(season.get("status")) == "available"
    }
    return not requested <= available


async def import_overseerr_requests(
    db,
    runtime_settings,
    *,
    on_event=None,
) -> tuple[int, int]:
    """Fetch, filter, and import new Overseerr requests into the local DB."""
    overseerr_service = OverseerrService(settings=runtime_settings)

    async def cleanup_stale_overseerr_requests(upstream_request_ids: set[int]) -> int:
        """Drop Seerr links that are gone upstream; deny requests that lose every link."""
        result = await db.execute(
            select(RequestModel).where(RequestModel.status.in_(STALE_OVERSEERR_CLEANUP_STATUSES))
        )
        queue_service = PendingQueueService(db)
        lifecycle_service = LifecycleService(db)
        denied_count = 0
        for request in result.scalars().all():
            linked_ids = await get_linked_overseerr_request_ids(db, request)
            missing_ids = [i for i in linked_ids if i not in upstream_request_ids]
            if not missing_ids:
                continue
            # The list fetch can miss requests, so only drop a link after Overseerr
            # confirms it is gone. Timeouts and other errors leave the link alone.
            gone_ids = [
                i for i in missing_ids if await overseerr_service.request_exists(i) is False
            ]
            if not gone_ids:
                continue
            remaining_ids = [i for i in linked_ids if i not in gone_ids]
            if remaining_ids:
                await db.execute(
                    sa_delete(RequestOverseerrLink).where(
                        RequestOverseerrLink.overseerr_request_id.in_(gone_ids)
                    )
                )
                if request.overseerr_request_id in gone_ids:
                    request.overseerr_request_id = remaining_ids[0]
                continue

            await queue_service.remove_from_queue(request.id, commit=False)
            # Keep the links so a later sync recognizes the request and does not
            # import it again as a new row.
            await lifecycle_service.transition(
                request.id,
                RequestStatus.DENIED,
                reason="Removed from Overseerr",
                commit=False,
            )
            denied_count += 1
        if denied_count:
            logger.info("Cleaned up %d stale Overseerr-linked request(s)", denied_count)
        return denied_count

    async def emit(payload: dict[str, Any]) -> None:
        if on_event is not None:
            await maybe_await(on_event(payload))

    def progress_current(current: int, total: int) -> int:
        if total <= 0:
            return 0
        return min(current, total - 1)

    await emit(
        build_sse_progress(
            "fetching",
            current=0,
            total=1,
            active=[],
            message="Fetching requests from Overseerr...",
        )
    )
    overseerr_requests = await overseerr_service.get_all_requests(status=None)
    upstream_request_ids = set()
    for ov_req in overseerr_requests:
        request_id = ov_req.get("id")
        if request_id is not None:
            with contextlib.suppress(TypeError, ValueError):
                upstream_request_ids.add(int(request_id))
    await cleanup_stale_overseerr_requests(upstream_request_ids)

    if not overseerr_requests:
        await SettingsStore(db).record_sync_success("overseerr")
        await db.commit()
        return 0, 0

    result = await db.execute(select(RequestModel.external_id))
    existing_external_ids = {row[0] for row in result.fetchall()}
    existing_request_ids = await linked_overseerr_request_ids(db)

    actionable_requests = []
    for index, ov_req in enumerate(overseerr_requests, start=1):
        media = ov_req.get("media") or {}
        request_status = overseerr_service.normalize_request_status(ov_req.get("status"))
        media_status = overseerr_service.normalize_media_status(media.get("status"))
        if request_status in {"pending", "approved"} and (
            media_status != "available"
            or (
                ov_req.get("id") not in existing_request_ids
                and await _has_unavailable_requested_season(ov_req, overseerr_service)
            )
        ):
            actionable_requests.append(ov_req)
        await emit(
            build_sse_progress(
                "filtering",
                current=progress_current(index, len(overseerr_requests)),
                total=len(overseerr_requests),
                active=[],
                message="Filtering actionable Overseerr requests...",
            )
        )

    sync_concurrency = max(1, runtime_settings.overseerr_sync_concurrency)
    sync_semaphore = asyncio.Semaphore(sync_concurrency)
    media_details_tasks: dict[tuple[str, int], asyncio.Task[dict | None]] = {}
    media_details_lock = asyncio.Lock()
    active_prefetch: list[str] = []
    prefetch_completed = 0
    prefetch_lock = asyncio.Lock()

    async def prepare_with_progress(ov_req: dict[str, Any]) -> PreparedOverseerrImport | None:
        nonlocal prefetch_completed
        media = ov_req.get("media") or {}
        title = media.get("title") or media.get("name") or f"Request #{ov_req.get('id', '?')}"
        async with prefetch_lock:
            active_prefetch.append(title)
            active_snapshot = active_prefetch[:16]
            completed_snapshot = prefetch_completed
        await emit(
            build_sse_progress(
                "prefetching",
                current=progress_current(completed_snapshot, len(actionable_requests)),
                total=len(actionable_requests),
                title=title,
                active=active_snapshot,
                message=f"Fetching metadata for {title}...",
            )
        )
        try:
            return await prepare_overseerr_import(
                ov_req,
                overseerr_service,
                sync_semaphore,
                media_details_tasks,
                media_details_lock,
            )
        finally:
            async with prefetch_lock:
                with contextlib.suppress(ValueError):
                    active_prefetch.remove(title)
                prefetch_completed += 1
                active_snapshot = active_prefetch[:16]
                completed_snapshot = prefetch_completed
            await emit(
                build_sse_progress(
                    "prefetching",
                    current=progress_current(completed_snapshot, len(actionable_requests)),
                    total=len(actionable_requests),
                    title=title,
                    active=active_snapshot,
                    message=f"Fetched metadata for {title}.",
                )
            )

    prepared_requests = await asyncio.gather(
        *(prepare_with_progress(ov_req) for ov_req in actionable_requests),
        return_exceptions=True,
    )

    synced_count = 0
    skipped_count = 0
    new_tv_requests: list[RequestModel] = []

    for index, prepared_request in enumerate(prepared_requests, start=1):
        try:
            if isinstance(prepared_request, BaseException):
                logger.exception(
                    "Overseerr request prefetch failed during sync",
                    exc_info=prepared_request,
                )
                skipped_count += 1
                continue
            if prepared_request is None:
                skipped_count += 1
                continue

            prepared = prepared_request
            await emit(
                build_sse_progress(
                    "importing",
                    current=progress_current(index - 1, len(prepared_requests)),
                    total=len(prepared_requests),
                    title=prepared.title,
                    active=[prepared.title] if prepared.title else [],
                    message=f"Importing {prepared.title or 'request'}...",
                )
            )
            # A Seerr request ID is the canonical import identity. External IDs
            # are not globally unique: movie TMDB IDs and TVDB IDs share the
            # same string namespace, and the same title may be requested again
            # after an earlier request was denied. Treating either collision as
            # "already imported" silently drops a real Seerr request.
            if prepared.overseerr_request_id in existing_request_ids or (
                prepared.overseerr_request_id is None
                and prepared.external_id in existing_external_ids
            ):
                linked_request = await db.scalar(
                    select(RequestModel)
                    .join(RequestOverseerrLink, RequestOverseerrLink.request_id == RequestModel.id)
                    .where(
                        RequestOverseerrLink.overseerr_request_id == prepared.overseerr_request_id
                    )
                )
                if linked_request is not None:
                    apply_latest_request_info(
                        linked_request,
                        prepared.created_at,
                        prepared.requester_username,
                        prepared.requester_email,
                    )
                skipped_count += 1
                continue

            # Another Seerr request for media we already track (for example a
            # later season request) links to the existing row.
            existing_request = (
                await find_request_for_media(
                    db, prepared.media_type, prepared.tmdb_id, prepared.tvdb_id
                )
                if prepared.overseerr_request_id is not None
                else None
            )
            if existing_request is not None and prepared.overseerr_request_id is not None:
                reactivated = await attach_overseerr_request(
                    db, existing_request, prepared.overseerr_request_id
                )
                apply_latest_request_info(
                    existing_request,
                    prepared.created_at,
                    prepared.requester_username,
                    prepared.requester_email,
                )
                # Episode sync rewrites episode statuses, so only resync a row
                # that was reactivated. Other rows may have downloads in progress.
                if reactivated:
                    await evaluate_imported_request(
                        db,
                        overseerr_service,
                        existing_request,
                        prefetched_media_details=prepared.media_details,
                        local_episodes=(),
                    )
                    if prepared.media_type == MediaType.TV:
                        new_tv_requests.append(existing_request)
                existing_request_ids.add(prepared.overseerr_request_id)
                synced_count += 1
                continue

            external_id = prepared.external_id
            if external_id in existing_external_ids:
                external_id = f"{external_id}-{prepared.overseerr_request_id}"
                suffix = 2
                while external_id in existing_external_ids:
                    external_id = f"{prepared.external_id}-{prepared.overseerr_request_id}-{suffix}"
                    suffix += 1

            new_request = RequestModel(
                external_id=external_id,
                media_type=prepared.media_type,
                tmdb_id=prepared.tmdb_id,
                tvdb_id=prepared.tvdb_id,
                title=prepared.title,
                year=prepared.year,
                requester_username=prepared.requester_username,
                requester_email=prepared.requester_email,
                status=RequestStatus.PENDING,
                overseerr_request_id=prepared.overseerr_request_id,
                created_at=prepared.created_at,
            )
            db.add(new_request)
            await db.flush()
            if prepared.overseerr_request_id is not None:
                await add_overseerr_link(db, new_request, prepared.overseerr_request_id)
            await evaluate_imported_request(
                db,
                overseerr_service,
                new_request,
                prefetched_media_details=prepared.media_details,
                local_episodes=(),
            )
            if prepared.media_type == MediaType.TV:
                new_tv_requests.append(new_request)
            existing_external_ids.add(external_id)
            if prepared.overseerr_request_id is not None:
                existing_request_ids.add(prepared.overseerr_request_id)
            synced_count += 1
        except Exception:
            logger.exception("Overseerr request import failed during sync")
            skipped_count += 1

    await SettingsStore(db).record_sync_success("overseerr")
    await db.commit()

    if synced_count > 0:
        from app.siftarr.services.lifecycle.episode_sync_service import EpisodeSyncService

        plex_service = PlexService(settings=runtime_settings)
        episode_sync = EpisodeSyncService(db, overseerr=overseerr_service, plex=plex_service)
        for index, req in enumerate(new_tv_requests, start=1):
            try:
                await emit(
                    build_sse_progress(
                        "episode_sync",
                        current=progress_current(index - 1, len(new_tv_requests)),
                        total=len(new_tv_requests),
                        title=req.title,
                        active=[req.title],
                        message=f"Syncing TV episodes for {req.title}...",
                    )
                )
                await episode_sync.sync_request(req.id)
            except Exception:
                logger.exception(
                    "Episode sync failed for request_id=%s during import",
                    req.id,
                )
            finally:
                await emit(
                    build_sse_progress(
                        "episode_sync",
                        current=progress_current(index, len(new_tv_requests)),
                        total=len(new_tv_requests),
                        title=req.title,
                        active=[],
                        message=f"Finished TV episode sync for {req.title}.",
                    )
                )

    return synced_count, skipped_count


async def sync_overseerr_generator() -> AsyncIterator[str]:
    """Yield SSE events for Overseerr sync progress."""
    try:
        yield serialize_sse({"phase": "connecting"})

        async with _new_session() as db:
            runtime_settings = get_settings()
            if not runtime_settings.overseerr_url or not runtime_settings.overseerr_api_key:
                yield serialize_sse(
                    {
                        "phase": "error",
                        "message": "Overseerr is not configured. Please set URL and API key.",
                    }
                )
                return

            task, queue = _start_event_task(
                lambda on_event: import_overseerr_requests(db, runtime_settings, on_event=on_event)
            )
            async for event in _drain_task_events(queue):
                yield event

            synced_count, skipped_count = await task
            if synced_count > 0:
                message = f"Synced {synced_count} new request(s) from Overseerr"
            elif synced_count == 0 and skipped_count == 0:
                message = "No requests found in Overseerr"
            else:
                message = (
                    "No new actionable requests to sync "
                    f"({skipped_count} already existed or were already available)"
                )

            yield serialize_sse(
                build_sse_progress(
                    "complete",
                    active=[],
                    synced=synced_count,
                    skipped=skipped_count,
                    message=message,
                )
            )
    except Exception as exc:
        logger.exception("Overseerr SSE sync failed")
        yield serialize_sse(build_sse_progress("error", active=[], message=f"Sync error: {exc}"))

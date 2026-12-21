"""Service for detecting when approved/downloading torrents have finished."""

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.siftarr.models.activity_log import ActivityLog, EventType
from app.siftarr.models.download_health import DownloadHealth
from app.siftarr.models.request import (
    NON_TERMINAL_REQUEST_STATUSES,
    Request,
    RequestStatus,
    is_terminal_request_status,
)
from app.siftarr.models.season import Season
from app.siftarr.models.staged_torrent import StagedTorrent
from app.siftarr.services.admin.plex_polling_service import PlexPollingService
from app.siftarr.services.integrations.qbittorrent_service import (
    QbittorrentService,
)
from app.siftarr.services.lifecycle.activity_log_service import ActivityLogService
from app.siftarr.services.lifecycle.overseerr_sync_service import (
    approve_overseerr_request_best_effort,
)
from app.siftarr.services.releases.release_serializers import (
    scope_to_episode_set,
    serialize_target_scope,
)
from app.siftarr.services.utils.torrent_identity import (
    extract_torrent_hash,
    normalize_torrent_name,
    parse_qbit_progress,
)

logger = logging.getLogger(__name__)


def download_completed_torrent_ids(details: str | None) -> set[int]:
    if not details:
        return set()
    try:
        payload = json.loads(details)
    except TypeError, ValueError:
        return set()
    if not isinstance(payload, dict):
        return set()

    torrent_ids: set[int] = set()
    torrent_id = payload.get("torrent_id")
    if isinstance(torrent_id, int):
        torrent_ids.add(torrent_id)
    for item in payload.get("done_torrents") or []:
        if isinstance(item, dict) and isinstance(item.get("torrent_id"), int):
            torrent_ids.add(item["torrent_id"])
    return torrent_ids


def health_shows_finished(health: DownloadHealth) -> bool:
    """Return whether stored observations prove the download finished."""
    progress = parse_qbit_progress(health.last_progress)
    return (
        health.completed_at is not None
        or health.qbit_completed_on is not None
        or (progress is not None and progress >= 1.0)
    )


async def finished_torrent_ids(db: AsyncSession, torrents: dict[int, int]) -> set[int]:
    """Return the torrents with durable proof that they finished downloading.

    ``torrents`` maps staged torrent ID to request ID. A torrent that is only
    missing from qBittorrent is not proof.
    """
    if not torrents:
        return set()
    health_rows = await db.execute(
        select(DownloadHealth).where(DownloadHealth.staged_torrent_id.in_(set(torrents)))
    )
    finished = {
        h.staged_torrent_id for h in health_rows.scalars().all() if health_shows_finished(h)
    }
    unproven_request_ids = {
        request_id for torrent_id, request_id in torrents.items() if torrent_id not in finished
    }
    if unproven_request_ids:
        entries = await db.execute(
            select(ActivityLog.request_id, ActivityLog.details).where(
                ActivityLog.request_id.in_(unproven_request_ids),
                ActivityLog.event_type == EventType.DOWNLOAD_COMPLETED.value,
            )
        )
        for _request_id, details in entries.all():
            finished.update(download_completed_torrent_ids(details) & torrents.keys())
    return finished


class DownloadCompletionService:
    """Checks finished downloads and reconciles request availability via Plex."""

    _plex_error_backoff_until_by_request_id: dict[int, datetime] = {}
    _PLEX_ERROR_BACKOFF_SECONDS = 60
    # Plex checks for finished torrents that qBittorrent no longer lists. These
    # can stay approved for months, so check them rarely and a few at a time.
    _next_gone_check_by_request_id: dict[int, datetime] = {}
    _GONE_CHECK_INTERVAL = timedelta(minutes=45)
    _GONE_CHECKS_PER_CYCLE = 5

    def __init__(
        self,
        db: AsyncSession,
        qbittorrent_service: QbittorrentService,
        plex_polling_service: PlexPollingService | Any,
    ) -> None:
        self.db = db
        self.qbittorrent = qbittorrent_service
        self.plex_polling = plex_polling_service

    async def check_downloading_requests(self) -> int:
        """Check all approved torrents and reconcile requests when downloads finish.

        Steps:
        1. Query StagedTorrents with status=="approved" whose Request is non-terminal.
        2. For each torrent determine qBit progress (via hash or name fragment).
        3. Mark torrents as qBit-done only when qBit confirms progress >= 1.0.
        4. When ANY approved torrent for a request is qBit-done, check Plex.
        5. If Plex confirms availability, reuse Plex polling reconciliation for the request.

        Returns:
            Number of requests reconciled this cycle.
        """
        # 1. Fetch all approved torrents whose request is not terminal.  An
        # approved torrent is an active download in its own right: TV requests
        # with mixed episode states can derive back to PENDING/SEARCHING while
        # a torrent is still downloading, so gating on STAGED/DOWNLOADING would
        # skip reconciliation for those torrents forever.
        stmt = (
            select(StagedTorrent, Request)
            .join(Request, Request.id == StagedTorrent.request_id)
            .where(
                StagedTorrent.status == "approved",
                Request.status.in_(NON_TERMINAL_REQUEST_STATUSES),
            )
            .options(selectinload(Request.seasons).selectinload(Season.episodes))
        )
        rows = [
            (torrent, request)
            for torrent, request in (await self.db.execute(stmt)).all()
            if not is_terminal_request_status(request.status)
        ]

        if not rows:
            logger.debug("DownloadCompletionService: no active downloading torrents")
            return 0

        logger.debug("DownloadCompletionService: checking %d approved torrent(s)", len(rows))

        # 2 & 3. Determine per-torrent qBit progress and which are "done"
        # Batch-fetch all qBittorrent torrents once for local matching
        # The swallowing adapter returns [] for both an outage and an empty
        # qBit instance.  Completion must use the strict method so an outage
        # cannot masquerade as a missing completed torrent.
        try:
            all_torrents = await self.qbittorrent.get_all_active_torrents_or_raise()
        except Exception:
            logger.warning("DownloadCompletionService: qBittorrent unavailable; skipping cycle")
            return 0
        by_hash: dict[str, dict[str, Any]] = {}
        by_name: dict[str, dict[str, Any]] = {}
        for t in all_torrents:
            h = t.get("hash")
            if h:
                by_hash[h.lower()] = t
            n = t.get("name")
            if n:
                by_name[normalize_torrent_name(str(n))] = t

        done_torrent_ids: set[int] = set()
        qbit_evidence_by_torrent_id: dict[int, dict[str, Any]] = {}
        for torrent, _request in rows:
            # Prefer the stored info_hash (most reliable), then fall back to
            # extracting from magnet URI or computing from the .torrent file.
            torrent_hash = extract_torrent_hash(torrent.magnet_url, torrent.torrent_path)
            stored_hash = torrent.info_hash
            if stored_hash and stored_hash.strip().casefold() != "ok.":
                torrent_hash = stored_hash
            info: dict[str, Any] | None = None

            if torrent_hash:
                info = by_hash.get(torrent_hash.lower())
            else:
                # No hash available — fall back to name matching with
                # normalised separators (spaces vs dots vs dashes).
                title_norm = normalize_torrent_name(torrent.title)
                info = next(
                    (t for qname, t in by_name.items() if title_norm in qname),
                    None,
                )
            progress = info.get("progress") if info else None

            # A missing torrent is not completion evidence.  It may have been
            # deleted, lost, or hidden by an outage.  Only an observed progress
            # value at 100% can start Plex reconciliation.
            numeric_progress = parse_qbit_progress(progress)
            qbit_done = numeric_progress is not None and numeric_progress >= 1.0
            qbit_evidence_by_torrent_id[torrent.id] = {
                "torrent_id": torrent.id,
                "title": torrent.title,
                "hash": torrent_hash,
                "qbit_found": info is not None,
                "qbit_progress": progress,
                "qbit_state": info.get("state") if info else None,
            }
            if qbit_done:
                done_torrent_ids.add(torrent.id)

        # 4. Group by request_id: check Plex once per request when any approved torrent is done
        request_map: dict[int, tuple[Request, list[StagedTorrent]]] = {}
        for torrent, request in rows:
            if request.id not in request_map:
                request_map[request.id] = (request, [])
            request_map[request.id][1].append(torrent)

        for request, torrents in request_map.values():
            if any(qbit_evidence_by_torrent_id[t.id]["qbit_found"] for t in torrents):
                await approve_overseerr_request_best_effort(
                    self.db,
                    request,
                    reason="qbit_present_evidence",
                )

        gone_request_map = await self._due_gone_torrents(request_map, qbit_evidence_by_torrent_id)

        completed = 0
        activity_log = ActivityLogService(self.db)
        ready_request_map: dict[int, tuple[Request, list[StagedTorrent], list[StagedTorrent]]] = {}
        for request_id, (request, torrents) in request_map.items():
            done_torrents = [t for t in torrents if t.id in done_torrent_ids]
            if done_torrents or request_id in gone_request_map:
                ready_request_map[request_id] = (request, torrents, done_torrents)

        if not ready_request_map:
            logger.debug("DownloadCompletionService: completed %d request(s) this cycle", completed)
            return completed

        existing_download_completed_logs_result = await self.db.execute(
            select(ActivityLog.request_id, ActivityLog.details).where(
                ActivityLog.request_id.in_(set(ready_request_map)),
                ActivityLog.event_type == EventType.DOWNLOAD_COMPLETED.value,
            )
        )
        completed_torrent_ids_by_request: dict[int, set[int]] = {
            request_id: set() for request_id in ready_request_map
        }
        for request_id, details in existing_download_completed_logs_result.all():
            if request_id is None:
                continue
            completed_torrent_ids_by_request.setdefault(request_id, set()).update(
                download_completed_torrent_ids(details)
            )

        for request_id, (request, torrents, done_torrents) in ready_request_map.items():
            # 4b. At least one torrent is done/missing – check Plex immediately.
            logger.debug(
                "DownloadCompletionService: %d/%d torrent(s) done for request_id=%s title=%s, checking Plex",
                len(done_torrents),
                len(torrents),
                request_id,
                request.title,
            )

            # Gone torrents only get the Plex check: no Seerr approval and no
            # second DOWNLOAD_COMPLETED entry.
            if done_torrents:
                await approve_overseerr_request_best_effort(
                    self.db,
                    request,
                    reason="qbit_completion_evidence",
                )

            existing_torrent_ids = completed_torrent_ids_by_request[request_id]
            newly_done_torrents = [t for t in done_torrents if t.id not in existing_torrent_ids]
            if newly_done_torrents:
                await activity_log.log(
                    EventType.DOWNLOAD_COMPLETED,
                    request_id=request_id,
                    details={
                        "title": request.title,
                        "torrent_count": len(torrents),
                        "done_torrents": [
                            qbit_evidence_by_torrent_id[t.id] for t in newly_done_torrents
                        ],
                    },
                )
                existing_torrent_ids.update(t.id for t in newly_done_torrents)
                await self.db.commit()

            backoff_until = self._plex_error_backoff_until_by_request_id.get(request_id)
            if backoff_until and backoff_until > datetime.now(UTC):
                logger.debug(
                    "DownloadCompletionService: request_id=%s Plex check in transient-error backoff until %s",
                    request_id,
                    backoff_until.isoformat(),
                )
                continue

            try:
                reconcile_result = (
                    await self.plex_polling.check_completed_download_waiting_for_plex(
                        request,
                        episode_keys=self._covered_episode_keys(
                            request, done_torrents + gone_request_map.get(request_id, [])
                        ),
                    )
                )
                self._plex_error_backoff_until_by_request_id.pop(request_id, None)

                if (
                    reconcile_result.available
                    and reconcile_result.status_after == RequestStatus.COMPLETED
                ):
                    completed += 1

                    await activity_log.log(
                        EventType.PLEX_AVAILABLE,
                        request_id=request_id,
                        details={
                            "title": request.title,
                            "reason": reconcile_result.reason,
                        },
                    )
                    await self.db.commit()

                    logger.info(
                        "DownloadCompletionService: checked request_id=%s title=%s via Plex (%s)",
                        request_id,
                        request.title,
                        reconcile_result.reason,
                    )
                else:
                    logger.debug(
                        "DownloadCompletionService: request_id=%s not yet on Plex, will retry",
                        request_id,
                    )
            except Exception:
                self._plex_error_backoff_until_by_request_id[request_id] = datetime.now(
                    UTC
                ) + timedelta(seconds=self._PLEX_ERROR_BACKOFF_SECONDS)
                logger.exception(
                    "DownloadCompletionService: error checking Plex for request_id=%s", request_id
                )

        logger.debug("DownloadCompletionService: completed %d request(s) this cycle", completed)
        return completed

    async def _due_gone_torrents(
        self,
        request_map: dict[int, tuple[Request, list[StagedTorrent]]],
        qbit_evidence_by_torrent_id: dict[int, dict[str, Any]],
    ) -> dict[int, list[StagedTorrent]]:
        """Pick finished torrents, gone from qBittorrent, that need a Plex check now."""
        now = datetime.now(UTC)
        never = datetime.min.replace(tzinfo=UTC)
        next_check = self._next_gone_check_by_request_id
        due: dict[int, list[StagedTorrent]] = {}
        for request_id, (request, torrents) in request_map.items():
            if next_check.get(request_id, never) > now:
                continue
            gone = [
                t
                for t in torrents
                if not qbit_evidence_by_torrent_id[t.id]["qbit_found"]
                and not self._already_available(request, t)
            ]
            if gone:
                due[request_id] = gone
        finished = await finished_torrent_ids(
            self.db, {t.id: request_id for request_id, gone in due.items() for t in gone}
        )

        picked: dict[int, list[StagedTorrent]] = {}
        # Longest waiting first, so the per-cycle limit cannot starve a request.
        for request_id in sorted(due, key=lambda i: (next_check.get(i, never), i)):
            proven = [t for t in due[request_id] if t.id in finished]
            if proven:
                if len(picked) >= self._GONE_CHECKS_PER_CYCLE:
                    continue
                picked[request_id] = proven
            next_check[request_id] = now + self._GONE_CHECK_INTERVAL
        return picked

    def _already_available(self, request: Request, torrent: StagedTorrent) -> bool:
        """Return whether every TV episode of a torrent is already completed."""
        keys = self._covered_episode_keys(request, [torrent])
        if not keys:
            return False
        return all(
            episode.status == RequestStatus.COMPLETED
            for season in request.seasons
            for episode in season.episodes
            if (season.season_number, episode.episode_number) in keys
        )

    def _covered_episode_keys(
        self,
        request: Request,
        done_torrents: list[StagedTorrent],
    ) -> set[tuple[int, int]] | None:
        if request.media_type.value != "tv":
            return None
        requested_episode_keys = {
            (season.season_number, episode.episode_number)
            for season in request.seasons
            for episode in season.episodes
        }
        if not requested_episode_keys:
            return None
        known_season_numbers = [season.season_number for season in request.seasons]
        covered: set[tuple[int, int]] = set()
        for torrent in done_torrents:
            scope = serialize_target_scope(media_type=request.media_type, title=torrent.title)
            scope_keys = scope_to_episode_set(scope, known_season_numbers)
            if not scope_keys:
                return requested_episode_keys
            for season_number, episode_number in scope_keys:
                if episode_number is None:
                    covered.update(key for key in requested_episode_keys if key[0] == season_number)
                elif (season_number, episode_number) in requested_episode_keys:
                    covered.add((season_number, episode_number))
        return covered or None

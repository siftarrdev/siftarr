"""Helpers for deleting active downloads and resetting request state."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.siftarr.models.activity_log import EventType
from app.siftarr.models.request import (
    RESETTABLE_EPISODE_DOWNLOAD_STATUSES,
    MediaType,
    Request,
    RequestStatus,
    is_mutable_request_status,
)
from app.siftarr.models.staged_torrent import StagedTorrent
from app.siftarr.services.integrations.qbittorrent_service import QbittorrentService
from app.siftarr.services.lifecycle.activity_log_service import ActivityLogService
from app.siftarr.services.lifecycle.lifecycle_service import LifecycleService
from app.siftarr.services.utils.torrent_identity import parse_magnet_info_hash


@dataclass(slots=True)
class DeleteDownloadResult:
    success: bool
    message: str | None = None
    qbit_hash: str | None = None


@dataclass(slots=True)
class _HashResolutionResult:
    success: bool
    qbit_hash: str | None = None
    message: str | None = None


class DownloadQueueService:
    def __init__(self, db: AsyncSession, qbittorrent: QbittorrentService) -> None:
        self.db = db
        self.qbittorrent = qbittorrent

    async def delete_download(self, torrent: StagedTorrent) -> DeleteDownloadResult:
        request = await self._load_request(torrent.request_id) if torrent.request_id else None
        hash_result = await self._resolve_qbit_hash(torrent)
        if not hash_result.success:
            return DeleteDownloadResult(False, hash_result.message)

        torrent_hash = hash_result.qbit_hash
        if torrent_hash is not None:
            deleted = await self.qbittorrent.delete_torrent(torrent_hash, delete_files=True)
            if not deleted:
                return DeleteDownloadResult(False, "Failed to delete torrent from qBittorrent")

        torrent.status = "discarded"
        torrent.move_status = None
        torrent.move_error = None
        torrent.moved_path = None
        torrent.moved_at = None

        if request is not None:
            if request.media_type == MediaType.TV:
                await LifecycleService(self.db).release_episodes(
                    request.id, [torrent.title], statuses=RESETTABLE_EPISODE_DOWNLOAD_STATUSES
                )
            elif is_mutable_request_status(request.status):
                request.status = RequestStatus.PENDING

        await ActivityLogService(self.db).log(
            EventType.DOWNLOAD_STARTED,
            request_id=torrent.request_id,
            details={"torrent_id": torrent.id, "title": torrent.title, "action": "deleted"},
        )
        await self.db.flush()
        return DeleteDownloadResult(True, qbit_hash=torrent_hash)

    async def _resolve_qbit_hash(self, torrent: StagedTorrent) -> _HashResolutionResult:
        candidates = [torrent.info_hash]
        candidates.append(parse_magnet_info_hash(torrent.magnet_url))
        try:
            for candidate in candidates:
                if candidate:
                    info = await self._get_torrent_info(candidate)
                    if info:
                        return _HashResolutionResult(
                            True, str(info.get("hash") or candidate).lower()
                        )
            info = await self._get_torrent_info_by_name(torrent.title)
        except Exception as exc:
            return _HashResolutionResult(
                False, message=f"Failed to look up qBittorrent torrent: {exc}"
            )
        return _HashResolutionResult(
            True, str(info.get("hash")).lower() if info and info.get("hash") else None
        )

    async def _get_torrent_info(self, torrent_hash: str) -> dict[str, Any] | None:
        return await self.qbittorrent.get_torrent_info_or_raise(torrent_hash)

    async def _get_torrent_info_by_name(self, title: str) -> dict[str, Any] | None:
        return await self.qbittorrent.get_torrent_info_by_name_or_raise(title)

    async def _load_request(self, request_id: int | None) -> Request | None:
        if request_id is None:
            return None
        result = await self.db.execute(select(Request).where(Request.id == request_id))
        return result.scalar_one_or_none()

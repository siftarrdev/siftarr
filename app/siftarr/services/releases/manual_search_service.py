"""Manual search: find any title and send a release to qBittorrent without a request.

No ``Request`` row is created. Plex polling would complete a request for an
already-owned title at once.
"""

import logging
import re

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.siftarr.models.activity_log import EventType
from app.siftarr.models.download_health import DownloadHealth
from app.siftarr.models.request import MediaType
from app.siftarr.models.staged_torrent import STAGED_STATUS_APPROVED, StagedTorrent
from app.siftarr.services.decisions.rule_engine import ReleaseEvaluation
from app.siftarr.services.decisions.rule_engine_provider import get_rule_engine
from app.siftarr.services.integrations.prowlarr_service import ProwlarrRelease, ProwlarrService
from app.siftarr.services.integrations.qbittorrent_service import MediaCategory, QbittorrentService
from app.siftarr.services.lifecycle.activity_log_service import ActivityLogService
from app.siftarr.services.releases.release_disposition_service import (
    release_hash,
    release_target_scope,
)
from app.siftarr.services.releases.release_parser import cached_parse_release_coverage
from app.siftarr.services.releases.release_serializers import (
    compact_rule_evidence,
    finalize_releases,
    serialize_evaluated_release,
)
from app.siftarr.services.releases.release_validation_service import (
    ReleaseWarning,
    seeder_warning,
)

logger = logging.getLogger(__name__)

_PROWLARR_CATEGORIES = {MediaType.MOVIE: 2000, MediaType.TV: 5000}
_QBIT_CATEGORIES = {MediaType.MOVIE: MediaCategory.MOVIES, MediaType.TV: MediaCategory.TV}


class ManualSearchError(Exception):
    """Prowlarr or qBittorrent could not complete the operation."""


class ConfirmationRequired(Exception):
    """The release has warnings that the user has not confirmed."""

    def __init__(self, warnings: list[dict[str, str]]) -> None:
        super().__init__("Explicit confirmation required")
        self.warnings = warnings


async def search_releases(
    db: AsyncSession, query: str, media_type: MediaType
) -> tuple[list[dict[str, object]], int]:
    """Return every evaluated release, including rejected ones, and the query time."""
    result = await ProwlarrService().search_text(query, _PROWLARR_CATEGORIES[media_type])
    if result.error:
        raise ManualSearchError(f"Prowlarr search failed: {result.error}")

    engine = await get_rule_engine(db, media_type.value)
    releases = [
        serialize_evaluated_release(
            release,
            engine.evaluate(release),
            coverage=cached_parse_release_coverage(release.title)
            if media_type == MediaType.TV
            else None,
        )
        for release in result.releases
    ]
    return finalize_releases(releases), result.query_time_ms


async def download_release(
    db: AsyncSession,
    release: ProwlarrRelease,
    media_type: MediaType,
    *,
    seeders: int | None,
    confirm_rules: bool,
    confirm_seeders: bool,
) -> None:
    """Send a release to qBittorrent and track it without a request."""
    source = release.magnet_url or release.download_url
    if not source:
        raise ValueError(f"Release '{release.title}' has no usable download source.")

    engine = await get_rule_engine(db, media_type.value)
    evaluation = engine.evaluate(release)
    found: list[ReleaseWarning] = []
    low_seeders = seeder_warning(seeders, observed=seeders is not None)
    if low_seeders and not confirm_seeders:
        found.append(low_seeders)
    if not evaluation.passed and not confirm_rules:
        found.append(
            ReleaseWarning("rules", evaluation.rejection_reason or "Release fails current rules")
        )
    if found:
        raise ConfirmationRequired(
            [
                {"code": warning.code, "message": warning.message, "title": release.title}
                for warning in found
            ]
        )

    # End the read transaction before the network call.
    await db.commit()
    torrent_hash = await QbittorrentService().add_torrent(
        magnet_uri=source, category=_QBIT_CATEGORIES[media_type]
    )
    if torrent_hash is None:
        raise ManualSearchError(f"Failed to send '{release.title}' to qBittorrent.")

    await _track_download(
        db,
        release,
        media_type,
        evaluation,
        torrent_hash=torrent_hash,
        seeders=seeders,
        rules_override=confirm_rules,
        seeders_override=confirm_seeders,
    )
    logger.info("Manual download sent to qBittorrent: title=%s", release.title)


async def _track_download(
    db: AsyncSession,
    release: ProwlarrRelease,
    media_type: MediaType,
    evaluation: ReleaseEvaluation,
    *,
    torrent_hash: str,
    seeders: int | None,
    rules_override: bool,
    seeders_override: bool,
) -> None:
    # qBit can acknowledge an add with "Ok.", which is not a hash.
    info_hash = (
        torrent_hash.lower()
        if re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", torrent_hash)
        else release_hash(release)
    )
    # A request that still has to move this torrent owns it. A second row would
    # move it again, into a folder guessed without the request. After the move,
    # the user may have removed the torrent, so a manual row is needed again.
    if (
        info_hash
        and (
            await db.execute(
                select(StagedTorrent.id)
                .where(
                    StagedTorrent.request_id.is_not(None),
                    StagedTorrent.status == STAGED_STATUS_APPROVED,
                    func.lower(StagedTorrent.info_hash) == info_hash,
                    or_(StagedTorrent.move_status.is_(None), StagedTorrent.move_status != "moved"),
                )
                .limit(1)
            )
        ).first()
    ):
        await ActivityLogService(db).log(
            EventType.DOWNLOAD_STARTED, details={"title": release.title}
        )
        await db.commit()
        return
    manual_downloads = select(StagedTorrent).where(
        StagedTorrent.request_id.is_(None), StagedTorrent.status == STAGED_STATUS_APPROVED
    )
    tracked = None
    if info_hash:
        tracked = (
            await db.execute(manual_downloads.where(StagedTorrent.info_hash == info_hash).limit(1))
        ).scalar_one_or_none()
    if tracked is None:
        tracked = (
            await db.execute(
                manual_downloads.where(
                    StagedTorrent.info_hash.is_(None),
                    StagedTorrent.title == release.title,
                    StagedTorrent.size == release.size,
                    StagedTorrent.indexer == release.indexer,
                ).limit(1)
            )
        ).scalar_one_or_none()

    if tracked is None:
        tracked = StagedTorrent(
            request_id=None,
            torrent_path="",
            json_path="",
            original_filename=release.title,
            title=release.title,
            size=release.size,
            indexer=release.indexer,
            selection_source="manual",
            status=STAGED_STATUS_APPROVED,
        )
        db.add(tracked)
    else:
        # The user may have removed the torrent. Move and watch it again.
        tracked.move_status = tracked.moved_path = tracked.move_error = tracked.moved_at = None
        await db.execute(
            delete(DownloadHealth).where(DownloadHealth.staged_torrent_id == tracked.id)
        )

    tracked.info_hash = info_hash
    tracked.magnet_url = release.magnet_url
    tracked.score = evaluation.total_score
    tracked.seeders_snapshot = seeders
    tracked.rule_evidence_snapshot = compact_rule_evidence(evaluation)
    tracked.target_scope = release_target_scope(release, media_type=media_type)
    tracked.rules_override = rules_override
    tracked.seeders_override = seeders_override
    await db.flush()
    await ActivityLogService(db).log(
        EventType.DOWNLOAD_STARTED,
        details={"torrent_id": tracked.id, "title": release.title},
    )
    await db.commit()

"""Overseerr webhook handler for receiving media requests."""

import contextlib
import logging
from datetime import datetime
from typing import Self

from fastapi import APIRouter, BackgroundTasks, Depends
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.siftarr import database as db_mod
from app.siftarr.config import get_settings
from app.siftarr.database import get_db, init_engine
from app.siftarr.models import MediaType, Request, RequestStatus
from app.siftarr.services.decisions.movie_decision_service import MovieDecisionService
from app.siftarr.services.decisions.tv_decision_service import TVDecisionService
from app.siftarr.services.integrations.overseerr_service import OverseerrService
from app.siftarr.services.integrations.plex_service import PlexService
from app.siftarr.services.integrations.prowlarr_service import ProwlarrService
from app.siftarr.services.integrations.qbittorrent_service import QbittorrentService
from app.siftarr.services.lifecycle.episode_sync_service import EpisodeSyncService
from app.siftarr.services.lifecycle.request_link_service import (
    add_overseerr_link,
    apply_latest_request_info,
    attach_overseerr_request,
    find_request_for_media,
    linked_overseerr_request_ids,
)
from app.siftarr.services.lifecycle.unreleased_service import UnreleasedEvaluator
from app.siftarr.services.utils.media_helpers import extract_media_title_and_year

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhook", tags=["webhooks"])


class OverseerrMedia(BaseModel):
    """Media information from Overseerr webhook."""

    media_type: MediaType = Field(description="Type: 'movie' or 'tv'")
    tmdbid: int | None = Field(default=None, gt=0, description="TMDB ID")
    tvdbid: int | None = Field(default=None, gt=0, description="TVDB ID")
    requested_seasons: list[int] | None = Field(default=None, description="Season numbers")
    requested_episodes: list[int] | None = Field(default=None, description="Episode numbers")

    @model_validator(mode="after")
    def require_media_id(self) -> Self:
        if self.tmdbid is None and self.tvdbid is None:
            raise ValueError("At least one of tmdbid or tvdbid is required")
        return self


class OverseerrUser(BaseModel):
    """User information from Overseerr webhook."""

    username: str | None = None
    email: str | None = None


class OverseerrRequest(BaseModel):
    """Request information from Overseerr webhook."""

    id: int = Field(description="Overseerr request ID")
    created_at: str | None = None


class OverseerrWebhookPayload(BaseModel):
    """Full webhook payload from Overseerr."""

    event: str = Field(description="Event type: 'mediarequested', 'mediaapproved', etc.")
    media: OverseerrMedia
    requestedBy: OverseerrUser | None = None
    request: OverseerrRequest | None = None


async def _handle_existing_media(
    db: AsyncSession,
    payload: OverseerrWebhookPayload,
    external_id: str,
    created_at: datetime | None,
    background_tasks: BackgroundTasks,
) -> dict[str, object] | None:
    """Link the webhook to a local request we already have, or return None."""
    # Both mediarequested and mediaapproved can fire for the same Seerr request.
    if payload.request and payload.request.id:
        if payload.request.id in await linked_overseerr_request_ids(db):
            return {
                "status": "duplicate",
                "message": f"Request for overseerr_request_id={payload.request.id} already exists",
            }
        # Another Seerr request for media we already track (for example a later
        # season request) links to the existing row instead of adding a duplicate.
        existing_request = await find_request_for_media(
            db, payload.media.media_type, payload.media.tmdbid, payload.media.tvdbid
        )
        if existing_request is None:
            return None
        reactivated = await attach_overseerr_request(db, existing_request, payload.request.id)
        apply_latest_request_info(
            existing_request,
            created_at,
            payload.requestedBy.username if payload.requestedBy else None,
            payload.requestedBy.email if payload.requestedBy else None,
        )
        await db.commit()
        if reactivated:
            background_tasks.add_task(process_request_background, existing_request.id)
        return {"status": "linked", "request_id": existing_request.id}

    existing = await db.execute(select(Request).where(Request.external_id == external_id))
    if existing.scalar_one_or_none() is not None or await find_request_for_media(
        db, payload.media.media_type, payload.media.tmdbid, payload.media.tvdbid
    ):
        return {
            "status": "duplicate",
            "message": f"Request for external_id={external_id} already exists",
        }
    return None


@router.post("/overseerr")
async def receive_overseerr_webhook(
    payload: OverseerrWebhookPayload,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> dict[str, object]:
    """Receive webhook from Overseerr and process the request.

    Args:
        payload: The webhook payload from Overseerr.
        background_tasks: FastAPI background tasks for async processing.
        db: Database session for request persistence.

    Returns:
        A dict containing status and request_id on success.
    """
    # Validate event type
    if payload.event not in ["mediarequested", "mediaapproved"]:
        return {"status": "ignored", "message": f"Event type '{payload.event}' not handled"}

    # Determine media type
    media_type = payload.media.media_type

    base_external_id = str(payload.media.tmdbid or payload.media.tvdbid)
    if payload.request and payload.request.id:
        external_id = f"{base_external_id}-{payload.request.id}"
    else:
        external_id = base_external_id

    # Parse created_at from Overseerr webhook
    created_at = None
    if payload.request and payload.request.created_at:
        with contextlib.suppress(ValueError, TypeError):
            created_at = datetime.fromisoformat(payload.request.created_at.replace("Z", "+00:00"))

    existing = await _handle_existing_media(db, payload, external_id, created_at, background_tasks)
    if existing is not None:
        return existing

    # Fetch title and year from Overseerr media details
    title = ""
    year = None
    # The OverseerrMedia validator guarantees at least one id.
    media_external_id = payload.media.tmdbid or payload.media.tvdbid
    assert media_external_id is not None
    settings = get_settings()
    overseerr_service = OverseerrService(settings=settings)
    title, year = await extract_media_title_and_year(
        overseerr_service, media_type.value, media_external_id
    )

    # Create request record
    request = Request(
        external_id=external_id,
        media_type=media_type,
        tmdb_id=payload.media.tmdbid,
        tvdb_id=payload.media.tvdbid,
        title=title,
        year=year,
        requester_username=payload.requestedBy.username if payload.requestedBy else None,
        requester_email=payload.requestedBy.email if payload.requestedBy else None,
        status=RequestStatus.PENDING,
        overseerr_request_id=payload.request.id if payload.request else None,
        created_at=created_at,
    )
    db.add(request)
    try:
        await db.flush()
        if payload.request and payload.request.id:
            await add_overseerr_link(db, request, payload.request.id)
        await db.commit()
    except IntegrityError:
        # A sync or another webhook added this media during the metadata fetch.
        await db.rollback()
        existing = await _handle_existing_media(
            db, payload, external_id, created_at, background_tasks
        )
        if existing is None:
            raise
        return existing
    await db.refresh(request)

    # Queue background task to process request (placeholder for now)
    background_tasks.add_task(process_request_background, request.id)

    return {"status": "accepted", "request_id": request.id}


async def process_request_background(request_id: int) -> None:
    """Background task to process a request.

    Args:
        request_id: The ID of the request to process.
    """
    if db_mod.async_session_maker is None:
        init_engine()
    assert db_mod.async_session_maker is not None
    async with db_mod.async_session_maker() as db:
        try:
            result = await db.execute(select(Request).where(Request.id == request_id))
            request = result.scalar_one_or_none()

            if not request:
                logger.error("process_request_background: request %s not found", request_id)
                return

            logger.info(
                "Processing request: request_id=%s media_type=%s title=%s",
                request_id,
                request.media_type,
                request.title,
            )

            if request.media_type == MediaType.TV:
                settings = get_settings()
                plex_service = PlexService(settings=settings)
                episode_sync = EpisodeSyncService(db, plex=plex_service)
                try:
                    await episode_sync.sync_request(request.id)
                except Exception:
                    logger.exception("Episode sync failed for request_id=%s", request_id)

            settings = get_settings()
            overseerr = OverseerrService(settings=settings)
            evaluator = UnreleasedEvaluator(db, overseerr)
            try:
                new_status = await evaluator.evaluate_and_apply(request)
            except Exception:
                logger.exception("Unreleased evaluation failed for request_id=%s", request_id)
                new_status = None
            if new_status == RequestStatus.UNRELEASED:
                logger.info("Request %s classified as unreleased; skipping search", request_id)
                return
            await db.refresh(request)

            settings = get_settings()
            prowlarr = ProwlarrService(settings=settings)
            qbittorrent = QbittorrentService(settings=settings)

            if request.media_type == MediaType.MOVIE:
                decision_service = MovieDecisionService(db, prowlarr, qbittorrent)
            else:
                decision_service = TVDecisionService(db, prowlarr, qbittorrent)

            result = await decision_service.process_request(request_id)
            logger.info(
                "Request processing complete: request_id=%s status=%s",
                request_id,
                result.get("status"),
            )
        except Exception:
            logger.exception("Error processing request: request_id=%s", request_id)

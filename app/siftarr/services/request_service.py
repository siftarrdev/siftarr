"""Shared request-loading and validation helpers for router endpoints."""

from urllib.parse import urlsplit

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.siftarr.models.request import MediaType, RequestStatus
from app.siftarr.models.request import Request as RequestModel


async def load_request_or_404(db: AsyncSession, request_id: int) -> RequestModel:
    """Load a request or raise 404."""
    result = await db.execute(select(RequestModel).where(RequestModel.id == request_id))
    request = result.scalar_one_or_none()
    if not request:
        raise HTTPException(status_code=404, detail="Request not found")
    return request


async def ensure_can_reactivate(db: AsyncSession, request: RequestModel) -> None:
    """Raise 409 if acting on a denied row would make a second active row."""
    if request.status != RequestStatus.DENIED or request.tmdb_id is None:
        return
    result = await db.execute(
        select(RequestModel.id)
        .where(
            RequestModel.media_type == request.media_type,
            RequestModel.tmdb_id == request.tmdb_id,
            RequestModel.status != RequestStatus.DENIED,
            RequestModel.id != request.id,
        )
        .limit(1)
    )
    other_id = result.scalar_one_or_none()
    if other_id is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Request #{other_id} for the same title is already active. Use that request.",
        )


def validate_tv_request(request: RequestModel) -> None:
    """Raise HTTPException 400 if the request is not a TV show."""
    if request.media_type != MediaType.TV:
        raise HTTPException(status_code=400, detail="Request is not a TV show")


def ensure_tvdb_id(request: RequestModel) -> int:
    """Raise HTTPException 400 if the request has no TVDB ID; return the ID otherwise."""
    if not request.tvdb_id:
        raise HTTPException(status_code=400, detail="No TVDB ID available")
    return request.tvdb_id


def safe_local_redirect_url(redirect_to: str | None, default: str) -> str:
    """Return redirect_to only when it is a same-origin absolute path."""
    if not redirect_to or "\\" in redirect_to or not redirect_to.startswith("/"):
        return default
    if redirect_to.startswith("//"):
        return default

    parsed = urlsplit(redirect_to)
    if parsed.scheme or parsed.netloc:
        return default
    return redirect_to


def selection_redirect_url(
    redirect_to: str | None,
    request: RequestModel,
    *,
    prefer_staged_view: bool = False,
) -> str:
    """Return a sensible redirect target after release actions."""
    if prefer_staged_view:
        default = "/?tab=staged"
    else:
        default = "/?tab=pending" if request.status == RequestStatus.PENDING else "/?tab=active"
    return safe_local_redirect_url(redirect_to, default)


def bulk_redirect_url(redirect_to: str | None) -> str:
    """Return the target tab after a bulk action completes."""
    return safe_local_redirect_url(redirect_to, "/?tab=pending")

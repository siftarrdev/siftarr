"""Manual search: search any title and download a release without a request."""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Form, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.siftarr.database import get_db
from app.siftarr.models.request import MediaType
from app.siftarr.services.integrations.prowlarr_service import ProwlarrRelease
from app.siftarr.services.releases import manual_search_service

router = APIRouter(prefix="/manual-search", tags=["manual-search"])

MAX_QUERY_LENGTH = 200


@router.get("/results")
async def manual_search_results(
    media_type: MediaType,
    query: str = Query(...),
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    """Search Prowlarr by text and return every release with its rule evaluation."""
    query = query.strip()
    if not query or len(query) > MAX_QUERY_LENGTH:
        raise HTTPException(
            status_code=422, detail=f"Query must be 1 to {MAX_QUERY_LENGTH} characters"
        )
    try:
        releases, query_time_ms = await manual_search_service.search_releases(db, query, media_type)
    except manual_search_service.ManualSearchError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {
        "query": query,
        "media_type": media_type.value,
        "releases": releases,
        "query_time_ms": query_time_ms,
    }


@router.post("/download")
async def manual_search_download(
    media_type: MediaType = Form(...),
    title: str = Form(...),
    size: int = Form(...),
    seeders: int | None = Form(default=None),
    leechers: int = Form(default=0),
    indexer: str = Form(...),
    download_url: str = Form(default=""),
    magnet_url: str | None = Form(default=None),
    info_hash: str | None = Form(default=None),
    publish_date: str | None = Form(default=None),
    resolution: str | None = Form(default=None),
    codec: str | None = Form(default=None),
    release_group: str | None = Form(default=None),
    uploaded_by: str | None = Form(default=None),
    confirm_rules: bool = Form(default=False),
    confirm_seeders: bool = Form(default=False),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """Send one search result straight to qBittorrent."""
    publish_dt = None
    if publish_date:
        try:
            publish_dt = datetime.fromisoformat(publish_date.replace("Z", "+00:00"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid publish_date") from exc

    release = ProwlarrRelease(
        title=title,
        size=size,
        seeders=seeders or 0,
        seeders_observed_at=datetime.now(UTC) if seeders is not None else None,
        leechers=leechers,
        download_url=download_url,
        magnet_url=magnet_url or None,
        info_hash=info_hash or None,
        indexer=indexer,
        publish_date=publish_dt,
        resolution=resolution,
        codec=codec,
        release_group=release_group,
        uploaded_by=uploaded_by,
    )
    try:
        await manual_search_service.download_release(
            db,
            release,
            media_type,
            seeders=seeders,
            confirm_rules=confirm_rules,
            confirm_seeders=confirm_seeders,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except manual_search_service.ConfirmationRequired as exc:
        raise HTTPException(
            status_code=409, detail={"message": str(exc), "warnings": exc.warnings}
        ) from exc
    except manual_search_service.ManualSearchError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"status": "downloading", "message": f"Sent '{title}' to qBittorrent."}

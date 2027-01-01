"""Shared hard validation at release handoff and approval boundaries."""

from dataclasses import dataclass

from app.siftarr.models.request import MediaType, Request
from app.siftarr.services.decisions.rule_engine import ReleaseEvaluation
from app.siftarr.services.releases.release_disposition_service import ReleaseDispositionService
from app.siftarr.services.releases.release_parser import (
    movie_release_identity_rejection_reason,
    tv_release_identity_rejection_reason,
)

LOW_SEEDER_WARNING_THRESHOLD = 2


@dataclass(frozen=True)
class ReleaseWarning:
    code: str
    message: str


def identity_warning(request: object, release: object) -> ReleaseWarning | None:
    media_type = getattr(request, "media_type", None)
    request_title = getattr(request, "title", None)
    if not isinstance(request_title, str):
        return None
    request_year = getattr(request, "year", None)
    args = {
        "request_title": request_title,
        "request_year": request_year if isinstance(request_year, int) else None,
        "release_title": str(getattr(release, "title", "")),
    }
    reason = (
        tv_release_identity_rejection_reason(**args)
        if media_type == MediaType.TV
        else movie_release_identity_rejection_reason(**args)
    )
    return ReleaseWarning("identity", reason) if reason else None


def seeder_warning(seeders: int | None, *, observed: bool) -> ReleaseWarning | None:
    """Warn when the reported seeder count is known and low.

    A zero without an indexer observation means unknown (usenet results have no
    seeders), because stored releases cannot hold a null count.
    """
    if seeders is None or (seeders <= 0 and not observed):
        return None
    if seeders > LOW_SEEDER_WARNING_THRESHOLD:
        return None
    noun = "seeder" if seeders == 1 else "seeders"
    return ReleaseWarning(
        "seeders",
        f"The indexer reported {seeders} {noun}. The download may stall or never finish.",
    )


async def apply_dispositions(
    db, request: Request, evaluations: list[ReleaseEvaluation]
) -> list[ReleaseEvaluation]:
    """Mark blocked evaluations before ranking while retaining them as evidence."""
    blocked = await ReleaseDispositionService(db).blocked_keys(
        request.id,
        [item.release for item in evaluations],
        media_type=request.media_type,
    )
    for evaluation in evaluations:
        disposition = blocked.get(id(evaluation.release))
        if disposition is not None:
            evaluation.passed = False
            reason = disposition.reason or "Previously rejected for this request"
            evaluation.rejection_reason = f"Release blocked: {reason}"
    return evaluations

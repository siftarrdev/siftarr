"""Manual search: every release is returned, and a download needs no request."""

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from app.siftarr.config import Settings
from app.siftarr.database import get_db
from app.siftarr.models import Request, StagedTorrent
from app.siftarr.routers import manual_search
from app.siftarr.services.integrations import prowlarr_service as prowlarr_module
from app.siftarr.services.releases import manual_search_service
from tests.factories import make_request, make_rule, make_staged_torrent
from tests.services.integrations.conftest import HttpStub

_RELEASE = {
    "title": "Example Movie 2025 2160p CAM-GRP",
    "size": 1000,
    "seeders": 1,
    "indexer": "Indexer",
    "downloadUrl": "https://indexer.example/download/1",
}
_FORM = {
    "media_type": "movie",
    "title": _RELEASE["title"],
    "size": "1000",
    "seeders": "1",
    "indexer": "Indexer",
    "download_url": _RELEASE["downloadUrl"],
}


@pytest.fixture
async def client(db):
    app = FastAPI()
    app.include_router(manual_search.router)
    app.dependency_overrides[get_db] = lambda: db
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as test_client:
        yield test_client


@pytest.fixture
def prowlarr(monkeypatch):
    stub = HttpStub()
    stub_client = httpx.AsyncClient(transport=httpx.MockTransport(stub.handle))
    monkeypatch.setattr(prowlarr_module, "get_shared_client", AsyncMock(return_value=stub_client))
    settings = Settings(prowlarr_url="http://prowlarr.test", secret_key="test")
    monkeypatch.setattr(prowlarr_module, "get_settings", lambda: settings)
    return stub


@pytest.fixture
def qbit(monkeypatch):
    service = AsyncMock()
    # qBittorrent's acknowledgement for a URL add, which is not a hash.
    service.add_torrent.return_value = "Ok."
    monkeypatch.setattr(
        manual_search_service, "QbittorrentService", MagicMock(return_value=service)
    )
    return service


async def test_results_include_releases_that_fail_the_rules(db, client, prowlarr):
    await make_rule(db)
    prowlarr.reply(httpx.Response(200, json=[_RELEASE]))

    response = await client.get(
        "/manual-search/results", params={"query": " Example Movie ", "media_type": "movie"}
    )

    assert response.status_code == 200
    [release] = response.json()["releases"]
    assert release["passed"] is False
    assert dict(prowlarr.requests[0].url.params) == {
        "type": "search",
        "query": "Example Movie",
        "categories": "2000",
    }


async def test_prowlarr_failure_is_an_error_not_an_empty_result(client, prowlarr):
    prowlarr.reply(httpx.Response(500))

    response = await client.get(
        "/manual-search/results", params={"query": "Example", "media_type": "tv"}
    )

    assert response.status_code == 502
    assert "500" in response.json()["detail"]


async def test_download_needs_confirmation_then_tracks_one_row_without_a_request(db, client, qbit):
    await make_rule(db)
    await db.commit()

    refused = await client.post("/manual-search/download", data=_FORM)

    assert refused.status_code == 409
    assert {w["code"] for w in refused.json()["detail"]["warnings"]} == {"rules", "seeders"}
    qbit.add_torrent.assert_not_awaited()

    confirmed = _FORM | {"confirm_rules": "true", "confirm_seeders": "true"}
    for _ in range(2):
        response = await client.post("/manual-search/download", data=confirmed)
        assert response.status_code == 200

    [tracked] = (await db.execute(select(StagedTorrent))).scalars().all()
    assert (tracked.request_id, tracked.status, tracked.info_hash) == (None, "approved", None)
    assert tracked.rules_override and tracked.seeders_override
    assert (await db.execute(select(Request))).first() is None


async def test_download_already_owned_by_a_request_adds_no_second_row(db, client, qbit):
    request = await make_request(db)
    owned = await make_staged_torrent(db, request, status="approved", info_hash="a" * 40)
    await db.commit()
    qbit.add_torrent.return_value = "a" * 40

    response = await client.post(
        "/manual-search/download", data=_FORM | {"seeders": "50", "title": "Other title"}
    )

    assert response.status_code == 200
    assert (await db.execute(select(StagedTorrent.id))).scalars().all() == [owned.id]

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from app.siftarr.models import ActivityLog
from app.siftarr.services.integrations.overseerr_service import OverseerrService
from app.siftarr.services.lifecycle.overseerr_sync_service import (
    approve_overseerr_request_best_effort,
)
from tests.factories import make_request

POLL_REASONS = ["qbit_present_evidence", "qbit_completion_evidence"] * 3


@pytest.fixture
def seerr():
    with (
        patch.object(OverseerrService, "get_request", AsyncMock(return_value={"status": 2})) as get,
        patch.object(OverseerrService, "approve_request", AsyncMock(return_value=False)) as post,
    ):
        yield get, post


async def _approve(db, request, *reasons):
    return [
        await approve_overseerr_request_best_effort(db, request, reason=reason)
        for reason in reasons
    ]


async def _rows(db):
    return (await db.execute(select(ActivityLog))).scalars().all()


@pytest.mark.parametrize("status", [2, 5])
async def test_polling_a_settled_request_makes_no_post_and_no_rows(db, seerr, status):
    get, post = seerr
    get.return_value = {"status": status}
    request = await make_request(db, overseerr_request_id=7)

    await _approve(db, request, *POLL_REASONS)

    post.assert_not_awaited()
    assert get.await_count == 1
    assert await _rows(db) == []


@pytest.mark.parametrize("current", [{"status": 1}, None])
async def test_repeated_failure_writes_one_row_and_backs_off(db, seerr, current):
    get, post = seerr
    get.return_value = current
    request = await make_request(db, overseerr_request_id=7)

    await _approve(db, request, *POLL_REASONS)

    assert get.await_count == 1
    assert post.await_count <= 1
    assert len(await _rows(db)) == 1


@pytest.mark.parametrize("current", [{"status": 1}, {"status": 2}])
async def test_user_approval_bypasses_memo_and_backoff(db, seerr, current):
    get, post = seerr
    get.return_value = current
    request = await make_request(db, overseerr_request_id=7)
    await _approve(db, request, "qbit_present_evidence")

    get.return_value = {"status": 1}
    post.return_value = True

    assert await _approve(db, request, "staged_approval_qbit_sent") == [True]
    assert post.await_args.args == (7,)

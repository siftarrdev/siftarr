"""Grouping of live qBittorrent torrents by owning Siftarr request."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.siftarr.models.request import MediaType, RequestStatus
from app.siftarr.routers import dashboard
from app.siftarr.services.dashboard.torrent_grouping import (
    build_request_title_index,
    group_matched_torrents,
    match_qbit_torrents,
    serialize_qbit_download,
)


def _managed(request_id, *, torrent_id=1, info_hash="hash", title="Managed"):
    return SimpleNamespace(
        id=torrent_id,
        request_id=request_id,
        status="approved",
        info_hash=info_hash,
        title=title,
        move_status="pending",
        moved_path=None,
    )


def test_torrents_sharing_a_request_collapse_into_one_group():
    managed = _managed(42)
    matched = [
        {"hash": "a", "name": "A", "dlspeed": 10, "size": 100, "managed_torrent": managed},
        {"hash": "b", "name": "B", "dlspeed": 5, "size": 50, "managed_torrent": managed},
    ]

    groups = group_matched_torrents(matched, {42: ("Show", MediaType.TV)})

    assert len(groups) == 1
    assert groups[0]["count"] == 2
    assert groups[0]["media_type"] == "tv"
    assert groups[0]["totals"]["dlspeed"] == 15
    assert groups[0]["totals"]["size"] == 150


def test_unmanaged_torrents_group_last():
    groups = group_matched_torrents(
        [
            {"hash": "u", "name": "Manual", "managed_torrent": None},
            {"hash": "z", "name": "Z", "managed_torrent": _managed(2)},
            {"hash": "a", "name": "A", "managed_torrent": _managed(1, torrent_id=2)},
            {"hash": "n", "name": "NoRequest", "managed_torrent": _managed(None, torrent_id=3)},
        ],
        {1: ("apple", MediaType.MOVIE), 2: ("Banana", MediaType.TV)},
    )

    assert [group["title"] for group in groups] == ["apple", "Banana", "Unmanaged"]
    assert groups[-1]["unmanaged"] is True
    assert groups[-1]["request_id"] is None
    assert groups[-1]["count"] == 2


def test_groups_and_torrents_sort_by_added_on_newest_first_including_unmanaged():
    groups = group_matched_torrents(
        [
            {"hash": "old", "name": "Old", "added_on": 10, "managed_torrent": _managed(1)},
            {"hash": "new", "name": "New", "added_on": 30, "managed_torrent": _managed(1)},
            {"hash": "manual", "name": "Manual", "added_on": 40, "managed_torrent": None},
            {"hash": "middle", "name": "Middle", "added_on": 20, "managed_torrent": _managed(2)},
        ],
        {1: ("First request", MediaType.TV), 2: ("Second request", MediaType.MOVIE)},
    )

    assert [group["title"] for group in groups] == ["Unmanaged", "First request", "Second request"]
    assert [row["hash"] for row in groups[1]["torrents"]] == ["new", "old"]


def test_serialized_qbit_download_includes_added_on():
    assert serialize_qbit_download({"hash": "abc", "added_on": 123})["added_on"] == 123


def test_totals_treat_missing_and_none_values_as_zero():
    groups = group_matched_torrents(
        [
            {"hash": "a", "name": "A", "dlspeed": None, "managed_torrent": None},
            {"hash": "b", "name": "B", "uploaded": 7, "managed_torrent": None},
        ],
        {},
    )

    assert groups[0]["totals"] == {
        "dlspeed": 0,
        "upspeed": 0,
        "downloaded": 0,
        "uploaded": 7,
        "size": 0,
    }


def _db(managed, request_status, request_row):
    db = MagicMock()
    db.execute = AsyncMock(
        side_effect=[
            MagicMock(
                scalars=MagicMock(return_value=MagicMock(all=MagicMock(return_value=[managed])))
            ),
            MagicMock(all=MagicMock(return_value=[(managed.request_id, request_status)])),
            MagicMock(all=MagicMock(return_value=[request_row])),
        ]
    )
    return db


def _patch_settings(monkeypatch, qbit_service, *, url="http://qb"):
    monkeypatch.setattr(dashboard, "get_settings", lambda: SimpleNamespace(qbittorrent_url=url))
    monkeypatch.setattr(dashboard, "QbittorrentService", lambda settings: qbit_service)


@pytest.mark.asyncio
async def test_completed_endpoint_groups_terminal_request_torrents(monkeypatch):
    managed = _managed(42, info_hash="abc123", title="Managed Release")
    _patch_settings(
        monkeypatch,
        SimpleNamespace(
            get_completed_torrents_or_raise=AsyncMock(
                return_value=[
                    {"hash": "abc123", "name": "Managed Release", "progress": 1.0, "uploaded": 3}
                ]
            )
        ),
    )

    payload = await dashboard.qbit_completed_torrents_api(
        db=_db(managed, RequestStatus.COMPLETED, (42, "Managed Show", MediaType.TV))
    )

    assert payload["qbit_unavailable"] is False
    group = payload["groups"][0]
    assert group["request_id"] == 42
    assert group["title"] == "Managed Show"
    assert group["totals"]["uploaded"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("endpoint", "qbit", "url"),
    [
        pytest.param(
            "qbit_completed_torrents_api",
            SimpleNamespace(
                get_completed_torrents_or_raise=AsyncMock(side_effect=RuntimeError("boom"))
            ),
            "http://qb",
            id="completed-qbit-error",
        ),
        pytest.param(
            "qbit_downloads_api",
            SimpleNamespace(get_unfinished_torrents_or_raise=AsyncMock(side_effect=RuntimeError())),
            "http://qb",
            id="downloads-qbit-error",
        ),
        pytest.param(
            "qbit_completed_torrents_api", SimpleNamespace(), None, id="completed-not-configured"
        ),
    ],
)
async def test_endpoints_report_qbit_unavailable(monkeypatch, endpoint, qbit, url):
    _patch_settings(monkeypatch, qbit, url=url)

    payload = await getattr(dashboard, endpoint)(db=MagicMock())

    assert payload == {"groups": [], "qbit_unavailable": True}


def _staged(request_id, *, torrent_id=9, info_hash=None, title="Staged", status="staged"):
    return SimpleNamespace(
        id=torrent_id,
        request_id=request_id,
        status=status,
        info_hash=info_hash,
        title=title,
        move_status="pending",
        moved_path=None,
    )


def test_title_index_ignores_ambiguous_and_tiny_titles():
    index = build_request_title_index(
        {
            1: ("The Expanse", MediaType.TV),
            2: ("the.expanse", MediaType.TV),
            3: ("X", MediaType.MOVIE),
            4: ("Severance", MediaType.TV),
        }
    )

    assert index == {"the expanse": None, "severance": 4}


def test_torrent_matched_only_by_parsed_title_groups_without_managed_actions():
    matched = match_qbit_torrents(
        [{"hash": "zz", "name": "Severance.S02E03.1080p.WEB-DL.x265"}],
        [],
        title_index={"severance": 4},
    )

    assert matched[0]["managed_torrent"] is None
    assert matched[0]["match_type"] == "title"
    assert matched[0]["matched_request_id"] == 4

    groups = group_matched_torrents(matched, {4: ("Severance", MediaType.TV)})

    assert groups[0]["title"] == "Severance"
    assert groups[0]["match"] == "title"
    assert groups[0]["torrents"][0]["managed"] is None
    assert groups[0]["torrents"][0]["match"] == "title"


def test_ambiguous_parsed_title_stays_unmanaged():
    matched = match_qbit_torrents(
        [{"hash": "zz", "name": "The.Expanse.S01.1080p.BluRay"}],
        [],
        title_index={"the expanse": None},
    )

    groups = group_matched_torrents(matched, {})

    assert matched[0]["match_type"] is None
    assert groups[0]["title"] == "Unmanaged"
    assert groups[0]["match"] is None


def test_hash_and_name_matches_win_over_lower_confidence_tiers():
    approved_hash = _managed(1, torrent_id=1, info_hash="AAA", title="Irrelevant")
    approved_name = _managed(2, torrent_id=2, info_hash=None, title="Severance S02E03 1080p")
    other_staged = _staged(3, torrent_id=3, info_hash="CCC", title="Discarded Release")

    matched = match_qbit_torrents(
        [
            {"hash": "aaa", "name": "Severance.S02E03.1080p"},
            {"hash": "nohash", "name": "Severance.S02E03.1080p"},
            {"hash": "ccc", "name": "Whatever"},
        ],
        [approved_hash, approved_name],
        fallback_torrents=[other_staged],
        title_index={"severance": 4},
    )

    assert [row["match_type"] for row in matched] == ["hash", "name", "staged"]
    assert [row["matched_request_id"] for row in matched] == [1, 2, 3]
    assert matched[2]["managed_torrent"] is other_staged


@pytest.mark.parametrize(
    ("tiers", "expected"),
    [
        pytest.param(["hash", "title", "name"], "title", id="weakest-known-tier"),
        # Unknown tiers once mapped to index -1 and won max() as the strongest match.
        pytest.param(["hash", "speculative"], "speculative", id="unknown-tier-is-weakest"),
    ],
)
def test_group_match_tier_reports_weakest_tier_present(tiers, expected):
    """A group is only as trustworthy as its least-confident member."""
    matched = [
        {"hash": str(i), "name": str(i), "match_type": tier, "matched_request_id": 1}
        for i, tier in enumerate(tiers)
    ]

    groups = group_matched_torrents(matched, {1: ("Show", MediaType.TV)})

    assert groups[0]["match"] == expected


@pytest.mark.parametrize(
    ("request_title", "torrent_name"),
    [
        ("Minions & Monsters", "Minions.and.Monsters.2026.1080p"),
        ("Minions and Monsters", "Minions.&.Monsters.2026.1080p"),
        ("Minions & Monsters", "Minions.Monsters.2026.1080p"),
    ],
)
def test_title_match_treats_ampersand_as_and(request_title, torrent_name):
    matched = match_qbit_torrents(
        [{"hash": "zz", "name": torrent_name}],
        [],
        title_index=build_request_title_index({4: (request_title, MediaType.MOVIE)}),
    )

    assert matched[0]["matched_request_id"] == 4


def test_title_match_ignores_ampersand_names_owned_by_two_requests():
    index = build_request_title_index(
        {
            1: ("Minions & Monsters", MediaType.MOVIE),
            2: ("Minions and Monsters", MediaType.MOVIE),
        }
    )

    matched = match_qbit_torrents(
        [{"hash": "zz", "name": "Minions.&.Monsters.2026.1080p"}], [], title_index=index
    )

    assert matched[0]["matched_request_id"] is None

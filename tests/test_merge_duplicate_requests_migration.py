"""The data migration that merges duplicate requests for the same movie or show."""

from datetime import datetime

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.siftarr.models import Release, ReleaseDisposition, StagedTorrent
from app.siftarr.models.episode import Episode
from app.siftarr.models.request import MediaType, Request, RequestStatus
from app.siftarr.models.request_overseerr_link import RequestOverseerrLink
from app.siftarr.models.season import Season

S = RequestStatus


@pytest.fixture
def migrate(tmp_path):
    """Return the engine of a database one revision before the merge, and the upgrade."""
    url = f"sqlite:///{tmp_path / 'merge.db'}"
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "a5b6c7d8e9f0")
    engine = create_engine(url)
    with engine.begin() as connection:
        # The first migration builds a fresh database from the current models.
        connection.execute(text("DROP INDEX uq_requests_media"))
    yield engine, lambda: command.upgrade(config, "b6c7d8e9f0a1")
    engine.dispose()


def _request(name, tmdb_id, status, *, media_type=MediaType.TV, seerr_id=None, seasons=None):
    request = Request(
        external_id=name, title=name, media_type=media_type, tmdb_id=tmdb_id, status=status
    )
    if seerr_id is not None:
        request.overseerr_request_id = seerr_id
        request.overseerr_links = [RequestOverseerrLink(overseerr_request_id=seerr_id)]
    for number, statuses in (seasons or {}).items():
        season = Season(season_number=number, status=S.PENDING)
        season.episodes = [
            Episode(episode_number=episode, status=episode_status)
            for episode, episode_status in enumerate(statuses, start=1)
        ]
        request.seasons.append(season)
    return request


def _staged(request, title, status="staged"):
    return StagedTorrent(
        request_id=request.id,
        torrent_path=f"/staging/{title}.torrent",
        json_path=f"/staging/{title}.json",
        original_filename=title,
        title=title,
        size=1,
        indexer="Indexer",
        score=1,
        status=status,
    )


def _rejection(request, key, *, expires_at=None):
    return ReleaseDisposition(request_id=request.id, release_key=key, expires_at=expires_at)


def test_merge_keeps_the_linked_row_and_moves_all_work_to_it(migrate):
    engine, upgrade = migrate
    with Session(engine) as db:
        old = _request(
            "old", 1, S.PENDING, seasons={1: [S.COMPLETED, S.STAGED], 2: [S.PENDING], 3: [S.STAGED]}
        )
        new = _request(
            "new",
            1,
            S.PENDING,
            seerr_id=10,
            seasons={1: [S.COMPLETED, S.PENDING], 2: [S.COMPLETED]},
        )
        # A movie and a show can share a TMDB number.
        movie = _request("movie", 1, S.PENDING, media_type=MediaType.MOVIE)
        db.add_all([old, new, movie])
        db.flush()
        db.add_all(
            [
                _staged(old, "staged"),
                _staged(old, "downloading", "approved"),
                _staged(new, "other"),
                _rejection(old, "both"),
                _rejection(new, "both", expires_at=datetime(2030, 1, 1)),
                _rejection(old, "old-only"),
                Release(
                    request_id=old.id,
                    title="release",
                    size=1,
                    seeders=1,
                    leechers=1,
                    download_url="https://indexer.example/1",
                    indexer="Indexer",
                ),
            ]
        )
        db.commit()
        old_id, new_id, movie_id = old.id, new.id, movie.id

    upgrade()

    with Session(engine) as db:
        assert {request.id for request in db.query(Request)} == {new_id, movie_id}
        kept = db.get_one(Request, new_id)
        assert {t.title for t in db.query(StagedTorrent).filter_by(request_id=new_id)} == {
            "staged",
            "downloading",
            "other",
        }
        assert [release.title for release in kept.releases] == ["release"]
        rejections = {r.release_key: r.expires_at for r in db.query(ReleaseDisposition)}
        assert rejections == {"both": None, "old-only": None}
        tree = {
            season.season_number: [
                episode.status
                for episode in sorted(season.episodes, key=lambda e: e.episode_number)
            ]
            for season in kept.seasons
        }
        assert tree == {1: [S.COMPLETED, S.STAGED], 2: [S.COMPLETED], 3: [S.STAGED]}
        assert db.query(Episode).count() == 4
        assert old_id not in {season.request_id for season in db.query(Season)}


def test_merge_keeps_an_active_row_over_a_denied_one_and_every_seerr_link(migrate):
    engine, upgrade = migrate
    with Session(engine) as db:
        active = _request("active", 1, S.PENDING, seasons={1: [S.PENDING]})
        denied = _request("denied", 1, S.DENIED, seerr_id=10, seasons={1: [S.DENIED, S.DENIED]})
        linked = _request("linked", 1, S.DENIED, seerr_id=11)
        db.add_all([active, denied, linked])
        db.commit()
        active_id = active.id

    upgrade()

    with Session(engine) as db:
        (kept,) = db.query(Request).all()
        assert (kept.id, kept.status) == (active_id, S.PENDING)
        assert kept.overseerr_request_id in (10, 11)
        assert {link.overseerr_request_id for link in kept.overseerr_links} == {10, 11}
        assert [episode.status for episode in db.query(Episode)] == [S.PENDING]


def test_second_row_for_the_same_media_is_refused_after_the_merge(migrate):
    engine, upgrade = migrate
    upgrade()
    with Session(engine) as db:
        db.add_all([_request("a", 1, S.PENDING), _request("b", 1, S.DENIED)])
        with pytest.raises(IntegrityError):
            db.commit()

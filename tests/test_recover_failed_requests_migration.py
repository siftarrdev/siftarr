"""The data migration that puts FAILED rows back in the retry queue."""

from datetime import UTC, datetime, timedelta

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.siftarr.models.episode import Episode
from app.siftarr.models.request import MediaType, Request, RequestStatus
from app.siftarr.models.season import Season

S = RequestStatus


def _request(name, status, media_type=MediaType.MOVIE, episode_statuses=()):
    request = Request(
        external_id=name, title=name, media_type=media_type, status=status, retry_count=3
    )
    if episode_statuses:
        season_status = S.FAILED if status == S.FAILED else status
        season = Season(season_number=1, status=season_status)
        season.episodes = [
            Episode(episode_number=number, status=episode_status)
            for number, episode_status in enumerate(episode_statuses, start=1)
        ]
        request.seasons = [season]
    return request


def test_failed_rows_return_to_the_retry_queue(tmp_path):
    url = f"sqlite:///{tmp_path / 'recover.db'}"
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "e3f4a5b6c7d8")

    engine = create_engine(url)
    with Session(engine) as db:
        db.add_all(
            [
                _request("movie", S.FAILED),
                _request("show", S.FAILED, MediaType.TV, [S.FAILED, S.FAILED]),
                _request(
                    "airing", S.UNRELEASED, MediaType.TV, [S.COMPLETED, S.FAILED, S.UNRELEASED]
                ),
                _request("denied", S.DENIED, MediaType.TV, [S.FAILED]),
                _request("done", S.COMPLETED),
            ]
        )
        db.commit()

    before = datetime.now(UTC).replace(tzinfo=None)
    command.upgrade(config, "head")

    with Session(engine) as db:
        rows = {request.title: request for request in db.query(Request)}
        for name in ("movie", "show", "airing"):
            request = rows[name]
            assert request.status == S.PENDING
            assert request.retry_count == 0
            assert request.next_retry_at is not None
            assert request.next_retry_at - before >= timedelta(days=1)
            assert request.next_retry_at - before < timedelta(days=1, minutes=1)

        def tree(name):
            (season,) = rows[name].seasons
            episodes = sorted(season.episodes, key=lambda episode: episode.episode_number)
            return season.status, [episode.status for episode in episodes]

        assert tree("show") == (S.PENDING, [S.PENDING, S.PENDING])
        assert tree("airing") == (S.PENDING, [S.COMPLETED, S.PENDING, S.UNRELEASED])
        assert tree("denied") == (S.DENIED, [S.FAILED])
        assert rows["denied"].next_retry_at is None
        assert (rows["done"].status, rows["done"].retry_count) == (S.COMPLETED, 3)
    engine.dispose()

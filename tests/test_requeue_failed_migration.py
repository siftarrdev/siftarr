"""The migration returns requests that ran out of retries to the queue."""

from datetime import date

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.siftarr.models import Base, Episode, Request, Season
from app.siftarr.models.request import MediaType, RequestStatus


def test_upgrade_requeues_failed_movies_and_episodes(tmp_path):
    url = f"sqlite:///{tmp_path / 'siftarr.db'}"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    failed, pending = RequestStatus.FAILED, RequestStatus.PENDING

    def request(name: str, media_type: MediaType, status: RequestStatus, **fields) -> Request:
        return Request(external_id=name, title=name, media_type=media_type, status=status, **fields)

    with Session(engine) as session:
        session.add_all(
            [
                request("movie", MediaType.MOVIE, failed, tmdb_id=1, retry_count=7),
                request("no-tmdb", MediaType.MOVIE, failed),
                request("denied", MediaType.MOVIE, RequestStatus.DENIED, tmdb_id=2),
            ]
        )
        for name, status in (("show", failed), ("denied-show", RequestStatus.DENIED)):
            show = request(name, MediaType.TV, status, tvdb_id=3)
            season = Season(season_number=1, status=failed)
            season.episodes = [Episode(episode_number=1, status=failed, air_date=date(2020, 1, 1))]
            show.seasons = [season]
            session.add(show)
        session.commit()

    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", url)
    command.stamp(config, "e3f4a5b6c7d8")
    command.upgrade(config, "a5b6c7d8e9f0")

    with Session(engine) as session:
        rows = {row.external_id: row for row in session.scalars(select(Request))}
        # The queue query must see the written times as due.
        due = set(
            session.scalars(
                select(Request.external_id).where(
                    Request.next_retry_at <= rows["movie"].next_retry_at
                )
            )
        )
        assert due == {"movie", "show"}
        assert (rows["movie"].status, rows["movie"].retry_count) == (pending, 0)
        assert rows["no-tmdb"].status == failed
        assert rows["denied"].status == RequestStatus.DENIED
        assert rows["show"].status == pending
        assert rows["show"].seasons[0].status == pending
        assert rows["show"].seasons[0].episodes[0].status == pending
        assert rows["denied-show"].seasons[0].episodes[0].status == failed
    engine.dispose()

"""Fixtures of the backup tests"""
import pytest
import sqlalchemy as sa

from app.backend.models import metadata


@pytest.fixture
def conn(tmp_path):
    """A connection with two schemas of the current models, for the carry-over of a restore: the main database is
    the outgoing (live) data, the attached database "incoming" the restored backup"""
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'live.db'}")
    with engine.connect() as connection:
        connection.exec_driver_sql(f"ATTACH DATABASE '{tmp_path / 'incoming.db'}' AS incoming")
        metadata.create_all(connection)
        attached = sa.MetaData()
        for table in metadata.sorted_tables:
            table.to_metadata(attached, schema="incoming")
        attached.create_all(connection)
        connection.commit()
        yield connection
    engine.dispose()


@pytest.fixture
def empty_live(tmp_path):
    """A connection whose main database (the outgoing, live data) holds no tables at all: MariaDB reinstalled after a
    lost datadir, the schema created and nothing else. The backup is attached as "incoming", complete"""
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'empty-live.db'}")
    with engine.connect() as connection:
        connection.exec_driver_sql(f"ATTACH DATABASE '{tmp_path / 'incoming.db'}' AS incoming")
        attached = sa.MetaData()
        for table in metadata.sorted_tables:
            table.to_metadata(attached, schema="incoming")
        attached.create_all(connection)
        connection.commit()
        yield connection
    engine.dispose()

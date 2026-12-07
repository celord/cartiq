import psycopg
import pytest
from testcontainers.community.postgres import PostgresContainer

from cartiq.migrations import migrate


@pytest.fixture(scope="session")
def database_url():
    with PostgresContainer("pgvector/pgvector:pg16-trixie", driver=None) as postgres:
        yield postgres.get_connection_url()


@pytest.fixture
def db(database_url):
    with psycopg.connect(database_url) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    migrate(database_url)
    return database_url

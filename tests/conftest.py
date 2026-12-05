"""Shared fixtures: a fresh PostgreSQL test database (built from migrations) and an API client using it."""
import os
import sys
from pathlib import Path

import pytest

TEST_DB = os.getenv("DATABASE_URL_TEST", "postgresql:///roboflow_test")
REDIS_TEST = os.getenv("REDIS_URL_TEST", "redis://localhost:6379/15")
os.environ["DATABASE_URL"] = TEST_DB            # before roboflow.api is imported anywhere
os.environ["REDIS_URL"] = REDIS_TEST

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import migrate  # noqa: E402


@pytest.fixture(scope="session")
def database():
    import redis
    redis.Redis.from_url(REDIS_TEST).flushdb()
    migrate.reset_database(TEST_DB)
    migrate.migrate(TEST_DB)
    return TEST_DB


@pytest.fixture(scope="module")
def api(database):
    from fastapi.testclient import TestClient

    from roboflow.api import app
    with TestClient(app) as c:                   # runs the lifespan: opens the connection pool
        yield c


@pytest.fixture(scope="module")
def fresh(database):
    """Each test module starts with no tasks and an empty queue."""
    import psycopg
    import redis
    with psycopg.connect(database) as con:
        con.execute("TRUNCATE tasks, robots RESTART IDENTITY CASCADE")
    redis.Redis.from_url(REDIS_TEST).flushdb()

"""100 concurrent task requests: all accepted, each stored and queued exactly once, retries deduplicated."""
import asyncio

import httpx
import psycopg
import pytest
import redis

from conftest import REDIS_TEST, TEST_DB
from roboflow.api import app


async def burst(payloads):
    async with app.router.lifespan_context(app):                       # opens the pool and the queue
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://roboflow") as c:
            responses = await asyncio.gather(*(c.post("/tasks", json=p) for p in payloads))
            queue = (await c.get("/queue")).json()
    return responses, queue


@pytest.fixture
def clean(database):
    """Each burst starts from an empty table and queue."""
    with psycopg.connect(TEST_DB) as con:
        con.execute("TRUNCATE tasks RESTART IDENTITY CASCADE")
    redis.Redis.from_url(REDIS_TEST).flushdb()


def test_100_concurrent_task_requests(clean):
    racks = ["B3", "C10", "E10", "F7", "H20", "K5"]
    payloads = [{"rack": racks[i % 6], "destination": f"P{i % 6 + 1}", "priority": i % 5 + 1} for i in range(100)]
    responses, queue = asyncio.run(burst(payloads))
    assert [r.status_code for r in responses] == [201] * 100
    assert len({r.json()["task_id"] for r in responses}) == 100
    assert queue["redis"] == {"ready": 100, "leased": 0} and queue["tasks"] == {"queued": 100}


def test_100_concurrent_retries_of_one_request_create_one_task(clean):
    same = {"rack": "B3", "destination": "P1", "request_id": "wms-burst-0001"}
    responses, queue = asyncio.run(burst([same] * 100))
    assert sorted(r.status_code for r in responses).count(201) == 1          # one created...
    assert len({r.json()["task_id"] for r in responses}) == 1                # ...99 got the same task back
    assert queue["redis"]["ready"] == 1 and queue["tasks"] == {"queued": 1}

"""Robots and the queue end to end: claim, complete, fail and retry, silent robots, Redis wiped."""
import time

import psycopg
import pytest
import redis
from fastapi.testclient import TestClient

from conftest import REDIS_TEST


@pytest.fixture(scope="module")
def fresh(database):
    with psycopg.connect(database) as con:
        con.execute("TRUNCATE tasks RESTART IDENTITY CASCADE")
    redis.Redis.from_url(REDIS_TEST).flushdb()


def task(api, rack="B3", destination="P1", priority=3):
    return api.post("/tasks", json={"rack": rack, "destination": destination, "priority": priority}).json()


def claim(api, robot, lease=30):
    return api.post(f"/robots/{robot}/claim", params={"lease_seconds": lease})


def test_robot_claims_most_urgent_and_completes_it(fresh, api):
    low = task(api, priority=4)
    urgent = task(api, rack="C10", destination="P2", priority=1)
    got = claim(api, "R1").json()
    assert (got["task_id"], got["status"], got["robot_id"], got["attempts"]) == (urgent["task_id"], "assigned", "R1", 1)
    done = api.post(f"/tasks/{urgent['task_id']}/complete", json={"robot_id": "R1"}).json()
    assert done["status"] == "completed" and [e["status"] for e in done["events"]] == ["queued", "assigned", "completed"]
    assert claim(api, "R2").json()["task_id"] == low["task_id"]
    assert claim(api, "R3").status_code == 204                      # nothing left
    assert api.get("/queue").json()["redis"] == {"ready": 0, "leased": 1}


def test_only_the_robot_holding_a_task_can_finish_it(fresh, api):
    t = task(api)
    claim(api, "R4")
    assert api.post(f"/tasks/{t['task_id']}/complete", json={"robot_id": "R9"}).status_code == 409
    assert api.post(f"/tasks/{t['task_id']}/complete", json={"robot_id": "R4"}).status_code == 200
    assert api.post(f"/tasks/{t['task_id']}/complete", json={"robot_id": "R4"}).status_code == 409   # already done


def test_cancelled_tasks_are_never_handed_out(fresh, api):
    t = task(api, priority=1)
    api.post(f"/tasks/{t['task_id']}/cancel")
    assert claim(api, "R5").status_code == 204


def test_failed_task_is_retried_then_given_up_after_three_attempts(fresh, api):
    t = task(api, priority=2)
    for attempt, robot in enumerate(["R1", "R2", "R3"], start=1):
        got = claim(api, robot).json()
        assert (got["task_id"], got["attempts"]) == (t["task_id"], attempt)
        after = api.post(f"/tasks/{t['task_id']}/fail", json={"robot_id": robot, "reason": "aisle blocked"}).json()
    assert after["status"] == "failed" and after["attempts"] == 3
    assert after["events"][-1]["detail"].startswith("gave up after 3 attempts")
    assert [e["status"] for e in after["events"]].count("queued") == 3      # first queued + 2 retries


def test_task_of_a_robot_that_goes_silent_is_picked_up_again(fresh, api):
    t = task(api, priority=1)
    assert claim(api, "R7", lease=0.05).json()["task_id"] == t["task_id"]
    time.sleep(0.1)                                                 # R7 never reports back
    r = api.post("/maintenance/requeue-expired").json()
    assert r == {"requeued": 1, "task_ids": [t["task_id"]]}
    again = claim(api, "R8").json()
    assert (again["task_id"], again["robot_id"], again["attempts"]) == (t["task_id"], "R8", 2)
    assert api.post(f"/tasks/{t['task_id']}/complete", json={"robot_id": "R7"}).status_code == 409   # too late


def test_queue_is_rebuilt_from_postgres_if_redis_is_wiped(fresh, api):
    ids = {task(api, rack="F7", destination="P5")["task_id"], task(api, rack="F8", destination="P5")["task_id"]}
    redis.Redis.from_url(REDIS_TEST).delete("roboflow:ready")
    assert claim(api, "R1").status_code == 204                      # Redis lost the queue...

    from roboflow.api import app
    with TestClient(app) as restarted:                              # ...a restart rebuilds it from PostgreSQL
        got = {claim(restarted, "R1").json()["task_id"], claim(restarted, "R2").json()["task_id"]}
    assert got == ids

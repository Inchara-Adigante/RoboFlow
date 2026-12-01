"""Service wiring: readiness probes and the automatic lease sweeper."""
import time

import psycopg
from psycopg.rows import dict_row

from roboflow import store
from roboflow.queue import TaskQueue


def test_ready_when_postgres_and_redis_answer(fresh, api):
    assert api.get("/ready").json() == {"status": "ready", "postgres": "ok", "redis": "ok"}


def test_not_ready_names_the_failing_dependency(fresh, api):
    from roboflow.api import app
    real = app.state.queue
    app.state.queue = TaskQueue.from_url("redis://localhost:1/0")       # nothing listens there
    try:
        r = api.get("/ready")
        assert r.status_code == 503
        assert r.json()["postgres"] == "ok" and r.json()["redis"].startswith("down")
    finally:
        app.state.queue = real


def test_tasks_are_still_accepted_while_redis_is_down_and_queued_after(fresh, api, database):
    from roboflow.api import app
    real = app.state.queue
    app.state.queue = TaskQueue.from_url("redis://localhost:1/0")
    try:
        r = api.post("/tasks", json={"rack": "B3", "destination": "P1"})
        assert r.status_code == 201 and r.json()["status"] == "queued"   # saved in PostgreSQL
    finally:
        app.state.queue = real
    with psycopg.connect(database, row_factory=dict_row) as con:
        real.rebuild(store.waiting_tasks(con))                          # what startup does
    assert api.post("/robots/R1/claim").json()["task_id"] == r.json()["task_id"]


def test_sweeper_requeues_silent_robots_without_being_asked(fresh, api):
    import roboflow.api as api_module
    t = api.post("/tasks", json={"rack": "E10", "destination": "P2", "priority": 1}).json()
    assert api.post("/robots/R9/claim", params={"lease_seconds": 0.05}).json()["task_id"] == t["task_id"]
    time.sleep(0.1)
    api_module.sweep_expired(api_module.app)                            # one round of the background loop
    assert api.get(f"/tasks/{t['task_id']}").json()["status"] == "queued"

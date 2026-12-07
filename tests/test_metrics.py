"""Live monitoring: GET /metrics (Prometheus), GET /metrics/summary (the dashboard's data) and /dashboard."""
import re
import time

import pytest

from conftest import REDIS_TEST

LINE = re.compile(r'^[a-z_]+(\{([a-z_]+="[^"]*",?)+\})? -?[0-9.e+-]+(Inf)?$')


@pytest.fixture(autouse=True)
def empty(database):
    """Every test here starts with no tasks and an empty queue (metrics count everything in the database)."""
    import psycopg
    import redis
    with psycopg.connect(database) as con:
        con.execute("TRUNCATE tasks RESTART IDENTITY CASCADE")
    redis.Redis.from_url(REDIS_TEST).flushdb()


def task(api, rack="B3", destination="P1"):
    return api.post("/tasks", json={"rack": rack, "destination": destination}).json()


def scrape(api) -> dict[str, float]:
    r = api.get("/metrics")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    values = {}
    for line in r.text.splitlines():
        if line.startswith("#") or not line:
            continue
        assert LINE.match(line), line                   # valid Prometheus text format
        name, value = line.rsplit(" ", 1)
        values[name] = float(value)
    return values


def test_metrics_follow_tasks_through_the_queue(api):
    a, b, c = task(api), task(api, "C10", "P2"), task(api, "E3", "P3")
    first = api.post("/robots/R1/claim").json()
    api.post("/robots/R2/claim")
    api.post(f"/tasks/{first['task_id']}/complete", json={"robot_id": "R1"})
    m = scrape(api)
    assert m['roboflow_tasks{status="queued"}'] == 1
    assert m['roboflow_tasks{status="assigned"}'] == 1
    assert m['roboflow_tasks{status="completed"}'] == 1
    assert m['roboflow_task_events_total{status="queued"}'] == 3
    assert m['roboflow_task_events_total{status="assigned"}'] == 2
    assert m["roboflow_queue_ready"] == 1 and m["roboflow_queue_leased"] == 1
    assert m["roboflow_robots_working"] == 1                     # R2; R1 finished
    assert m['roboflow_queue_wait_seconds_count'] == 2 and m['roboflow_task_cycle_seconds_count'] == 1
    assert m['roboflow_http_requests_total{method="POST",route="/tasks",status="201"}'] >= 3
    assert m['roboflow_http_request_duration_seconds_count{route="/robots/{robot_id}/claim"}'] >= 2


def test_request_metrics_use_route_templates_not_raw_urls(api):
    for _ in range(3):
        api.get("/tasks/999999")
    api.get("/no-such-page-1")
    api.get("/no-such-page-2")
    m = scrape(api)
    assert m['roboflow_http_requests_total{method="GET",route="/tasks/{task_id}",status="404"}'] >= 3
    assert m['roboflow_http_requests_total{method="GET",route="unmatched",status="404"}'] >= 2
    assert not any("no-such-page" in k or "999999" in k for k in m)


def test_a_silent_robot_shows_up_until_the_sweeper_requeues_its_task(api):
    t = task(api, "B5", "P4")
    assert api.post("/robots/R7/claim", params={"lease_seconds": 0.2}).json()["task_id"] == t["task_id"]
    time.sleep(0.3)
    before = scrape(api)
    assert before["roboflow_leases_expired_not_swept"] == 1
    assert api.post("/maintenance/requeue-expired").json()["task_ids"] == [t["task_id"]]
    after = scrape(api)
    assert after["roboflow_leases_expired_not_swept"] == 0
    assert after["roboflow_sweep_requeued_total"] >= before["roboflow_sweep_requeued_total"] + 1
    s = api.get("/metrics/summary").json()
    assert s["recent"]["events"]["requeued_silent_robot"] == 1
    assert s["events"][0]["task_id"] == t["task_id"] and s["events"][0]["status"] == "queued"   # newest first


def test_summary_has_what_the_dashboard_shows(api):
    task(api, "C4", "P5")
    claimed = api.post("/robots/R3/claim").json()
    api.post(f"/tasks/{claimed['task_id']}/fail", json={"robot_id": "R3", "reason": "gripper jammed"})
    s = api.get("/metrics/summary", params={"window": 120}).json()
    assert set(s) == {"at", "tasks", "queue", "robots_working", "recent", "robot_call_p95_ms", "events"}
    assert set(s["tasks"]) == {"queued", "assigned", "in_progress", "completed", "failed", "cancelled"}
    assert s["recent"]["window_seconds"] == 120
    assert s["recent"]["events"]["requeued_after_failure"] >= 1
    assert s["robot_call_p95_ms"] is not None
    assert any(e["detail"] and "gripper jammed" in e["detail"] for e in s["events"])


def test_dashboard_page_is_served(api):
    r = api.get("/dashboard")
    assert r.status_code == 200 and "<title>RoboFlow Live</title>" in r.text and "/metrics/summary" in r.text

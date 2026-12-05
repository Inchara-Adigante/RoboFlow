"""GET /metrics: Prometheus text with request, task-outcome and requeue counters and live gauges."""
import re
import time

from test_robot_work import claim, task


def scrape(api) -> dict[str, float]:
    res = api.get("/metrics")
    assert res.status_code == 200 and res.headers["content-type"].startswith("text/plain")
    out = {}
    for line in res.text.splitlines():
        if line and not line.startswith("#"):
            name, value = line.rsplit(" ", 1)
            out[name] = float(value)
    return out


def value(m: dict, pattern: str) -> float:
    """Sum of every series matching the regex (e.g. one label value across routes)."""
    return sum(v for k, v in m.items() if re.fullmatch(pattern, k))


def test_gauges_show_tasks_queue_and_robots(fresh, api):
    task(api, priority=1), task(api, priority=2)
    claim(api, "R1")
    api.post("/robots/R1/heartbeat", json={"battery": 64.0})
    api.post("/robots/R2/offline", json={"reason": "test"})
    m = scrape(api)
    assert m['roboflow_tasks{status="queued"}'] == 1 and m['roboflow_tasks{status="assigned"}'] == 1
    assert m['roboflow_queue_depth{state="ready"}'] == 1 and m['roboflow_queue_depth{state="leased"}'] == 1
    assert m['roboflow_robots{status="active"}'] == 1 and m['roboflow_robots{status="offline"}'] == 1
    assert m['roboflow_robot_battery_percent{robot="R1"}'] == 64.0
    assert m['roboflow_robot_seconds_since_seen{robot="R1"}'] < 5


def test_counters_follow_task_outcomes_and_requeues(fresh, api):
    before = scrape(api)
    for _ in range(3):
        task(api, priority=1)                                       # ahead of anything left by other tests
    first = claim(api, "R3").json()["task_id"]
    assert api.post(f"/tasks/{first}/complete", json={"robot_id": "R3"}).status_code == 200
    second = claim(api, "R4").json()["task_id"]
    api.post(f"/tasks/{second}/fail", json={"robot_id": "R4", "reason": "jam"})
    claim(api, "R5", lease=0.05)                                    # gets it again (front of its priority)
    time.sleep(0.1)
    assert api.post("/maintenance/requeue-expired").json()["requeued"] == 1
    again = claim(api, "R6").json()                                # 3rd attempt at it, done this time
    assert again["task_id"] == second and again["attempts"] == 3
    api.post(f"/tasks/{second}/complete", json={"robot_id": "R6"})
    claim(api, "R7")                                                # a fresh task, then a breakdown
    assert api.post("/robots/R7/offline", json={}).json()["requeued"]
    after = scrape(api)

    def delta(name):
        return after.get(name, 0) - before.get(name, 0)

    assert delta('roboflow_tasks_finished_total{outcome="completed"}') == 2
    assert delta('roboflow_tasks_requeued_total{reason="robot_failed"}') == 1
    assert delta('roboflow_tasks_requeued_total{reason="lease_expired"}') == 1
    assert delta('roboflow_tasks_requeued_total{reason="robot_offline"}') == 1
    assert delta("roboflow_task_duration_seconds_count") == 2


def test_requests_are_counted_by_route_template_not_url(fresh, api):
    t = task(api)
    for _ in range(3):
        api.get(f"/tasks/{t['task_id']}")
    api.get("/tasks/999999")
    m = scrape(api)
    assert value(m, r'roboflow_http_requests_total\{method="GET",route="/tasks/\{task_id\}",status="200"\}') >= 3
    assert value(m, r'roboflow_http_requests_total\{method="GET",route="/tasks/\{task_id\}",status="404"\}') >= 1
    assert not any("/tasks/999999" in k for k in m)
    assert value(m, r'roboflow_http_request_duration_seconds_count\{route="/tasks/\{task_id\}"\}') >= 4


def test_stats_summarise_the_last_minutes(fresh, api):
    before = api.get("/stats").json()
    for _ in range(3):
        task(api, priority=1)
    for robot in ("R11", "R12"):
        got = claim(api, robot).json()
        api.post(f"/tasks/{got['task_id']}/complete", json={"robot_id": robot})
    api.post("/robots/R13/offline", json={})
    s = api.get("/stats").json()
    assert s["bucket_seconds"] == 5 and len(s["completed_per_bucket"]) == 24
    assert s["completed_per_bucket"][-1] - before["completed_per_bucket"][-1] >= 2 or \
        sum(s["completed_per_bucket"][-2:]) - sum(before["completed_per_bucket"][-2:]) >= 2   # bucket edge
    assert s["last_minute"]["completed"] - before["last_minute"]["completed"] == 2
    assert 0 <= s["task_seconds_last_5_min"]["p50"] <= s["task_seconds_last_5_min"]["p95"] < 5
    assert s["robots"]["offline"] >= 1 and s["robots"]["active"] >= 2
    assert s["queue"]["ready"] >= 1


def test_monitor_page_is_served(api):
    res = api.get("/monitor")
    assert res.status_code == 200 and "RoboFlow monitor" in res.text and 'fetch("stats")' in res.text

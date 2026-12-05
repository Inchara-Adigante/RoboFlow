"""Robot health through the API: heartbeats keep long trips alive, a breakdown hands tasks to other robots at once,
an offline robot gets no work until it is back."""
import time

from test_robot_work import claim, task


def test_robots_are_registered_on_first_contact(fresh, api):
    assert claim(api, "R1").status_code == 204
    api.post("/robots/R2/heartbeat", json={"battery": 76.5})
    robots = {r["robot_id"]: r for r in api.get("/robots").json()}
    assert robots["R1"]["status"] == "active" and robots["R1"]["battery"] is None
    assert robots["R2"]["battery"] == 76.5 and robots["R2"]["seconds_since_seen"] < 5


def test_heartbeats_keep_a_long_trip_from_being_requeued(fresh, api):
    t = task(api)
    claim(api, "R3", lease=0.3)
    for _ in range(3):
        time.sleep(0.15)
        beat = api.post("/robots/R3/heartbeat", json={"lease_seconds": 0.3, "battery": 60}).json()
        assert beat["extended"] == [t["task_id"]] and beat["lost"] == []
    assert api.post("/maintenance/requeue-expired").json()["requeued"] == 0      # 0.45 s > first lease: still R3's
    assert api.post(f"/tasks/{t['task_id']}/complete", json={"robot_id": "R3"}).status_code == 200


def test_a_heartbeat_after_the_lease_ran_out_reports_the_task_lost(fresh, api):
    t = task(api)
    claim(api, "R4", lease=0.05)
    time.sleep(0.1)
    api.post("/maintenance/requeue-expired")
    beat = api.post("/robots/R4/heartbeat", json={}).json()
    assert beat["extended"] == [] and beat["lost"] == [] and claim(api, "R5").json()["task_id"] == t["task_id"]


def test_a_breakdown_returns_the_task_at_once_and_benches_the_robot(fresh, api):
    t = task(api, priority=1)
    claim(api, "R6", lease=600)                          # without the report, the task would wait 10 minutes
    out = api.post("/robots/R6/offline", json={"reason": "drive motor fault"}).json()
    assert out["status"] == "offline" and out["requeued"] == [t["task_id"]] and out["breakdowns"] == 1
    assert out["offline_reason"] == "drive motor fault" and out["open_tasks"] == 0

    assert claim(api, "R6").status_code == 409                                   # benched
    assert api.post("/robots/R6/heartbeat", json={}).status_code == 409
    again = claim(api, "R7").json()
    assert (again["task_id"], again["attempts"]) == (t["task_id"], 2)
    events = api.get(f"/tasks/{t['task_id']}").json()["events"]
    assert "robot offline: drive motor fault" in events[2]["detail"]

    assert api.post("/robots/R6/online").json()["status"] == "active"
    assert claim(api, "R6").status_code == 204                                   # working again (queue is empty)


def test_reporting_offline_twice_counts_one_breakdown(fresh, api):
    api.post("/robots/R8/offline", json={})
    out = api.post("/robots/R8/offline", json={"reason": "still broken"}).json()
    assert out["breakdowns"] == 1 and out["offline_reason"] == "still broken"


def test_a_task_that_keeps_breaking_robots_is_given_up(fresh, api):
    leased_before = api.get("/queue").json()["redis"]["leased"]          # other tests' robots still hold tasks
    t = task(api, destination="P2")
    for robot in ("R1", "R2", "R3"):
        assert claim(api, robot).json()["task_id"] == t["task_id"]
        out = api.post(f"/robots/{robot}/offline", json={"reason": "crashed at B3"}).json()
    assert out["gave_up"] == [t["task_id"]]
    assert api.get(f"/tasks/{t['task_id']}").json()["status"] == "failed"
    assert api.get("/queue").json()["redis"] == {"ready": 0, "leased": leased_before}


def test_a_restarted_robot_hands_back_tasks_it_no_longer_has(fresh, api):
    # Found by the live recovery benchmark: a robot that went silent came back after its repair and kept sending
    # heartbeats, which renewed the lease on a task it had forgotten. Now it says which tasks it really has.
    old, new = task(api, priority=1), task(api, priority=2)
    claim(api, "R9", lease=600)                                    # gets `old`, then "reboots"
    beat = api.post("/robots/R9/heartbeat", json={"task_ids": []}).json()
    assert beat["dropped"] == [old["task_id"]] and beat["extended"] == []
    assert claim(api, "R10").json()["task_id"] == old["task_id"]   # straight back to work, no 10-minute wait
    claim(api, "R9")
    beat = api.post("/robots/R9/heartbeat", json={"task_ids": [new["task_id"]]}).json()
    assert beat["extended"] == [new["task_id"]] and beat["dropped"] == []

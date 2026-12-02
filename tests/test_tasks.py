"""Task API backed by PostgreSQL: create, read, list, cancel, idempotent retries."""
import psycopg
import pytest


def new_task(api, rack="B3", destination="P1", **extra):
    return api.post("/tasks", json={"rack": rack, "destination": destination, **extra})


def test_create_and_read_a_task(fresh, api):
    r = new_task(api, rack="b3", destination="p1", priority=2)
    assert r.status_code == 201
    t = r.json()
    assert (t["rack"], t["destination"], t["priority"], t["status"], t["attempts"]) == ("B3", "P1", 2, "queued", 0)
    assert t["estimated_moves"] > 0 and t["robot_id"] is None
    full = api.get(f"/tasks/{t['task_id']}").json()
    assert [e["status"] for e in full["events"]] == ["queued"]


def test_unknown_places_and_bad_priority(fresh, api):
    assert new_task(api, rack="ZZ99").status_code == 404
    assert new_task(api, destination="P9").status_code == 404
    assert new_task(api, priority=0).status_code == 422
    assert api.get("/tasks/999999").status_code == 404


def test_retry_with_the_same_request_id_creates_one_task(fresh, api):
    first = new_task(api, rack="E10", destination="P4", request_id="wms-order-5531-line-1")
    retry = new_task(api, rack="E10", destination="P4", request_id="wms-order-5531-line-1")
    assert (first.status_code, retry.status_code) == (201, 200)
    assert first.json()["task_id"] == retry.json()["task_id"]


def test_list_is_ordered_by_priority_then_age(fresh, api):
    urgent = new_task(api, rack="H20", destination="P2", priority=1).json()["task_id"]
    queued = api.get("/tasks", params={"status": "queued"}).json()
    assert queued[0]["task_id"] == urgent
    assert [t["priority"] for t in queued] == sorted(t["priority"] for t in queued)


def test_only_queued_tasks_can_be_cancelled(fresh, api, database):
    t = new_task(api, rack="K5", destination="P3").json()
    r = api.post(f"/tasks/{t['task_id']}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "cancelled" and r.json()["finished_at"]
    assert api.post(f"/tasks/{t['task_id']}/cancel").status_code == 409
    busy = new_task(api, rack="K6", destination="P3").json()
    with psycopg.connect(database) as con:
        con.execute("UPDATE tasks SET status = 'assigned', robot_id = 'R1' WHERE task_id = %s", (busy["task_id"],))
    assert api.post(f"/tasks/{busy['task_id']}/cancel").status_code == 409


def test_database_rejects_inconsistent_states(database):
    with psycopg.connect(database) as con, pytest.raises(psycopg.errors.CheckViolation):
        con.execute("INSERT INTO tasks (rack, destination, estimated_moves, status) VALUES ('B3', 'P1', 5, 'assigned')")


def test_task_estimate_uses_the_rack_not_a_charger_with_a_similar_name(fresh, api):
    from roboflow.api import warehouse
    from roboflow.pathfinding import astar
    t = new_task(api, rack="C10", destination="P1").json()
    expected = astar(warehouse, warehouse.pick_face("C10"), warehouse.packing["P1"]).moves
    assert t["estimated_moves"] == expected

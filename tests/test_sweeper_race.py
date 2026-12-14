"""The lease sweeper and a claim racing each other.

The sweeper returns a silent robot's task to the queue in two places: Redis (the queue) and PostgreSQL (the record).
If Redis goes first, another robot can claim the task in between: PostgreSQL still says "assigned", so the claim is
refused and the task is dropped from Redis, while PostgreSQL then marks it "queued". The task is stranded: queued in
the database, absent from the queue, until the API restarts. PostgreSQL must be updated first.
"""
import time

from test_robot_work import claim, task


def test_a_claim_during_the_sweep_does_not_strand_the_task(fresh, api):
    from roboflow.api import app, sweep_expired

    t = task(api, priority=1)
    assert claim(api, "R1", lease=0.05).json()["task_id"] == t["task_id"]
    time.sleep(0.1)                                         # R1 goes silent; its lease runs out

    import roboflow.store as store
    q, real_pg_update, raced = app.state.queue, store.return_to_queue, {}

    def claim_in_the_gap(con, ids, detail):
        # Another robot asks for work right in the middle of the sweep.
        raced["status"] = claim(api, "R2").status_code
        return real_pg_update(con, ids, detail)

    store.return_to_queue = claim_in_the_gap
    try:
        swept = sweep_expired(app)
    finally:
        store.return_to_queue = real_pg_update
    assert swept == [t["task_id"]] and "status" in raced

    # Whatever happened in the gap, the task must now be claimable exactly once, and the two stores must agree.
    got = claim(api, "R3") if raced["status"] == 204 else None
    holder = "R3" if got is not None else "R2"
    record = api.get(f"/tasks/{t['task_id']}").json()
    assert record["status"] == "assigned" and record["robot_id"] == holder
    assert q.owner(t["task_id"]) == holder
    assert claim(api, "R4").status_code == 204              # not handed out twice

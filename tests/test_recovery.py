"""Failure recovery: breakdowns, battery faults and blocked aisles never lose a task or do one twice."""
from pathlib import Path

import pytest

from roboflow.chaos import Chaos
from roboflow.fleet import Battery, Fleet, TaskAccountingError, random_tasks
from roboflow.grid import Warehouse

WH = Warehouse.from_file(Path(__file__).resolve().parents[1] / "layouts" / "warehouse_50x50.txt")


def fleet_with(tasks=20, robots=10, seed=1, **kw):
    f = Fleet(WH, robots=robots, **kw)
    for rack, station in random_tasks(WH, tasks, seed=seed):
        f.submit(rack, station)
    return f


def worker(f):
    """Step until some robot has a task, and return that robot."""
    step_until(f, lambda: any(r.task for r in f.robots))
    return next(r for r in f.robots if r.task)


def step_until(f, condition, limit=5_000):
    for _ in range(limit):
        if condition():
            return
        f.step()
    raise AssertionError("condition never met")


def test_a_broken_robots_task_is_finished_by_another_robot():
    f = fleet_with(tasks=1, robots=2)
    r1 = worker(f)
    step_until(f, lambda: r1.phase == "to_drop" and r1.pos != r1.task.pick)   # carrying the bin
    task = r1.task
    f.break_down(r1.robot_id, repair_ticks=10_000)
    assert r1.task is None and f.pending == [task] and task.picked is None      # back in the queue, from the rack
    f.run_until_done()
    assert f.finished == [task] and task.robot != r1.robot_id
    assert task.attempts == 2 and task.failures == ["breakdown"]
    assert f.recovery_ticks == [0]                                              # the other robot was free


def test_a_broken_robot_is_an_obstacle_until_repaired_then_works_again():
    f = fleet_with(tasks=60, robots=10, seed=2)
    step_until(f, lambda: f.t == 40)
    victim = next(r for r in f.robots if r.task)
    where = victim.pos
    f.break_down(victim.robot_id, repair_ticks=200)
    for _ in range(200):
        f.step()
        assert victim.pos == where                                               # doesn't move while broken
        assert sum(r.pos == where for r in f.robots) == 1                        # and nobody drives into it
    f.run_until_done()
    assert victim.phase in ("idle", "returning") and victim.fault is None
    assert any(t.robot == victim.robot_id and t.assigned > 240 for t in f.finished)  # back in service
    assert len(f.finished) == 60


def test_breaking_down_twice_is_harmless():
    f = fleet_with(tasks=3, robots=2)
    r = worker(f)
    f.break_down(r.robot_id)
    f.break_down(r.robot_id)
    assert len(f.failures) == 1
    f.run_until_done()
    assert len(f.finished) == 3


def test_robots_only_take_tasks_their_battery_can_finish():
    f = fleet_with(tasks=30, robots=4, seed=3, battery=Battery())
    lowest = 10**9
    while f.pending or any(r.task for r in f.robots):
        f.step()
        lowest = min(lowest, min(r.charge for r in f.robots))
    assert len(f.finished) == 30 and not f.failures                              # never had to give a task up
    assert lowest >= Battery().reserve
    assert all(r.charge <= Battery().capacity for r in f.robots)


def test_a_battery_fault_hands_the_task_back_and_the_robot_goes_to_charge():
    f = fleet_with(tasks=1, robots=2, battery=Battery())
    r1 = worker(f)
    step_until(f, lambda: r1.phase == "to_drop" and r1.pos != r1.task.pick)
    task = r1.task
    f.drain(r1.robot_id, r1.charge - 5)                                         # 5 moves left: can't deliver
    f.step()
    assert r1.task is None and r1.phase == "returning" and task.failures == ["low battery"]
    f.run_until_done()
    assert f.finished == [task] and task.robot != r1.robot_id


def test_an_empty_battery_strands_the_robot_like_a_breakdown():
    f = fleet_with(tasks=1, robots=2, battery=Battery())
    r1 = worker(f)
    step_until(f, lambda: r1.moves > 3)
    f.drain(r1.robot_id, r1.charge)
    f.step()
    assert r1.phase == "broken" and r1.fault == "battery empty"
    f.run_until_done()
    assert len(f.finished) == 1 and f.finished[0].robot != r1.robot_id


def test_a_robot_charges_at_home_before_working_again():
    b = Battery()
    f = fleet_with(tasks=0, robots=1, battery=b)
    r = f.robots[0]
    r.charge = 100.0
    f.submit("B3", "P1")
    for _ in range(5):
        f.step()
    assert r.task is None and r.charge == 100.0 + 5 * b.charge_per_tick          # charging, not working
    step_until(f, lambda: r.task is not None)
    assert r.charge >= b.resume_at


def test_a_blocked_pick_face_sends_the_robot_to_another_face():
    rack = next(rid for rid in sorted(WH.racks) if len(WH.pick_faces(rid)) == 2)
    f = Fleet(WH, robots=1)
    task = f.submit(rack, "P1")
    f.step()
    first, second = WH.pick_faces(rack)
    assert task.pick == first
    f.block(first)
    assert task.pick == second and f.robots[0].target == second
    f.run_until_done()
    assert f.finished == [task] and not task.failures


def test_a_task_whose_rack_is_cut_off_waits_until_the_box_is_cleared():
    rack = next(rid for rid in sorted(WH.racks) if len(WH.pick_faces(rid)) == 1)
    f = Fleet(WH, robots=1)
    task = f.submit(rack, "P1")
    face = WH.pick_faces(rack)[0]
    f.block(face)
    for _ in range(30):
        f.step()
    assert f.pending == [task] and f.robots[0].phase == "idle"
    f.unblock(face)
    f.run_until_done()
    assert f.finished == [task]


def test_a_box_dropped_on_booked_routes_makes_everyone_detour():
    f = fleet_with(tasks=40, robots=10, seed=5)
    step_until(f, lambda: f.t == 15)
    # The next free cell on some robot's booked route, a few ticks ahead.
    mover = next(r for r in f.robots if len(r.route) > f.t - r.route_start + 6)
    cell = mover.route[f.t - mover.route_start + 5]
    if any(r.pos == cell for r in f.robots) or WH.kind(cell) != ".":
        pytest.skip("picked cell isn't plain floor")
    f.block(cell)
    for _ in range(300):
        f.step()
        assert all(r.pos != cell for r in f.robots)
    f.unblock(cell)
    f.run_until_done()
    assert len(f.finished) == 40


def test_a_box_cant_be_dropped_on_a_robot():
    f = fleet_with(tasks=1, robots=1)
    r = worker(f)
    step_until(f, lambda: WH.kind(r.pos) == ".")                                 # out on the plain floor
    with pytest.raises(ValueError, match="standing"):
        f.block(r.pos)


def test_obstacles_stay_inside_their_own_simulation():
    f = Fleet(WH, robots=1)
    cell = next(c for c in WH.free_cells() if WH.kind(c) == "." and c not in {r.pos for r in f.robots})
    f.block(cell)
    assert cell in f.wh.obstacles and cell not in WH.obstacles


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_ten_robots_survive_every_kind_of_failure(seed):
    # Every tick: no collision, no task held twice, finished twice or lost (the fleet raises otherwise).
    f = fleet_with(tasks=150, robots=10, seed=seed, battery=Battery())
    chaos = Chaos(f, seed=seed, breakdown_every=80, battery_fault_every=120, block_every=60)
    chaos.run_until_done(max_ticks=40_000)
    assert len(f.finished) == 150 and len({t.task_id for t in f.finished}) == 150
    assert len(f.failures) > 30 and any(t.attempts > 1 for t in f.finished)
    kinds = {e["kind"] for e in f.failures}
    assert {"breakdown", "low battery"} <= kinds


def test_failure_runs_are_reproducible():
    def once():
        f = fleet_with(tasks=50, seed=4, battery=Battery())
        Chaos(f, seed=4, breakdown_every=60, battery_fault_every=90, block_every=50).run_until_done()
        s = f.stats()
        s.pop("plan_ms_p95")
        return s
    assert once() == once()


def test_the_task_check_would_catch_a_task_done_twice():
    f = fleet_with(tasks=2, robots=2)
    f.run_until_done()
    f.finished.append(f.finished[0])
    with pytest.raises(TaskAccountingError, match="finished twice"):
        f._check_tasks()


def test_the_task_check_would_catch_a_lost_task():
    f = fleet_with(tasks=3, robots=1)
    f.pending.pop()
    with pytest.raises(TaskAccountingError, match="went missing"):
        f._check_tasks()

"""Failure recovery in the fleet: blocked aisles, breakdowns and batteries. Every task is done exactly once and no
two robots ever meet (the simulation checks that every tick)."""
from pathlib import Path

import pytest

from roboflow.fleet import Fleet, random_tasks
from roboflow.grid import LayoutError, Warehouse

WH = Warehouse.from_file(Path(__file__).resolve().parents[1] / "layouts" / "warehouse_50x50.txt")


def busy_fleet(tasks=60, seed=3, **kw):
    f = Fleet(WH, robots=10, **kw)
    for rack, station in random_tasks(WH, tasks, seed=seed):
        f.submit(rack, station)
    return f


def done_once(f, n):
    ids = [t.task_id for t in f.finished]
    return len(ids) == n and len(set(ids)) == n and not f.pending


# ---------------------------------------------------------------- blocked aisles
def test_robots_route_around_an_aisle_blocked_under_their_feet():
    f = busy_fleet()
    for _ in range(15):
        f.step()
    # Block the next cell on the route of a robot that is driving right now.
    mover = next(r for r in f.robots if r.route_start + len(r.route) - 1 > f.t + 3)
    ahead = mover.route[f.t - mover.route_start + 2]
    f.block(ahead)
    visits = 0
    while f.pending or any(r.task for r in f.robots):
        f.step()
        visits += sum(r.pos == ahead for r in f.robots)
    assert visits == 0 and done_once(f, 60) and f.replans == 1


def test_blocking_a_pick_face_sends_robots_to_the_racks_other_side():
    f = busy_fleet(tasks=20)
    task = next(t for t in f.pending if len(WH.pick_faces(t.rack)) >= 2)
    faces = WH.pick_faces(task.rack)
    f.block(task.pick)
    assert task.pick == faces[1] and f.wh.pick_face(task.rack) == faces[1]
    f.run_until_done()
    assert done_once(f, 20)


def test_the_fleet_has_its_own_map_and_unblocking_restores_short_routes():
    f = busy_fleet(tasks=10)
    cell = next(c for c in WH.free_cells() if WH.kind(c) == "." and all(r.pos != c for r in f.robots)
                and all(t.pick != c for t in f.pending))
    f.block(cell)
    assert cell in f.wh.obstacles and cell not in WH.obstacles
    f.unblock(cell)
    assert not f.wh.obstacles and f.replans == 2
    f.run_until_done()
    assert done_once(f, 10)


def test_cells_that_cannot_be_blocked():
    f = busy_fleet(tasks=5)
    with pytest.raises(ValueError, match="standing"):
        f.block(f.robots[0].pos)
    with pytest.raises(LayoutError):
        f.block(next(iter(WH.packing.values())))


# ---------------------------------------------------------------- breakdowns
def test_a_broken_robots_task_is_finished_by_another_robot():
    f = busy_fleet(tasks=30)
    while not any(r.phase == "to_drop" for r in f.robots):        # wait until someone carries a bin
        f.step()
    victim = next(r for r in f.robots if r.phase == "to_drop")
    spot = victim.pos
    task = f.break_down(victim.robot_id, repair_ticks=80)
    assert task is f.pending[0] and task.attempts == 1 and "carrying the bin" in task.history[0]
    for _ in range(79):
        f.step()
        assert victim.pos == spot and victim.phase == "broken"             # stays put until repaired
        assert all(r.pos != spot for r in f.robots if r is not victim)    # everyone else goes around
    f.run_until_done()
    assert done_once(f, 30)
    assert task.robot != victim.robot_id and task.done is not None
    assert victim.phase in ("idle", "returning") or victim.task is not None   # back in service


def test_random_breakdowns_never_lose_or_repeat_a_task():
    f = busy_fleet(tasks=120, seed=5, breakdown_rate=0.004, repair_ticks=40)
    f.run_until_done(max_ticks=40_000)
    s = f.stats()
    assert done_once(f, 120)
    assert s["breakdowns"] >= 10 and s["tasks_retried"] >= 10
    assert all(t.attempts == len(t.history) for t in f.finished)
    assert len(f.recovery_ticks) == s["breakdowns"] and s["mean_recovery_ticks"] < 30    # picked up again quickly


def test_breakdowns_are_reproducible():
    a = busy_fleet(tasks=40, breakdown_rate=0.005, seed=2)
    b = busy_fleet(tasks=40, breakdown_rate=0.005, seed=2)
    a.run_until_done()
    b.run_until_done()
    timing = {"plan_ms_p50", "plan_ms_p95"}                        # wall-clock: the only things allowed to differ
    assert a.breakdowns and a.breakdowns == b.breakdowns
    assert {k: v for k, v in a.stats().items() if k not in timing} == {k: v for k, v in b.stats().items() if k not in timing}


def test_external_allocation_hands_the_task_back():
    f = Fleet(WH, robots=3, allocation="external")
    f.assign("R1", "B3", "P1", ref=42)
    f.step()
    task = f.break_down("R1")
    assert f.released == [task] and task.ref == 42 and not f.pending
    with pytest.raises(ValueError, match="already broken"):
        f.break_down("R1")
    assert "R1" not in [r.robot_id for r in f.free_robots()]


# ---------------------------------------------------------------- batteries
def test_small_batteries_slow_the_fleet_down_but_nobody_runs_flat():
    from roboflow.fleet import Battery
    pack = Battery(moves_per_charge=500, charge_per_tick=0.5)
    f = busy_fleet(tasks=120, seed=6, battery=pack)
    f.run_until_done(max_ticks=60_000)
    plain = busy_fleet(tasks=120, seed=6)
    plain.run_until_done()
    s = f.stats()
    assert done_once(f, 120)
    assert s["flat_batteries"] == 0 and s["lowest_battery"] >= pack.reserve - 1     # reserve kept (± detours)
    assert s["lowest_battery"] < 40                                                  # batteries really were used
    assert s["tasks_per_100_ticks"] < plain.stats()["tasks_per_100_ticks"]           # charging costs time


def test_a_robot_without_the_charge_for_a_trip_is_not_given_it():
    from roboflow.fleet import Battery
    f = Fleet(WH, robots=2, battery=Battery())
    f.robots[0].battery = 12.0                     # just above the 10 % reserve: can't afford a real trip
    task = f.submit("AA10", "P4")
    f.step()
    assert task.robot == "R2"
    with pytest.raises(ValueError, match="charge"):
        f.assign("R1", "AA10", "P4")


def test_a_trip_longer_than_one_charge_is_refused():
    from roboflow.fleet import Battery
    f = Fleet(WH, robots=2, battery=Battery(moves_per_charge=100))
    with pytest.raises(ValueError, match="too far"):
        f.submit("AA10", "P1")


def test_a_flat_battery_is_a_breakdown_and_the_robot_is_recharged_during_repair():
    from roboflow.fleet import Battery
    f = busy_fleet(tasks=10, battery=Battery())
    while not f.robots[0].task:
        f.step()
    for _ in range(3):
        f.step()
    f.robots[0].battery = 0.01                      # a battery fault mid-trip
    while f.robots[0].phase != "broken":
        f.step()
    assert f.breakdowns[-1][1:] == ("R1", "battery flat")
    f.run_until_done()
    assert done_once(f, 10) and f.robots[0].battery > 50


def test_blocking_a_cell_that_would_wall_off_part_of_the_floor_is_refused():
    # Found by the recovery benchmark: random blocks closed both ends of a short aisle, so its racks could never be
    # picked and robots waited for them forever. Column 12 between the cross aisles at rows 8 and 15:
    f = Fleet(WH, robots=2)
    f.block((9, 12))                                    # one end: fine, the aisle is still open at the other
    with pytest.raises(LayoutError, match="cut off"):
        f.block((14, 12))                               # both ends: rows 10-13 would be walled in
    assert f.wh.obstacles == {(9, 12)}

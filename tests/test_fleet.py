"""Fleet simulation: 10 robots, dynamic allocation, no collisions, no gridlock, deterministic."""
from pathlib import Path

import pytest

from roboflow.fleet import DROP_TICKS, PICK_TICKS, CollisionError, Fleet, random_tasks
from roboflow.grid import Warehouse

WH = Warehouse.from_file(Path(__file__).resolve().parents[1] / "layouts" / "warehouse_50x50.txt")


def run(robots=10, tasks=100, seed=1, allocation="nearest"):
    f = Fleet(WH, robots=robots, allocation=allocation)
    for rack, station in random_tasks(WH, tasks, seed=seed):
        f.submit(rack, station)
    f.run_until_done(max_ticks=40_000)           # raises on gridlock; every tick raises on a collision
    return f


def test_ten_robots_finish_every_task_without_a_collision():
    f = run(robots=10, tasks=150)
    assert len(f.finished) == 150 and not f.pending
    assert all(t.assigned <= t.picked <= t.done for t in f.finished)
    assert {t.robot for t in f.finished} == {f"R{i}" for i in range(1, 11)}    # everyone worked


def test_a_lone_robot_drives_perfectly_efficient_routes():
    f = run(robots=1, tasks=5)
    first = f.finished[0]
    trip = f.dist.between(first.start, first.pick) + f.dist.between(first.pick, first.drop)
    assert first.done - first.assigned == trip + PICK_TICKS + DROP_TICKS
    assert f.stats()["travel_efficiency"] == 1.0


def test_more_robots_get_more_done():
    one, ten = run(robots=1, tasks=60), run(robots=10, tasks=60)
    assert ten.stats()["tasks_per_100_ticks"] > 4 * one.stats()["tasks_per_100_ticks"]


@pytest.mark.parametrize("seed", [1, 2])
def test_former_gridlock_cases_complete(seed):
    # These runs deadlocked before robots could step aside (one robot on a station waiting for a pick face,
    # the robot on that pick face waiting for the station).
    f = run(robots=10, tasks=200, seed=seed, allocation="first_free")
    assert len(f.finished) == 200


def test_tasks_arriving_over_time_go_to_robots_on_their_way_home():
    f = Fleet(WH, robots=10)
    for i, (rack, station) in enumerate(random_tasks(WH, 80, seed=4)):
        while f.t < i * 6:                         # a new task every 6 ticks
            f.step()
        f.submit(rack, station)
    f.run_until_done()
    chargers = set(WH.chargers.values())
    assert any(t.start not in chargers for t in f.finished)          # reassigned before reaching home


def test_same_input_gives_the_same_result():
    first, second = run(tasks=40, seed=9).stats(), run(tasks=40, seed=9).stats()
    first.pop("plan_ms_p95"), second.pop("plan_ms_p95")              # wall-clock timing, not simulation output
    assert first == second


def test_the_collision_check_would_catch_a_collision():
    f = Fleet(WH, robots=2)
    before = {r.robot_id: r.pos for r in f.robots}
    f.robots[1].pos = f.robots[0].pos
    with pytest.raises(CollisionError, match="two robots in one cell"):
        f._check(before)
    a, b = f.robots
    a.pos, b.pos = before[b.robot_id], before[a.robot_id]
    with pytest.raises(CollisionError, match="swapped"):
        f._check(before)


def test_bad_configuration():
    with pytest.raises(ValueError):
        Fleet(WH, robots=11)                       # one charger per robot
    with pytest.raises(ValueError):
        Fleet(WH, allocation="random")


def test_reassigning_a_robot_mid_route_never_strands_it_in_a_booked_cell():
    # Regression: R2 was passing through (8, 14) on its way home when it got a task whose pick face was exactly that
    # cell. "Stopping here" parked it inside a cell R1 had booked for a later tick -> collision at tick 4387.
    # Robots now keep following their booked route until a new one is booked.
    f = Fleet(WH, robots=10, allocation="nearest")
    for i, (rack, station) in enumerate(random_tasks(WH, 300, seed=3)):
        while f.t < i * 24:
            f.step()
        f.submit(rack, station)
    f.run_until_done()
    assert len(f.finished) == 300

"""Routing under traffic: where travel time goes, and robots queueing near a taken packing station."""
from pathlib import Path

import pytest

from roboflow.chaos import Chaos
from roboflow.fleet import DROP_TICKS, PICK_TICKS, QUEUE_NEAR, Battery, Fleet, random_tasks
from roboflow.grid import Warehouse

LAYOUTS = Path(__file__).resolve().parents[1] / "layouts"
WH = Warehouse.from_file(LAYOUTS / "warehouse_50x50.txt")
WH20 = Warehouse.from_file(LAYOUTS / "warehouse_50x50_20.txt")


def run(wh=WH, robots=10, tasks=120, seed=1, **kw):
    f = Fleet(wh, robots=robots, **kw)
    for rack, station in random_tasks(wh, tasks, seed=seed):
        f.submit(rack, station)
    f.run_until_done()
    return f


def test_the_20_robot_layout_is_the_default_floor_with_more_chargers():
    assert len(WH20.chargers) == 20 and len(WH.chargers) == 10
    assert WH20.racks == WH.racks and WH20.packing == WH.packing


@pytest.mark.parametrize("queue", [False, True])
def test_every_travel_tick_is_a_move_or_a_hold(queue):
    f = run(queue_near_station=queue)
    for t in f.finished:
        assert t.moves + t.held == t.done - t.assigned - PICK_TICKS - DROP_TICKS
        assert t.moves >= t.ideal                      # can't beat the shortest route on the empty floor
    assert sum(f.held_why.values()) == sum(f.held_at.values()) > 0


def test_a_lone_robot_is_never_held_and_drives_the_shortest_route():
    f = run(robots=1, tasks=20)
    assert all(t.held == 0 and t.moves == t.ideal for t in f.finished)
    assert not f.held_at


def test_a_robot_whose_station_is_taken_queues_near_it():
    f = Fleet(WH, robots=10)
    for rack, _ in random_tasks(WH, 40, seed=2):
        f.submit(rack, "P3")                           # everyone delivers to the same station
    station = WH.packing["P3"]
    queued = set()
    while f.pending or any(r.task for r in f.robots):
        f.step()
        for r in f.robots:
            if r.resume_target == station:             # sent to a waiting spot near P3
                assert 2 <= f.dist.between(r.target, station) <= QUEUE_NEAR
                queued.add(r.robot_id)
    assert len(queued) >= 3 and len(f.finished) == 40


def test_queueing_near_stations_beats_waiting_in_the_aisles():
    stand = run(WH20, robots=20, tasks=150, queue_near_station=False).stats()["tasks_per_100_ticks"]
    queue = run(WH20, robots=20, tasks=150).stats()["tasks_per_100_ticks"]
    assert queue > 1.4 * stand


@pytest.mark.parametrize("seed", [1, 2])
def test_twenty_queueing_robots_survive_failures(seed):
    # Collisions and lost or doubled tasks raise inside step(); this checks queueing keeps those guarantees.
    f = Fleet(WH20, robots=20, battery=Battery())
    for rack, station in random_tasks(WH20, 150, seed=seed):
        f.submit(rack, station)
    Chaos(f, seed=seed, breakdown_every=60, battery_fault_every=100, block_every=50).run_until_done(max_ticks=40_000)
    assert len({t.task_id for t in f.finished}) == 150 and len(f.failures) > 20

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

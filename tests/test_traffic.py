"""Traffic control: robots booked into space and time never collide, never swap, and yield to each other."""
import random

import pytest

from roboflow.grid import Warehouse
from roboflow.traffic import DistanceCache, Reservations, plan

CORRIDOR = Warehouse.from_text("P......\nXXX.XXX\nXXXXXXX")       # a corridor with one side pocket at (1, 3)
OPEN = Warehouse.from_text("\n".join(["P" + "." * 9] + ["." * 10] * 9))


def setup(wh):
    return Reservations(), DistanceCache(wh)


def positions(res, robot, until):
    """Where the robot is at every tick from its first booking up to `until` (parked after its last step)."""
    steps = dict((t, c) for c, t in res.plans[robot])
    last = max(steps)
    return {t: steps.get(t, steps[last]) for t in range(min(steps), until + 1)}


def assert_no_conflicts(res, robots, until):
    tracks = {r: positions(res, r, until) for r in robots}
    for t in range(until + 1):
        here = [tracks[r][t] for r in robots if t in tracks[r]]
        assert len(here) == len(set(here)), f"two robots share a cell at tick {t}"
        for a in robots:
            for b in robots:
                if a < b and t - 1 in tracks[a] and t - 1 in tracks[b] and t in tracks[a] and t in tracks[b]:
                    assert not (tracks[a][t] == tracks[b][t - 1] and tracks[b][t] == tracks[a][t - 1]), \
                        f"{a} and {b} swap at tick {t}"


def test_single_robot_takes_the_shortest_route():
    res, dist = setup(OPEN)
    path = plan(OPEN, res, dist, "R1", (0, 0), (5, 7), now=0)
    assert len(path) - 1 == 12 == dist.between((0, 0), (5, 7))


def test_robots_heading_opposite_ways_through_one_corridor_take_turns():
    # Rooms at both ends joined by a one-cell-wide corridor (row 1).
    wh = Warehouse.from_text("P.XXXXXX..\n..........\nXXXXXXXXXX")
    res, dist = setup(wh)
    res.park("B", (0, 9), since=0)                     # B is standing in the right-hand room
    a = plan(wh, res, dist, "A", (0, 0), (0, 8), now=0)
    res.book("A", a, 0)
    b = plan(wh, res, dist, "B", (0, 9), (0, 1), now=0)
    res.book("B", b, 0)
    assert len(b) - 1 > dist.between((0, 9), (0, 1))   # B yields (waits or backs off) while A uses the corridor
    assert b.index((1, 4)) > a.index((1, 4))           # and only enters the middle after A has passed it
    assert_no_conflicts(res, ["A", "B"], 40)


def test_the_last_robot_in_a_dead_end_waits_until_it_can_leave():
    # Prioritized planning is not complete: B is behind A in a dead end and A parks in front of it.
    # The planner says so (None), and the fleet simply retries B on the next tick.
    res, dist = setup(CORRIDOR)
    res.park("B", (0, 6), since=0)
    res.book("A", plan(CORRIDOR, res, dist, "A", (0, 0), (0, 5), now=0), 0)
    assert plan(CORRIDOR, res, dist, "B", (0, 6), (0, 0), now=0) is None


def test_robots_never_swap_places_head_on():
    res, dist = setup(OPEN)
    res.book("A", plan(OPEN, res, dist, "A", (4, 4), (4, 5), now=0), 0)
    b = plan(OPEN, res, dist, "B", (4, 5), (4, 4), now=0)
    res.book("B", b, 0)
    assert_no_conflicts(res, ["A", "B"], 10)
    assert len(b) - 1 > 1                              # B can't just swap with A; it goes around


def test_a_parked_robot_is_an_obstacle_and_its_cell_is_not_a_goal():
    res, dist = setup(CORRIDOR)
    res.park("A", (0, 3), since=0)                    # A stands in the corridor indefinitely
    assert plan(CORRIDOR, res, dist, "B", (0, 0), (0, 6), now=0) is None       # no way past
    assert plan(CORRIDOR, res, dist, "B", (0, 0), (0, 3), now=0) is None       # can't park on A


def test_goal_is_only_taken_once_nobody_else_needs_that_cell():
    res, dist = setup(OPEN)
    res.book("A", plan(OPEN, res, dist, "A", (0, 0), (0, 9), now=0), 0)       # A passes (0, 5) at tick 5
    b = plan(OPEN, res, dist, "B", (2, 5), (0, 5), now=0)
    assert len(b) - 1 > 5                              # B arrives (and parks) only after A has gone by
    res.book("B", b, 0)
    assert_no_conflicts(res, ["A", "B"], 20)


def test_ten_robots_planned_one_after_another_never_conflict():
    wh = Warehouse.from_file("layouts/warehouse_50x50.txt")
    res, dist = setup(wh)
    rng = random.Random(3)
    free = wh.free_cells()
    starts = list(wh.chargers.values())
    goals = rng.sample([c for c in free if c not in starts], 10)
    robots = [f"R{i + 1}" for i in range(10)]
    for robot, s, g in zip(robots, starts, goals):
        path = plan(wh, res, dist, robot, s, g, now=0)
        assert path is not None
        res.book(robot, path, 0)
    assert_no_conflicts(res, robots, 150)


def test_replanning_releases_the_old_route():
    res, dist = setup(OPEN)
    first = plan(OPEN, res, dist, "A", (0, 0), (0, 9), now=0)
    res.book("A", first, 0)
    res.book("A", plan(OPEN, res, dist, "A", (0, 3), (9, 3), now=3), 3)      # new task at tick 3
    assert not any(r == "A" and t > 3 and c[0] == 0 and c[1] > 3 for (c, t), r in res.cells.items())
    assert res.parked[(9, 3)][0] == "A" and (0, 9) not in res.parked


def test_old_bookings_can_be_forgotten():
    res, dist = setup(OPEN)
    res.book("A", plan(OPEN, res, dist, "A", (0, 0), (0, 9), now=0), 0)
    res.forget_before(5)
    assert min(t for _, t in res.cells) == 5


@pytest.mark.parametrize("seed", range(5))
def test_random_crowds_on_an_open_floor(seed):
    rng = random.Random(seed)
    res, dist = setup(OPEN)
    cells = OPEN.free_cells()
    picks = rng.sample(cells, 16)
    robots = [f"R{i}" for i in range(8)]
    for i, robot in enumerate(robots):
        path = plan(OPEN, res, dist, robot, picks[i], picks[8 + i], now=0)
        assert path is not None
        res.book(robot, path, 0)
    assert_no_conflicts(res, robots, 60)

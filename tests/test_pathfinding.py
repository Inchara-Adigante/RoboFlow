"""A* routing: always a shortest route, around racks and obstacles, fewer turns when asked, and fast."""
import random
import time
from collections import deque
from pathlib import Path

import pytest

from roboflow.grid import Warehouse
from roboflow.pathfinding import astar, count_turns, route

SMALL = Path(__file__).resolve().parents[1] / "layouts" / "small.txt"


@pytest.fixture
def wh():
    return Warehouse.from_file(SMALL)


def bfs_moves(wh, start, goal, avoid=frozenset()):
    """Reference answer: breadth-first search gives the true minimum number of moves."""
    seen, queue = {start: 0}, deque([start])
    while queue:
        cell = queue.popleft()
        if cell == goal:
            return seen[cell]
        for nxt in wh.neighbors(cell):
            if nxt not in seen and nxt not in avoid:
                seen[nxt] = seen[cell] + 1
                queue.append(nxt)
    return None


def assert_valid(wh, r, start, goal):
    assert r.path[0] == start and r.path[-1] == goal
    assert all(wh.is_free(c) for c in r.path)
    assert all(abs(a[0] - b[0]) + abs(a[1] - b[1]) == 1 for a, b in zip(r.path, r.path[1:]))   # one step at a time


def test_straight_line(wh):
    r = astar(wh, (0, 0), (0, 10))
    assert (r.moves, r.turns) == (10, 0)


def test_goes_around_racks(wh):
    start, goal = (0, 1), (3, 1)            # the pick faces above and below rack block B2:C3
    r = astar(wh, start, goal)
    assert_valid(wh, r, start, goal)
    assert r.moves == bfs_moves(wh, start, goal) == 5       # left, down 3, right


def test_same_cell_and_invalid_cells(wh):
    assert astar(wh, (3, 3), (3, 3)).path == [(3, 3)]
    with pytest.raises(ValueError, match="start"):
        astar(wh, (1, 1), (0, 0))           # a rack
    with pytest.raises(ValueError, match="goal"):
        astar(wh, (0, 0), (7, 7))           # a pillar


def test_unreachable_goal_returns_none():
    wh = Warehouse.from_text("P..X..\n...X..\n...X..")
    assert astar(wh, (0, 0), (0, 5)) is None


def test_avoids_temporary_obstacles_and_extra_blocked_cells(wh):
    clear = astar(wh, (3, 0), (3, 19))
    wh.block((3, 10))
    detour = astar(wh, (3, 0), (3, 19))
    assert (3, 10) not in detour.path and detour.moves > clear.moves
    avoided = astar(wh, (3, 0), (3, 19), avoid={(3, 12), (2, 12)})
    assert {(3, 12), (2, 12)}.isdisjoint(avoided.path)


def test_named_places(wh):
    r = route(wh, "CH1", "P3")
    assert_valid(wh, r, wh.chargers["CH1"], wh.packing["P3"])
    assert r.moves == bfs_moves(wh, wh.chargers["CH1"], wh.packing["P3"])


def test_always_shortest_on_300_random_warehouses():
    rng = random.Random(42)
    for _ in range(300):
        rows = ["".join("X" if rng.random() < 0.28 else "." for _ in range(14)) for _ in range(9)]
        rows[0] = "P" + rows[0][1:]
        wh = Warehouse(rows)
        free = wh.free_cells()
        a, b = rng.sample(free, 2)
        expected = bfs_moves(wh, a, b)
        r = astar(wh, a, b)
        if expected is None:
            assert r is None
        else:
            assert_valid(wh, r, a, b)
            assert r.moves == expected


def test_turn_cost_prefers_straighter_routes():
    wh = Warehouse.from_text("P" + "." * 11 + "\n" + "\n".join(["." * 12] * 7))
    plain = astar(wh, (0, 0), (7, 11))
    smooth = astar(wh, (0, 0), (7, 11), turn_cost=2.0)
    assert plain.moves == smooth.moves == 18          # still a shortest route...
    assert smooth.turns == 1                            # ...but a single turn
    assert smooth.turns <= plain.turns and smooth.turns == count_turns(smooth.path)


def test_heuristic_explores_far_fewer_cells_than_dijkstra(wh):
    a = astar(wh, wh.chargers["CH1"], wh.locate("R2"))
    d = astar(wh, wh.chargers["CH1"], wh.locate("R2"), heuristic=False)
    assert a.moves == d.moves
    assert a.expanded < d.expanded


def big_warehouse(size=301):
    """size x size floor: 2x2 rack blocks separated by one-cell aisles, like a real pick area (~44% racks).
    size % 3 == 1 so the last row and column are aisles and every rack can be picked."""
    rows = []
    for r in range(size):
        if r % 3 == 0:
            rows.append("." * size)
        else:
            rows.append("".join("." if c % 3 == 0 else "#" for c in range(size)))
    rows[0] = "P" + rows[0][1:]
    return Warehouse(rows)


def test_large_warehouse_is_fast_and_still_optimal():
    wh = big_warehouse()
    start, goal = (0, 0), (297, 297)
    wh.block((150, 0))                                   # a dropped box in the first aisle
    t0 = time.perf_counter()
    r = astar(wh, start, goal)
    elapsed = time.perf_counter() - t0
    assert_valid(wh, r, start, goal)
    assert r.moves == bfs_moves(wh, start, goal) == 594
    assert elapsed < 2.0, f"route across 90,601 cells took {elapsed:.2f}s"

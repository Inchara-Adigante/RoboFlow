"""
A* route planning on the warehouse grid.

    cost of a route  = number of moves + turn_cost x number of turns
    heuristic        = Manhattan distance to the goal

Manhattan distance never overestimates (robots move in 4 directions, each move costs at least 1, turns only add),
so A* always returns a cheapest route. With turn_cost > 0 the search state is (cell, heading), so it can
prefer a route with fewer turns over another of the same length: real robots slow down to turn.

`heuristic=False` turns A* into Dijkstra's algorithm (same answer, many more cells explored); it is kept for
comparison in tests and benchmarks.
"""
import heapq
from dataclasses import dataclass, field
from itertools import count

from roboflow.grid import Cell, Warehouse


@dataclass
class Route:
    path: list[Cell]
    cost: float
    turns: int
    expanded: int = field(default=0, compare=False)     # cells taken off the open list: search effort

    @property
    def moves(self) -> int:
        return len(self.path) - 1


def manhattan(a: Cell, b: Cell) -> int:
    return abs(a[0] - b[0]) + abs(a[1] - b[1])


def count_turns(path: list[Cell]) -> int:
    heads = [(b[0] - a[0], b[1] - a[1]) for a, b in zip(path, path[1:])]
    return sum(1 for h1, h2 in zip(heads, heads[1:]) if h1 != h2)


def astar(wh: Warehouse, start: Cell, goal: Cell, avoid: set[Cell] | frozenset = frozenset(),
          turn_cost: float = 0.0, heuristic: bool = True) -> Route | None:
    """Cheapest route from start to goal, or None if the goal can't be reached. `avoid` adds extra blocked cells."""
    for name, cell in (("start", start), ("goal", goal)):
        if not wh.is_free(cell):
            raise ValueError(f"{name} {cell} is not a free floor cell")
    if start == goal:
        return Route([start], 0.0, 0, 0)

    h = (lambda c: manhattan(c, goal)) if heuristic else (lambda c: 0)
    tie = count()                                   # stable ordering for equal priorities
    start_state = (start, None)                     # (cell, heading the robot arrived with)
    best = {start_state: 0.0}
    came_from: dict = {}
    # Equal f: prefer the entry with the larger g (deeper, closer to the goal); then insertion order.
    open_heap = [(h(start), 0.0, next(tie), start_state)]
    expanded = 0
    closed = set()
    while open_heap:
        _, neg_g, _, state = heapq.heappop(open_heap)
        if state in closed:
            continue
        closed.add(state)
        expanded += 1
        cell, heading = state
        g = -neg_g
        if cell == goal:
            path = [cell]
            while state in came_from:
                state = came_from[state]
                path.append(state[0])
            path.reverse()
            return Route(path, g, count_turns(path), expanded)
        for nxt in wh.neighbors(cell):
            if nxt in avoid:
                continue
            new_heading = (nxt[0] - cell[0], nxt[1] - cell[1])
            step = 1.0 + (turn_cost if heading is not None and new_heading != heading else 0.0)
            nxt_state = (nxt, new_heading if turn_cost else None)
            new_g = g + step
            if new_g < best.get(nxt_state, float("inf")):
                best[nxt_state] = new_g
                came_from[nxt_state] = state
                heapq.heappush(open_heap, (new_g + h(nxt), -new_g, next(tie), nxt_state))
    return None


def route(wh: Warehouse, origin: str, destination: str, turn_cost: float = 0.0) -> Route | None:
    """Route between named places: racks (to their pick face), packing stations P1.. and chargers CH1.."""
    return astar(wh, wh.locate(origin), wh.locate(destination), avoid=set(), turn_cost=turn_cost)

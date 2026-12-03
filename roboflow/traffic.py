"""
Traffic control for many robots: a reservation table plus space-time A* (cooperative pathfinding).

Time advances in ticks; each tick a robot moves to a neighbouring cell or waits. Before moving, a robot plans a
route through *space and time* and books every (cell, tick) on it in the reservation table. Later robots plan
around those bookings, so by construction:

    vertex conflict   two robots in the same cell at the same tick         -> impossible (cell is booked)
    swap conflict     two robots exchanging cells head-on in one tick       -> impossible (the edge is booked)
    parking           a robot that reached its goal stays there             -> its cell is blocked for later ticks

A goal is only accepted at a tick after which nobody else has booked that cell, because the robot will stay there
(to pick, drop or wait for its next task). This is the condition that makes prioritized planning safe.

The heuristic is the exact obstacle-aware distance on the empty floor (one breadth-first search per goal,
cached), so the search heads straight for the goal and only explores around other robots.
"""
import heapq
from collections import defaultdict, deque
from itertools import count

from roboflow.grid import Cell, Warehouse

WAIT = (0, 0)


class Reservations:
    def __init__(self):
        self.cells: dict[tuple[Cell, int], str] = {}             # (cell, tick) -> robot
        self.edges: dict[tuple[Cell, Cell, int], str] = {}       # (from, to, arrival tick) -> robot
        self.by_cell: dict[Cell, dict[int, str]] = defaultdict(dict)
        self.parked: dict[Cell, tuple[str, int]] = {}            # cell -> (robot, from tick)
        self.plans: dict[str, list[tuple[Cell, int]]] = {}       # robot -> booked (cell, tick) steps

    # ---------------------------------------------------------------- queries
    def free(self, cell: Cell, t: int, robot: str) -> bool:
        owner = self.cells.get((cell, t))
        if owner is not None and owner != robot:
            return False
        park = self.parked.get(cell)
        return not (park and park[0] != robot and park[1] <= t)

    def can_move(self, a: Cell, b: Cell, t: int, robot: str) -> bool:
        """Robot moves a -> b, arriving at tick t."""
        if not self.free(b, t, robot):
            return False
        swap = self.edges.get((b, a, t))
        return swap is None or swap == robot

    def last_booking(self, cell: Cell, robot: str) -> int:
        """Latest tick another robot has booked this cell (-1 if none)."""
        return max((t for t, r in self.by_cell[cell].items() if r != robot), default=-1)

    # ---------------------------------------------------------------- bookings
    def book(self, robot: str, path: list[Cell], start: int) -> None:
        """Book path[i] at tick start + i, then park at the last cell."""
        self.release(robot, start)
        steps = [(cell, start + i) for i, cell in enumerate(path)]
        for (cell, t), prev in zip(steps, [None] + path[:-1]):
            self.cells[(cell, t)] = robot
            self.by_cell[cell][t] = robot
            if prev is not None and prev != cell:
                self.edges[(prev, cell, t)] = robot
        self.plans[robot] = steps
        self.park(robot, path[-1], start + len(path) - 1)

    def park(self, robot: str, cell: Cell, since: int) -> None:
        for c, (r, _) in list(self.parked.items()):
            if r == robot:
                del self.parked[c]
        self.parked[cell] = (robot, since)

    def release(self, robot: str, from_tick: int) -> None:
        """Forget the robot's bookings from `from_tick` on (it is about to plan a new route)."""
        for cell, t in self.plans.pop(robot, []):
            if t >= from_tick:
                self.cells.pop((cell, t), None)
                self.by_cell[cell].pop(t, None)
        for key, r in list(self.edges.items()):
            if r == robot and key[2] >= from_tick:
                del self.edges[key]
        for c, (r, _) in list(self.parked.items()):
            if r == robot:
                del self.parked[c]

    def forget_before(self, tick: int) -> None:
        """Drop bookings in the past so the table stays small during long simulations."""
        for key in [k for k in self.cells if k[1] < tick]:
            cell, t = key
            del self.cells[key]
            self.by_cell[cell].pop(t, None)
        for key in [k for k in self.edges if k[2] < tick]:
            del self.edges[key]
        for robot, steps in self.plans.items():
            self.plans[robot] = [s for s in steps if s[1] >= tick]


class DistanceCache:
    """
    Exact distances to a goal on the empty floor (breadth-first search), used as the A* heuristic.

    Reflects the floor as it was when the cache was made: after blocking or unblocking a cell, make a new one.
    """

    def __init__(self, wh: Warehouse):
        self.wh = wh
        self._maps: dict[Cell, dict[Cell, int]] = {}
        self._adj = {c: list(wh.neighbors(c)) for c in wh.free_cells()}    # one pass, then plain lookups

    def to(self, goal: Cell) -> dict[Cell, int]:
        if goal not in self._maps:
            dist, queue = {goal: 0}, deque([goal])
            adj = self._adj
            while queue:
                cell = queue.popleft()
                for nxt in adj[cell] if cell in adj else self.wh.neighbors(cell):
                    if nxt not in dist:
                        dist[nxt] = dist[cell] + 1
                        queue.append(nxt)
            self._maps[goal] = dist
        return self._maps[goal]

    def between(self, a: Cell, b: Cell) -> int | None:
        return self.to(b).get(a)


def plan(wh: Warehouse, res: Reservations, dist: DistanceCache, robot: str, start: Cell, goal: Cell,
         now: int, horizon: int | None = None, max_expansions: int | None = None) -> list[Cell] | None:
    """
    Space-time A*: the robot's position at ticks now, now+1, ... ending at `goal`, avoiding every other robot's
    bookings. Returns None if no such route exists within `horizon` ticks (the robot then waits and retries).
    """
    h = dist.to(goal)
    if start not in h:
        return None                                    # walled off on the empty floor: never reachable
    park = res.parked.get(goal)
    if park and park[0] != robot:
        return None                                    # someone is standing on the goal: fail fast, retry later
    # Budget scaled to the trip: enough room to wait for and detour around traffic, not to search forever.
    horizon = horizon or 3 * h[start] + 60
    max_expansions = max_expansions or 40 * (h[start] + 25)
    goal_ok_after = res.last_booking(goal, robot)
    tie = count()
    open_heap = [(h[start], 0, next(tie), start, now)]       # (f, -g: deeper first on ties, order, cell, tick)
    came: dict[tuple[Cell, int], tuple[Cell, int]] = {}
    seen = {(start, now)}
    expansions = 0
    while open_heap:
        _, neg_g, _, cell, t = heapq.heappop(open_heap)
        g = -neg_g
        if cell == goal and t > goal_ok_after:
            path = [cell]
            key = (cell, t)
            while key in came:
                key = came[key]
                path.append(key[0])
            return path[::-1]
        expansions += 1
        if expansions > max_expansions or t - now >= horizon:
            continue
        for nxt in (*wh.neighbors(cell), cell):        # four moves, or wait in place
            nt = t + 1
            state = (nxt, nt)
            if state in seen or not res.can_move(cell, nxt, nt, robot):
                continue
            seen.add(state)
            came[state] = (cell, t)
            heapq.heappush(open_heap, (g + 1 + h.get(nxt, 10**9), -(g + 1), next(tie), nxt, nt))
    return None

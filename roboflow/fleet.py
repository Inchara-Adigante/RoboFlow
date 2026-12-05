"""
Multi-robot fleet simulation: dynamic task allocation and collision-free movement, tick by tick.

A task is "bring the bin at rack B3 to packing station P1". A robot drives to the rack's pick face, picks
(PICK_TICKS), drives to the station, drops (DROP_TICKS), then heads back to its charger, unless another task is
waiting, in which case it can be given one on the way.

Each tick:
    1. allocate   waiting tasks, oldest first, each to a free robot (idle or heading home)
                    nearest     the free robot closest to the pick face (exact floor distance)
                    first_free  the robot that has been free the longest (baseline)
                    external    robots get tasks from outside, e.g. claimed from the RoboFlow API (assign())
    2. plan       robots that need a route plan one in space and time (roboflow.traffic). Until a new route is
                  booked, a robot keeps following the route it already has (or stays parked where that route
                  ended): its bookings always describe where it will really be, which is what everyone else
                  planned around. A robot that gets no route tries again a few ticks later.
    3. move       every robot advances one step along its booked route
    4. check      no two robots share a cell and no two swapped places; otherwise CollisionError (never expected)

Deadlock: two robots can each wait for the other's cell (R6 is on packing station P1 and needs the pick face R4
stands on; R4 needs P1). A robot whose plan keeps failing while it stands on a cell another robot is heading for
steps aside to the nearest free holding cell, then resumes its trip. That breaks every such cycle.

Breakdowns: a robot that breaks down stops where it is and stays there until it is repaired (repair_ticks); it
is an obstacle meanwhile. Its task goes back to the front of the queue (a technician returns a bin it was carrying
to the rack) and the next free robot does it from the start, so no task is lost or done twice. With allocation
'external' the task is handed back to the caller instead (Fleet.released), e.g. to report POST /tasks/{id}/fail.
breakdown_rate injects random breakdowns: each tick, each working robot breaks down with that probability.

Batteries (optional, Fleet(battery=Battery())): every move uses charge; a robot charges on its dock while idle.
A robot only gets a task if it can drive start -> pick -> drop -> home with margin and still keep the reserve, so a
working robot never runs flat. If one did anyway (a long detour), it would break down with reason "battery flat".

Changes to the floor (an aisle blocked or cleared, a robot breaking down): every robot's future bookings are dropped and each robot is
parked where it stands; then robots re-plan one by one around the robots still parked. Until a robot gets a new
route it stays where it is, which everyone else planned around, so the bookings stay consistent at every tick.
"""
from collections import deque
import copy
import random
import time
from dataclasses import dataclass, field

from roboflow.grid import Cell, LayoutError, Warehouse
from roboflow.traffic import DistanceCache, Reservations, plan

PICK_TICKS = 2
DROP_TICKS = 2


class CollisionError(AssertionError):
    pass


@dataclass(frozen=True)
class Battery:
    moves_per_charge: int = 600         # a full battery drives this many cells
    charge_per_tick: float = 1.0        # % gained per tick on the dock (empty to full in 100 ticks)
    reserve: float = 10.0               # % never planned into
    margin: float = 1.5                 # trips are budgeted at 1.5 x their shortest length (detours, traffic)

    @property
    def per_move(self) -> float:
        return 100 / self.moves_per_charge


@dataclass
class Task:
    task_id: int
    rack: str
    destination: str
    pick: Cell
    drop: Cell
    created: int
    robot: str | None = None
    start: Cell | None = None           # where the robot was when it got the task
    assigned: int | None = None
    picked: int | None = None
    done: int | None = None
    ref: int | None = None              # id of the task in the backend, when it came from the API
    attempts: int = 0                   # robots that broke down while doing it
    released_at: int | None = None      # tick it went back to the queue after a breakdown
    history: list[str] = field(default_factory=list)


@dataclass
class Robot:
    robot_id: str
    pos: Cell
    home: Cell
    phase: str = "idle"                 # idle, to_pick, picking, to_drop, dropping, returning, broken
    task: Task | None = None
    route: list[Cell] = field(default_factory=list)
    route_start: int = 0
    target: Cell | None = None
    needs_route: bool = False
    busy_until: int = 0
    retry_at: int = 0                   # after a failed plan, try again from this tick
    failed_plans: int = 0
    resume_target: Cell | None = None   # set while stepping aside: where to go afterwards
    step_asides: int = 0
    free_since: int = 0
    breakdowns: int = 0
    battery: float = 100.0
    lowest_battery: float = 100.0
    moves: int = 0
    waits: int = 0


class Fleet:
    def __init__(self, wh: Warehouse, robots: int = 10, allocation: str = "nearest", breakdown_rate: float = 0.0,
                 repair_ticks: int = 60, seed: int = 0, battery: Battery | None = None):
        if robots > len(wh.chargers):
            raise ValueError(f"{robots} robots but only {len(wh.chargers)} chargers")
        if allocation not in ("nearest", "first_free", "external"):
            raise ValueError("allocation must be 'nearest', 'first_free' or 'external'")
        self.wh = copy.copy(wh)                         # own copy: blocking an aisle mustn't change the caller's map
        self.wh.obstacles = set(wh.obstacles)
        self.allocation = allocation
        self.res, self.dist = Reservations(), DistanceCache(wh)
        self.t = 0
        self.robots = [Robot(f"R{i + 1}", c, c) for i, c in enumerate(list(wh.chargers.values())[:robots])]
        for r in self.robots:
            self.res.park(r.robot_id, r.pos, 0)
        self.pending: list[Task] = []
        self.finished: list[Task] = []
        self.plan_failures = 0
        self.step_asides = 0
        self.plan_ms: list[float] = []
        self.replans = 0
        self.breakdown_rate, self.repair_ticks = breakdown_rate, repair_ticks
        self.battery = battery
        self.rng = random.Random(seed)
        self.breakdowns: list[tuple[int, str, str]] = []            # (tick, robot, reason)
        self.released: list[Task] = []                              # tasks given back (allocation 'external')
        self.recovery_ticks: list[int] = []                         # breakdown -> another robot has the task
        self._next_id = 1

    # ---------------------------------------------------------------- input
    def submit(self, rack: str, destination: str) -> Task:
        task = Task(self._next_id, rack, destination, self.wh.pick_face(rack), self.wh.packing[destination], self.t)
        if self.battery and not any(self.can_afford(Robot("", r.home, r.home), task.pick, task.drop)
                                    for r in self.robots):
            raise ValueError(f"{rack} -> {destination} is too far for any robot on one charge")
        self._next_id += 1
        self.pending.append(task)
        return task

    def free_robots(self) -> list[Robot]:
        return [r for r in self.robots if self._free(r)]

    def assign(self, robot_id: str, rack: str, destination: str, ref: int | None = None) -> Task:
        """Give a free robot a task chosen outside the simulation (allocation='external')."""
        robot = next(r for r in self.robots if r.robot_id == robot_id)
        if not self._free(robot):
            raise ValueError(f"{robot_id} is busy")
        task = Task(self._next_id, rack, destination, self.wh.pick_face(rack), self.wh.packing[destination], self.t,
                    ref=ref)
        if not self.can_afford(robot, task.pick, task.drop):
            raise ValueError(f"{robot_id} doesn't have the charge for that trip")
        self._next_id += 1
        task.robot, task.assigned, task.start = robot.robot_id, self.t, robot.pos
        robot.task, robot.phase = task, "to_pick"
        self._go(robot, task.pick)
        return task

    # ---------------------------------------------------------------- changes to the floor
    def block(self, cell: Cell) -> None:
        """An aisle cell becomes impassable (a dropped box, a spill). Robots route around it from the next tick."""
        if any(r.pos == cell for r in self.robots):
            raise ValueError(f"a robot is standing on {cell}")
        self.wh.block(cell)                             # raises for racks, walls, stations and chargers
        if not self._connected():
            self.wh.unblock(cell)
            raise LayoutError(f"blocking {cell} would cut off part of the floor")
        tasks = self.pending + [r.task for r in self.robots if r.task]
        try:
            moved = {t.task_id: self.wh.pick_face(t.rack) for t in tasks if t.pick == cell}
        except LayoutError:
            self.wh.unblock(cell)
            raise
        for task in tasks:                              # tasks picking from that cell use the rack's other side
            if task.task_id in moved:
                task.pick = moved[task.task_id]
        for r in self.robots:
            if r.task and r.phase == "to_pick" and r.target == cell:
                r.target = r.task.pick
            if r.target == cell and r.resume_target is not None:     # was stepping aside onto it: just go on
                r.target, r.resume_target = r.resume_target, None
        self._replan_all()

    def _connected(self) -> bool:
        """Every free cell can still reach every other one (no robot, rack face or station walled in)."""
        free = self.wh.free_cells()
        seen, queue = {free[0]}, deque([free[0]])
        while queue:
            for nxt in self.wh.neighbors(queue.popleft()):
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)
        return len(seen) == len(free)

    def unblock(self, cell: Cell) -> None:
        self.wh.unblock(cell)
        self._replan_all()                              # shorter routes may be possible again

    # ---------------------------------------------------------------- breakdowns
    def break_down(self, robot_id: str, repair_ticks: int | None = None, reason: str = "breakdown") -> Task | None:
        """The robot stops where it is until repaired; its task goes back to the queue. Returns that task."""
        r = next(x for x in self.robots if x.robot_id == robot_id)
        if r.phase == "broken":
            raise ValueError(f"{robot_id} is already broken")
        task = r.task
        if task:
            task.attempts += 1
            task.history.append(f"tick {self.t}: {robot_id} {reason}" + (" (carrying the bin)" if task.picked else ""))
            task.robot = task.assigned = task.start = task.picked = None
            task.released_at = self.t
            if self.allocation == "external":
                self.released.append(task)
            else:
                self.pending.insert(0, task)            # front of the queue: it has waited long enough
        r.task, r.phase, r.target, r.resume_target, r.needs_route = None, "broken", None, None, False
        r.busy_until = self.t + (self.repair_ticks if repair_ticks is None else repair_ticks)
        r.breakdowns += 1
        self.breakdowns.append((self.t, robot_id, reason))
        self._replan_all()                              # everyone whose route crossed its cell goes around
        return task

    def _charge_and_check(self) -> None:
        for r in self.robots:
            if r.phase == "idle" and r.pos == r.home:
                r.battery = min(100.0, r.battery + self.battery.charge_per_tick)
            elif r.battery <= 0 and r.phase != "broken":
                r.battery = 0.0
                self.break_down(r.robot_id, reason="battery flat")    # towed and recharged during the repair
        for r in self.robots:
            if r.phase == "broken" and r.battery <= 0 and self.t >= r.busy_until - 1:
                r.battery = 100.0

    def _random_breakdowns(self) -> None:
        if not self.breakdown_rate:
            return
        for r in self.robots:
            if r.phase != "broken" and r.task and self.rng.random() < self.breakdown_rate:
                self.break_down(r.robot_id)

    def _replan_all(self) -> None:
        """Drop every future booking, park everyone where they stand, and let robots re-plan in priority order."""
        self.dist = DistanceCache(self.wh)              # distances changed with the floor
        self.replans += 1
        for r in self.robots:
            self.res.release(r.robot_id, self.t + 1)
            self.res.park(r.robot_id, r.pos, self.t)
            was_moving = r.needs_route or r.route_start + len(r.route) - 1 > self.t
            r.route, r.route_start = [r.pos], self.t
            if r.target is not None and (was_moving or r.pos != r.target):
                r.needs_route, r.retry_at = True, self.t

    # ---------------------------------------------------------------- one tick
    def step(self) -> None:
        self._random_breakdowns()
        self._allocate()
        self._plan()
        before = {r.robot_id: r.pos for r in self.robots}
        for r in self.robots:
            self._advance(r)
        self._check(before)
        self.t += 1
        for r in self.robots:
            self._arrive(r)
        if self.battery:
            self._charge_and_check()
        if self.t % 50 == 0:
            self.res.forget_before(self.t - 1)

    def _free(self, r: Robot) -> bool:
        return r.phase in ("idle", "returning")

    def _allocate(self) -> None:
        if self.allocation == "external":
            return
        for task in list(self.pending):
            free = [r for r in self.robots if self._free(r)]
            if not free:
                return
            free = [r for r in free if self.can_afford(r, task.pick, task.drop)]
            if not free:
                continue                                # everyone free is charging: a later task may be shorter
            if self.allocation == "nearest":
                to_pick = self.dist.to(task.pick)
                robot = min(free, key=lambda r: (to_pick.get(r.pos, 10**9), r.robot_id))
            else:
                robot = min(free, key=lambda r: (r.free_since, r.robot_id))
            self.pending.remove(task)
            if task.released_at is not None:
                self.recovery_ticks.append(self.t - task.released_at)
                task.released_at = None
            task.robot, task.assigned, task.start = robot.robot_id, self.t, robot.pos
            robot.task, robot.phase = task, "to_pick"
            self._go(robot, task.pick)

    def can_afford(self, r: Robot, pick: Cell, drop: Cell) -> bool:
        """Enough charge for start -> pick -> drop -> home, with margin, keeping the reserve."""
        if self.battery is None:
            return True
        legs = [self.dist.between(r.pos, pick), self.dist.between(pick, drop), self.dist.between(drop, r.home)]
        if None in legs:
            return False
        need = sum(legs) * self.battery.margin * self.battery.per_move
        return r.battery - need >= self.battery.reserve

    def _go(self, r: Robot, target: Cell) -> None:
        # Don't stop or re-book here: other robots planned around this robot's current route (it may be passing
        # through a cell someone else booked for later). It keeps following that route until a new one is booked.
        r.target, r.needs_route, r.retry_at, r.failed_plans = target, True, self.t, 0

    def _plan(self) -> None:
        # Robots carrying out a task plan before robots going home: they have priority on the floor.
        order = sorted((r for r in self.robots if r.needs_route and r.retry_at <= self.t),
                       key=lambda r: (r.phase == "returning", r.robot_id))
        for r in order:
            t0 = time.perf_counter()
            path = plan(self.wh, self.res, self.dist, r.robot_id, r.pos, r.target, self.t)
            self.plan_ms.append((time.perf_counter() - t0) * 1000)
            if path is None:
                # Stay put (its cell is booked) and back off: 1, 2, 3 ... up to 6 ticks between attempts.
                self.plan_failures += 1
                r.failed_plans += 1
                r.retry_at = self.t + min(r.failed_plans, 6)
                if r.failed_plans >= 2 and r.resume_target is None and self._in_the_way(r):
                    self._step_aside(r)
                continue
            self.res.book(r.robot_id, path, self.t)
            r.route, r.route_start, r.needs_route, r.failed_plans = path, self.t, False, 0

    def _in_the_way(self, r: Robot) -> bool:
        return any(o.target == r.pos and o.needs_route for o in self.robots if o is not r)

    def _step_aside(self, r: Robot) -> None:
        """Move to the nearest cell nobody is heading for, then resume (see the deadlock note above)."""
        wanted = {o.target for o in self.robots if o.target is not None}
        seen, queue, tried = {r.pos}, deque([r.pos]), 0
        while queue and tried < 25:
            cell = queue.popleft()
            for nxt in self.wh.neighbors(cell):
                if nxt in seen:
                    continue
                seen.add(nxt)
                queue.append(nxt)
                if nxt in wanted or nxt in self.res.parked:
                    continue
                tried += 1
                path = plan(self.wh, self.res, self.dist, r.robot_id, r.pos, nxt, self.t)
                if path:
                    self.res.book(r.robot_id, path, self.t)
                    r.resume_target, r.target = r.target, nxt
                    r.route, r.route_start, r.needs_route = path, self.t, False
                    r.step_asides += 1
                    self.step_asides += 1
                    return

    def _advance(self, r: Robot) -> None:
        i = self.t + 1 - r.route_start
        if r.route and i < len(r.route):                # the booked route, even while waiting for a new one
            nxt = r.route[i]
            if nxt == r.pos:
                r.waits += 1
            else:
                r.moves += 1
                if self.battery:
                    r.battery -= self.battery.per_move
                    r.lowest_battery = min(r.lowest_battery, r.battery)
            r.pos = nxt

    def _check(self, before: dict[str, Cell]) -> None:
        cells = [r.pos for r in self.robots]
        if len(cells) != len(set(cells)):
            raise CollisionError(f"two robots in one cell at tick {self.t + 1}")
        after = {r.robot_id: r.pos for r in self.robots}
        for a in self.robots:
            for b in self.robots:
                if a.robot_id < b.robot_id and after[a.robot_id] == before[b.robot_id] \
                        and after[b.robot_id] == before[a.robot_id] and after[a.robot_id] != after[b.robot_id]:
                    raise CollisionError(f"{a.robot_id} and {b.robot_id} swapped at tick {self.t + 1}")

    def _arrive(self, r: Robot) -> None:
        arrived = not r.needs_route and r.target is not None and r.pos == r.target \
            and self.t >= r.route_start + len(r.route) - 1
        if r.phase == "broken":
            if self.t >= r.busy_until:                   # repaired: back to the dock, free for new work
                r.phase, r.free_since = "returning", self.t
                self._go(r, r.home)
            return
        if r.resume_target is not None:
            if arrived:                                  # stepped aside: now continue the real trip
                target, r.resume_target, r.failed_plans = r.resume_target, None, 0
                self._go(r, target)
            return
        if r.phase == "to_pick" and arrived:
            r.phase, r.busy_until = "picking", self.t + PICK_TICKS
        elif r.phase == "picking" and self.t >= r.busy_until:
            r.task.picked = self.t
            r.phase = "to_drop"
            self._go(r, r.task.drop)
        elif r.phase == "to_drop" and arrived:
            r.phase, r.busy_until = "dropping", self.t + DROP_TICKS
        elif r.phase == "dropping" and self.t >= r.busy_until:
            r.task.done = self.t
            self.finished.append(r.task)
            r.task, r.phase, r.free_since = None, "returning", self.t
            self._go(r, r.home)
        elif r.phase == "returning" and arrived:
            r.phase = "idle"

    # ---------------------------------------------------------------- running and results
    def run_until_done(self, max_ticks: int = 100_000) -> None:
        while self.pending or any(r.task for r in self.robots):
            if self.t >= max_ticks:
                raise TimeoutError(f"tasks still open after {max_ticks} ticks (gridlock?)")
            self.step()

    def stats(self) -> dict:
        done = self.finished
        n = max(len(done), 1)
        ideal = sum(self.dist.between(t.start, t.pick) + self.dist.between(t.pick, t.drop) for t in done)
        actual = sum((t.done - t.assigned) - PICK_TICKS - DROP_TICKS for t in done)
        return {
            "robots": len(self.robots), "allocation": self.allocation, "tasks": len(done), "ticks": self.t,
            "tasks_per_100_ticks": round(100 * len(done) / max(self.t, 1), 2),
            "mean_cycle_ticks": round(sum(t.done - t.assigned for t in done) / n, 1),
            "mean_wait_for_robot": round(sum(t.assigned - t.created for t in done) / n, 1),
            "travel_efficiency": round(ideal / max(actual, 1), 3),   # shortest possible travel / actual travel
            "moves": sum(r.moves for r in self.robots), "waits": sum(r.waits for r in self.robots),
            "plan_retries": self.plan_failures, "step_asides": self.step_asides, "replans": self.replans,
            "breakdowns": len(self.breakdowns), "tasks_retried": sum(1 for t in done if t.attempts),
            "mean_recovery_ticks": round(sum(self.recovery_ticks) / len(self.recovery_ticks), 1)
            if self.recovery_ticks else 0.0,
            "flat_batteries": sum(1 for _, _, why in self.breakdowns if why == "battery flat"),
            "lowest_battery": round(min(r.lowest_battery for r in self.robots), 1),
            "plans": len(self.plan_ms),
            "plan_ms_p50": round(sorted(self.plan_ms)[len(self.plan_ms) // 2], 3) if self.plan_ms else 0.0,
            "plan_ms_p95": round(sorted(self.plan_ms)[int(len(self.plan_ms) * 0.95)], 2) if self.plan_ms else 0.0,
        }


def random_tasks(wh: Warehouse, n: int, seed: int = 0) -> list[tuple[str, str]]:
    rng = random.Random(seed)
    racks, stations = sorted(wh.racks), sorted(wh.packing)
    return [(rng.choice(racks), rng.choice(stations)) for _ in range(n)]

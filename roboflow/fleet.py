"""
Multi-robot fleet simulation: dynamic task allocation, collision-free movement and failure recovery, tick by tick.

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

Failures, each recovered without losing a task or doing one twice:
    breakdown     break_down(): the robot stops where it stands and is an obstacle until repaired; then it heads
                  home and is back in service. Its task goes back to the front of the queue and the nearest free
                  robot takes it, starting again from the rack (a bin already on board is recovered by staff).
    battery       Battery(...) gives every robot a charge that each move uses and its charger refills. A robot only
                  takes a task it can finish and still get home from. A sudden fault (drain()) that leaves too
                  little charge to finish makes it hand the task back and head home; an empty battery strands it,
                  which is a breakdown.
    blocked cell  block(): a dropped box closes a floor cell until unblock(). Robots re-plan around it; one heading
                  for a pick face that got blocked switches to another face of the same rack.

After a breakdown or a new obstacle every robot re-plans from where it stands: other robots' booked routes may run
through the cell that just closed. Every tick also checks the task books: no task held by two robots, finished
twice, or lost (TaskAccountingError, never expected).

Traffic accounting: every tick a robot on its way somewhere either moves or is held up. A task's travel time is
split into the moves it took (task.moves; anything above task.ideal is a detour) and the ticks its robot was held
up waiting for other robots (task.held). Fleet.held_at counts held-up ticks per cell (where the jams are) and
Fleet.held_why per cause:
    destination occupied   another robot is standing on the rack face or station this one is heading for
    yielding               the booked route itself waits here, to let another robot through first
    re-planning            no route this tick (the way is booked up); trying again shortly
"""
import copy
import math
from collections import Counter, deque
import random
import time
from dataclasses import dataclass, field

from roboflow.grid import Cell, Warehouse
from roboflow.traffic import DistanceCache, Reservations, plan

PICK_TICKS = 2
DROP_TICKS = 2
QUEUE_NEAR = 4          # a robot whose packing station is taken waits this close to it, not where it stands


class CollisionError(AssertionError):
    pass


class TaskAccountingError(AssertionError):
    pass


@dataclass
class Battery:
    capacity: float = 600.0          # charge units; a full battery covers 600 moves
    per_move: float = 1.0
    charge_per_tick: float = 6.0     # on the robot's own charger: empty to full in 100 ticks
    reserve: float = 30.0            # a robot never takes a task that would leave it with less than this
    resume_at: float = 300.0         # below this a free robot goes to charge, and works again once back above it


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
    attempts: int = 0                   # robots that have started it
    failures: list[str] = field(default_factory=list)   # why earlier attempts were handed back
    returned_at: int | None = None      # tick it last went back to the queue (for recovery times)
    ideal: int = 0                      # shortest possible travel for the attempt that finished it
    moves: int = 0                      # moves its robot made on the way to the rack and on to the station
    held: int = 0                       # ticks its robot stood still on the way, held up by other robots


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
    moves: int = 0
    waits: int = 0
    charge: float = math.inf            # without a Battery, robots never run down
    repair_at: int = 0                  # while broken: back in service from this tick
    fault: str | None = None


class Fleet:
    def __init__(self, wh: Warehouse, robots: int = 10, allocation: str = "nearest", battery: Battery | None = None,
                 queue_near_station: bool = True):
        if robots > len(wh.chargers):
            raise ValueError(f"{robots} robots but only {len(wh.chargers)} chargers")
        if allocation not in ("nearest", "first_free", "external"):
            raise ValueError("allocation must be 'nearest', 'first_free' or 'external'")
        # Its own copy of the floor, so obstacles dropped in this simulation don't leak into others.
        wh = copy.copy(wh)
        wh.obstacles = set(wh.obstacles)
        self.wh, self.allocation, self.battery = wh, allocation, battery
        self.res, self.dist = Reservations(), DistanceCache(wh)
        self.t = 0
        self.robots = [Robot(f"R{i + 1}", c, c) for i, c in enumerate(list(wh.chargers.values())[:robots])]
        for r in self.robots:
            self.res.park(r.robot_id, r.pos, 0)
            if battery:
                r.charge = battery.capacity
        self.pending: list[Task] = []
        self.finished: list[Task] = []
        self.returned: list[Task] = []      # external allocation: handed-back tasks for the driver to report
        self.failures: list[dict] = []      # every failure: tick, kind, robot, task
        self.recovery_ticks: list[int] = [] # handed back -> taken by another robot
        self.plan_failures = 0
        self.step_asides = 0
        self.plan_ms: list[float] = []
        self.held_at: Counter[Cell] = Counter()          # cell -> ticks robots spent held up there
        self.held_why: Counter[str] = Counter()          # cause -> held-up ticks (see the module docstring)
        self.plan_ms_found: list[float] = []             # planner time of the plans that found a route
        self.queue_near_station = queue_near_station
        self.submitted = 0
        self._next_id = 1

    # ---------------------------------------------------------------- input
    def submit(self, rack: str, destination: str) -> Task:
        task = Task(self._next_id, rack, destination, self.wh.pick_face(rack), self.wh.packing[destination], self.t)
        self._next_id += 1
        self.submitted += 1
        self.pending.append(task)
        return task

    def free_robots(self) -> list[Robot]:
        return [r for r in self.robots if self._free(r)]

    def assign(self, robot_id: str, rack: str, destination: str, ref: int | None = None) -> Task:
        """Give a free robot a task chosen outside the simulation (allocation='external')."""
        robot = self._robot(robot_id)
        if not self._free(robot):
            raise ValueError(f"{robot_id} is busy")
        # A face with a broken robot on it still works: this robot waits there until the broken one is moved.
        pick = self._pick_cell(rack) or next(iter(self.wh.pick_faces(rack)), None)
        if pick is None:
            raise ValueError(f"every pick face of rack {rack} is blocked")
        task = Task(self._next_id, rack, destination, pick, self.wh.packing[destination], self.t, ref=ref)
        self._next_id += 1
        self._start(robot, task)
        return task

    # ---------------------------------------------------------------- failures
    def break_down(self, robot_id: str, repair_ticks: int = 150, reason: str = "breakdown") -> None:
        """The robot stops where it stands until repaired; its task goes back to the queue."""
        r = self._robot(robot_id)
        if r.phase == "broken":
            return
        self.failures.append({"tick": self.t, "kind": reason, "robot": robot_id,
                              "task": r.task.task_id if r.task else None})
        if r.task:
            self._hand_back(r, reason)
        r.phase, r.repair_at, r.fault = "broken", self.t + repair_ticks, reason
        r.target, r.resume_target, r.needs_route = r.pos, None, False
        self._replan_all()

    def drain(self, robot_id: str, amount: float) -> None:
        """A battery fault: the robot suddenly loses `amount` charge (checked at the end of the next tick)."""
        r = self._robot(robot_id)
        r.charge = max(0.0, r.charge - amount)

    def block(self, cell: Cell) -> None:
        """A dropped box closes a floor cell. Robots heading for it pick another goal; everyone re-plans."""
        if any(r.pos == cell for r in self.robots):
            raise ValueError(f"a robot is standing on {cell}")
        self.wh.block(cell)
        self.dist = DistanceCache(self.wh)               # floor distances changed
        for r in self.robots:
            if r.target != cell:
                continue
            if r.resume_target is not None:              # was stepping aside there: just resume the trip
                r.target, r.resume_target = r.resume_target, None
            elif r.phase == "to_pick":
                face = self._pick_cell(r.task.rack)
                if face is None:                         # the rack can't be reached right now
                    self.failures.append({"tick": self.t, "kind": "pick face blocked", "robot": r.robot_id,
                                          "task": r.task.task_id})
                    self._hand_back(r, "pick face blocked")
                    r.phase, r.free_since = "returning", self.t
                    r.target = r.home
                else:
                    r.task.pick = r.target = face
        self._replan_all()

    def unblock(self, cell: Cell) -> None:
        self.wh.unblock(cell)
        self.dist = DistanceCache(self.wh)

    def _hand_back(self, r: Robot, reason: str) -> None:
        task, r.task = r.task, None
        task.failures.append(reason)
        task.robot, task.picked, task.returned_at = None, None, self.t
        if self.allocation == "external":
            self.returned.append(task)                   # the driver reports it to the backend
        else:
            self.pending.insert(0, task)                 # front of the queue: it has waited long enough

    def _replan_all(self) -> None:
        """Everyone stops where they stand and plans again: booked routes may cross a cell that just closed."""
        for r in self.robots:
            self.res.release(r.robot_id, self.t)
            self.res.park(r.robot_id, r.pos, self.t)
            r.route, r.route_start = [r.pos], self.t
            if r.phase != "broken" and r.target is not None and (r.needs_route or r.pos != r.target):
                r.needs_route, r.retry_at, r.failed_plans = True, self.t, 0

    # ---------------------------------------------------------------- one tick
    def step(self) -> None:
        self._allocate()
        self._plan()
        before = {r.robot_id: r.pos for r in self.robots}
        for r in self.robots:
            self._advance(r)
        self._check(before)
        self._count_traffic(before)
        self.t += 1
        for r in self.robots:
            self._arrive(r)
        if self.battery:
            for r in self.robots:
                self._power(r)
        self._check_tasks()
        if self.t % 50 == 0:
            self.res.forget_before(self.t - 1)

    def _count_traffic(self, before: dict[str, Cell]) -> None:
        for r in self.robots:
            if r.phase not in ("to_pick", "to_drop", "returning"):
                continue                                 # picking, dropping, idle or broken: not travelling
            moved = r.pos != before[r.robot_id]
            if not moved:
                self.held_at[r.pos] += 1
                park = self.res.parked.get(r.target)
                if park and park[0] != r.robot_id and r.needs_route:
                    self.held_why["destination occupied"] += 1
                elif r.needs_route:
                    self.held_why["re-planning"] += 1
                else:
                    self.held_why["yielding"] += 1
            if r.task is not None and r.phase != "returning":
                if moved:
                    r.task.moves += 1
                else:
                    r.task.held += 1

    def _robot(self, robot_id: str) -> Robot:
        return next(r for r in self.robots if r.robot_id == robot_id)

    def _free(self, r: Robot) -> bool:
        if self.battery and r.charge < self.battery.resume_at:
            return False                                 # heading to the charger or charging
        return r.phase in ("idle", "returning")

    def _pick_cell(self, rack: str) -> Cell | None:
        """A pick face of the rack that isn't blocked and has no broken robot on it."""
        broken = {r.pos for r in self.robots if r.phase == "broken"}
        return next((c for c in self.wh.pick_faces(rack) if c not in broken), None)

    def _can_take(self, r: Robot, pick: Cell, drop: Cell) -> bool:
        """Enough charge to reach the rack, deliver and get back to the charger, with the reserve left over."""
        if not self.battery:
            return True
        b = self.battery
        manhattan = sum(abs(a[0] - z[0]) + abs(a[1] - z[1]) for a, z in ((r.pos, pick), (pick, drop), (drop, r.home)))
        if r.charge - manhattan * b.per_move < b.reserve:
            return False                                 # can't make it even in a straight line: skip the search
        legs = (self.dist.between(r.pos, pick), self.dist.between(pick, drop), self.dist.between(drop, r.home))
        if None in legs:
            return False
        return r.charge - sum(legs) * b.per_move >= b.reserve

    def _start(self, robot: Robot, task: Task) -> None:
        task.robot, task.assigned, task.start = robot.robot_id, self.t, robot.pos
        task.ideal = (self.dist.between(robot.pos, task.pick) or 0) + (self.dist.between(task.pick, task.drop) or 0)
        task.moves = task.held = 0                       # count the attempt that finishes it
        task.attempts += 1
        if task.returned_at is not None:
            self.recovery_ticks.append(self.t - task.returned_at)
            task.returned_at = None
        robot.task, robot.phase = task, "to_pick"
        self._go(robot, task.pick)

    def _allocate(self) -> None:
        if self.allocation == "external":
            return
        for task in list(self.pending):
            free = [r for r in self.robots if self._free(r)]
            if not free:
                return
            pick = self._pick_cell(task.rack)
            if pick is None:
                continue                                 # every pick face blocked: wait for it to clear
            free = [r for r in free if self._can_take(r, pick, task.drop)]
            if not free:
                continue                                 # nobody has the charge for this one yet
            if self.allocation == "nearest":
                to_pick = self.dist.to(pick)
                robot = min(free, key=lambda r: (to_pick.get(r.pos, 10**9), r.robot_id))
            else:
                robot = min(free, key=lambda r: (r.free_since, r.robot_id))
            self.pending.remove(task)
            task.pick = pick
            self._start(robot, task)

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
                if self.queue_near_station and self._station_taken(r) and self._queue_near(r):
                    continue
                if r.failed_plans >= 2 and r.resume_target is None and self._in_the_way(r):
                    self._step_aside(r)
                continue
            self.plan_ms_found.append(self.plan_ms[-1])
            self.res.book(r.robot_id, path, self.t)
            r.route, r.route_start, r.needs_route, r.failed_plans = path, self.t, False, 0

    def _station_taken(self, r: Robot) -> bool:
        park = self.res.parked.get(r.target)
        return (r.phase == "to_drop" and r.resume_target is None and park is not None and park[0] != r.robot_id
                and (self.dist.between(r.pos, r.target) or 0) > QUEUE_NEAR)

    def _queue_near(self, r: Robot) -> bool:
        """Drive to a free cell close to the taken station and wait there (instead of blocking an aisle)."""
        to_goal = self.dist.to(r.target)
        wanted = {o.target for o in self.robots if o.target is not None} | {o.pos for o in self.robots}
        spots = sorted((d, c) for c, d in to_goal.items()
                       if 2 <= d <= QUEUE_NEAR and c not in wanted and c not in self.res.parked
                       and self.wh.kind(c) == ".")
        for _, cell in spots[:12]:
            path = plan(self.wh, self.res, self.dist, r.robot_id, r.pos, cell, self.t)
            if path:
                self.res.book(r.robot_id, path, self.t)
                r.resume_target, r.target = r.target, cell
                r.route, r.route_start, r.needs_route = path, self.t, False
                return True
        return False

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
                    r.charge -= self.battery.per_move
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

    def _check_tasks(self) -> None:
        held = [r.task.task_id for r in self.robots if r.task]
        done = [t.task_id for t in self.finished]
        waiting = {t.task_id for t in self.pending}
        if len(held) != len(set(held)):
            raise TaskAccountingError(f"a task is held by two robots at tick {self.t}")
        if len(done) != len(set(done)):
            raise TaskAccountingError(f"a task was finished twice by tick {self.t}")
        if set(done) & (set(held) | waiting) or set(held) & waiting:
            raise TaskAccountingError(f"a task is in two places at once at tick {self.t}")
        if self.allocation != "external" and len(done) + len(held) + len(waiting) != self.submitted:
            raise TaskAccountingError(f"a task went missing at tick {self.t}")

    def _power(self, r: Robot) -> None:
        """Charge on the charger; hand back a task the battery can no longer finish; strand on empty."""
        b = self.battery
        if r.phase == "broken":
            return
        if r.charge <= 0:
            self.break_down(r.robot_id, reason="battery empty")
            return
        if r.pos == r.home and r.phase == "idle":
            r.charge = min(b.capacity, r.charge + b.charge_per_tick)
            return
        if r.task is None:
            return
        rest = [r.task.pick, r.task.drop] if r.phase in ("to_pick", "picking") else [r.task.drop]
        legs, here = 0, r.pos
        for stop in rest + [r.home]:
            legs += self.dist.between(here, stop) or 0
            here = stop
        if r.charge < legs * b.per_move:
            self.failures.append({"tick": self.t, "kind": "low battery", "robot": r.robot_id,
                                  "task": r.task.task_id})
            self._hand_back(r, "low battery")
            r.phase, r.free_since = "returning", self.t
            r.resume_target = None
            self._go(r, r.home)

    def _arrive(self, r: Robot) -> None:
        if r.phase == "broken":
            if self.t >= r.repair_at:                    # repaired (and recharged): back to the charger
                r.phase, r.fault, r.free_since = "returning", None, self.t
                if self.battery:
                    r.charge = self.battery.capacity
                self._go(r, r.home)
            return
        arrived = not r.needs_route and r.target is not None and r.pos == r.target \
            and self.t >= r.route_start + len(r.route) - 1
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
        ideal = sum(t.ideal for t in done)
        actual = sum((t.done - t.assigned) - PICK_TICKS - DROP_TICKS for t in done)
        return {
            "robots": len(self.robots), "allocation": self.allocation, "tasks": len(done), "ticks": self.t,
            "tasks_per_100_ticks": round(100 * len(done) / max(self.t, 1), 2),
            "mean_cycle_ticks": round(sum(t.done - t.assigned for t in done) / n, 1),
            "mean_wait_for_robot": round(sum(t.assigned - t.created for t in done) / n, 1),
            "travel_efficiency": round(ideal / max(actual, 1), 3),   # shortest possible travel / actual travel
            "moves": sum(r.moves for r in self.robots), "waits": sum(r.waits for r in self.robots),
            "plan_retries": self.plan_failures, "step_asides": self.step_asides,
            "plan_ms_p95": round(sorted(self.plan_ms)[int(len(self.plan_ms) * 0.95)], 2) if self.plan_ms else 0.0,
            "failures": len(self.failures),
            "tasks_retried": sum(1 for t in done if t.attempts > 1),
            "mean_recovery_ticks": round(sum(rec) / len(rec), 1) if (rec := self.recovery_ticks) else 0.0,
            "max_recovery_ticks": max(self.recovery_ticks, default=0),
        }


def random_tasks(wh: Warehouse, n: int, seed: int = 0) -> list[tuple[str, str]]:
    rng = random.Random(seed)
    racks, stations = sorted(wh.racks), sorted(wh.packing)
    return [(rng.choice(racks), rng.choice(stations)) for _ in range(n)]

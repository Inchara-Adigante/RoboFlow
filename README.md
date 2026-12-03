# RoboFlow

[![CI](https://github.com/Inchara-Adigante/RoboFlow/actions/workflows/ci.yml/badge.svg)](https://github.com/Inchara-Adigante/RoboFlow/actions/workflows/ci.yml)

**An intelligent warehouse robot simulator.** Autonomous robots receive tasks, plan efficient routes with A\*,
avoid racks, obstacles and each other, and carry inventory between storage racks and packing stations, coordinated by
a backend with REST APIs, Redis task queues and PostgreSQL persistence.

> **Status: in progress.** The 50 × 50 warehouse, A\* routing, the task backend (REST API, Redis queue, PostgreSQL),
> a 10-robot fleet with dynamic allocation and collision-free traffic, and failure recovery (breakdowns, low battery,
> blocked aisles) are built, tested and benchmarked. Monitoring is next (see the [roadmap](#roadmap)).

## Targets

| Target | Status |
|---|---|
| **10 concurrent autonomous robots** across a **50 × 50 grid** | ✅ 10 robots, collision-free (checked every tick), deadlocks broken by stepping aside |
| **A\* pathfinding and obstacle avoidance** | ✅ 0.15 ms per route on the 50 × 50 grid |
| **Dynamic task allocation** (each task goes to the best free robot) | ✅ nearest free robot, including robots on their way home |
| **100 concurrent task requests** through the REST API | ✅ ~405 requests/s, p95 265 ms, 0 errors, every task stored and queued once |
| **Redis task queues**, **PostgreSQL persistence**, **Docker deployment** | ✅ Redis leased queue · PostgreSQL persistence · Docker Compose |
| **Failure recovery** (breakdowns, low battery, blocked aisles) | ✅ every task finished exactly once; a failed robot's task is picked up again in 0.11 s (reported) or 2.2 s (robot went silent) |
| **Benchmarks:** response latency, task throughput, failure recovery | ✅ Routing · latency and throughput · fleet scaling · failure recovery |

## Architecture

```mermaid
flowchart LR
    C["Clients<br/>(WMS, operators,<br/>load tests)"] -->|"REST: create task,<br/>status, routes"| API["FastAPI<br/>backend"]
    API -->|enqueue| Q[("Redis<br/>task queue +<br/>live robot state")]
    Q -->|next task| S["Scheduler<br/>dynamic allocation"]
    S -->|assign| R["10 simulated robots<br/>A* routes · collision-free moves"]
    R -->|position, done, failed| Q
    S -->|"retry on failure"| Q
    API --> DB[("PostgreSQL<br/>tasks, events,<br/>benchmark results")]
    S --> DB
    G["50 × 50 warehouse<br/>racks · aisles · stations"] --- R
```

All of it runs in Docker Compose (API, Redis, PostgreSQL). The robots are simulated (`roboflow/fleet.py`), either
allocated inside the simulation or driven through the REST API like real robots would be.

## Traffic control

With many robots, a shortest path isn't enough: two robots must never be in the same cell at the same moment, or
swap places head-on. `roboflow/traffic.py` plans in **space and time** (space-time A\* with a reservation table):

- Each tick a robot moves to a neighbouring cell or waits. Before moving it plans a route through (cell, tick)
  states and **books** every one of them; later robots plan around those bookings.
- **Vertex conflicts** (same cell, same tick) and **swap conflicts** (exchanging cells head-on) are impossible by
  construction; a robot that has arrived **parks**, and its cell is blocked for later ticks.
- A robot only takes its goal at a tick after which nobody else has booked that cell, because it will stay there.
- The heuristic is the exact distance on the empty floor (one breadth-first search per goal, cached), so the search
  goes straight for the goal and only explores around other robots.

Planning robots one after another (prioritized planning) is fast but not complete: a robot stuck behind another in a
dead end gets no route yet. It simply waits and plans again on the next tick.

## Fleet simulation

![10 robots sharing the aisles of the 50 x 50 warehouse](docs/images/fleet.gif)

*10 robots on the 50 × 50 warehouse, a new task every 9 ticks (`python scripts/animate_fleet.py`). Hollow: driving
empty; filled: carrying a bin. The collision check runs on every frame.*

`roboflow/fleet.py` runs the whole fleet tick by tick. A task means: drive to the rack's pick face, pick (2 ticks),
drive to the packing station, drop (2 ticks), head back to the charger.

- **Dynamic allocation.** Waiting tasks, oldest first, go to a free robot (idle, or on its way home): the
  **nearest** one by exact floor distance, or the one free the longest (`first_free`, the baseline).
- **Collision check every tick.** If two robots ever shared a cell or swapped places, the simulation would stop
  with `CollisionError`. In every run so far: none.
- **Deadlock breaking.** Two robots can each wait for the other's cell, for example R6 on station P1 needing the
  pick face where R4 stands, while R4 needs P1. A robot whose plan keeps failing while it stands where another robot
  is heading **steps aside** to the nearest free cell, then continues. Before this, 2 of 3 configurations gridlocked;
  after it, all 15 seeded runs (5, 10 and 10-first-free robots x 5 seeds, 200 tasks each) finish.
- **Cheap retries.** If another robot is standing on the goal, planning fails immediately instead of searching, and
  a robot that can't plan backs off 1-6 ticks. That took 200 tasks with 5 robots from 355 s to 0.5 s.

The simulation also found two real bugs:

- **Name clash.** Racks are named like spreadsheet cells, so rack C6 had the same name as charger C6, and a robot
  sent to rack C6 drove to the charger. Chargers are now CH1-CH10, and layouts with clashing names are rejected.
- **A collision**, caught by the every-tick check. R2 was passing through (8, 14) on its way home when it was given a
  task whose pick face was exactly that cell; it stopped there, inside a cell R1 had booked for a later tick. Rule
  since then: a robot keeps following its booked route until a new route is booked, so its bookings always describe
  where it will really be. A 40-run stress test (5 and 10 robots, both allocation strategies, batch and streaming
  arrivals) finishes with 0 collisions and 0 gridlocks.

### Fleet benchmarks

`python scripts/benchmark_fleet.py` (raw numbers in [docs/fleet_benchmark.json](docs/fleet_benchmark.json)):

**Scaling**: 200 tasks queued at once, mean of 3 seeds.

| Robots | Tasks / 100 ticks | vs. 1 robot | Mean task time (ticks) | Travel efficiency |
|---:|---:|---:|---:|---:|
| 1 | 1.11 | 1.0× | 90.0 | 1.00 |
| 2 | 2.14 | 1.9× | 92.9 | 0.97 |
| 5 | 4.84 | 4.4× | 102.1 | 0.88 |
| 10 | 7.89 | **7.1×** | 123.6 | 0.71 |

Travel efficiency is the shortest possible route divided by the route actually driven. With 10 robots, robots spend
more time yielding and queueing at the 6 packing stations, which is why 10 robots are 7.1×, not 10×, one robot.

**Allocation**: 10 robots, tasks arriving over time, mean of 3 seeds.

| New task every | Allocation | Mean task time (ticks) | Tasks / 100 ticks |
|---:|---|---:|---:|
| 24 ticks | longest-free robot | 101.7 | 4.12 |
| 24 ticks | **nearest free robot** | **80.1 (−21%)** | 4.13 |
| 16 ticks | longest-free robot | 104.6 | 6.14 |
| 16 ticks | **nearest free robot** | **92.0 (−12%)** | 6.14 |

Throughput is set by how fast tasks arrive; the nearest-robot rule makes each task finish sooner. Its advantage
shrinks under heavier load, when fewer robots are free to choose from.

**Live**: 10 simulated robots, 200 tasks through the real backend (tasks created with `POST /tasks`, claimed from the
Redis queue with `POST /robots/{id}/claim`, reported with `POST /tasks/{id}/complete`): all 200 completed in
PostgreSQL, each recorded against the robot that did it, queue empty afterwards. 1.76 s wall time, 632 API calls.

## Failure recovery

Robots break down, run low on battery, and find aisles blocked. None of it may lose a task or get one done twice.

| Failure | What happens |
|---|---|
| **Breakdown** | The robot stops where it stands and is an obstacle until repaired, then heads home and is back in service. Its task goes to the front of the queue and the nearest free robot takes it, starting again from the rack. |
| **Low battery** (optional `Battery`) | Every move uses charge; the robot's own charger refills it. A robot only takes a task it can finish *and* still get home from, and charges back up to half before working again. A sudden battery fault that leaves too little to finish makes it hand the task back and head home; an empty battery strands it, which counts as a breakdown. |
| **Blocked aisle** | A dropped box closes a floor cell. Every robot re-plans around it; a robot heading for a pick face that got blocked switches to the rack's other face, and a task whose rack is cut off waits until the box is cleared. |
| **Robot goes silent** (live backend) | Working robots renew a short lease with heartbeats (`POST /tasks/{id}/heartbeat`). A silent robot's lease runs out, the sweeper requeues the task and another robot claims it. When the silent robot comes back, its heartbeat is refused, so it can't carry on with a task someone else now has. |

After a breakdown or a new obstacle, every robot re-plans from where it stands, because others' booked routes may
run through the cell that just closed. Next to the every-tick collision check, the simulation now also checks the
task books every tick: no task held by two robots, finished twice, or missing (`TaskAccountingError`). It has never
fired. `roboflow/chaos.py` injects failures at random from a seed, so every failure run can be replayed exactly.

**Simulated** (`python scripts/benchmark_fleet.py --only recovery`): 10 robots, 200 tasks queued at once, mean of 3
seeds. Breakdowns are repaired after 150 ticks, boxes cleared after 120. Recovery time is the time from a task being
handed back to another robot taking it.

| Scenario | Failures per run | Tasks retried | Tasks / 100 ticks | Recovery (ticks): median / p95 | Lost | Done twice |
|---|---:|---:|---:|---:|---:|---:|
| No failures | 0 | 0 | 7.89 | – | 0 | 0 |
| Breakdowns, one every ~60 ticks | 56 | 42 | 5.82 | 10.5 / 150 | 0 | 0 |
| A box dropped every ~40 ticks | 0.3 | 0.3 | 7.64 | 124 / 124 | 0 | 0 |
| Battery, no faults | 0 | 0 | 5.36 | – | 0 | 0 |
| Battery faults, one every ~80 ticks | 82 | 39 | 4.77 | 9 / 62 | 0 | 0 |
| All three at once | 121 | 63 | 3.95 | 12 / 150 | 0 | 0 |

Reading the numbers:

- **Most handed-back tasks are taken again within ~10 ticks**, about a tenth of a task. They go to the front of the
  queue, so the next robot to free up takes them.
- **The slow cases are a robot that broke down on the task's own pick face.** 690 of the 1,050 racks have only one
  pick face, so the task waits until the broken robot is repaired and moved (the p95 of 150 ticks is the repair time).
- **Dropped boxes rarely cost a task**: robots detour, at 3% lower throughput. In 1 of 3 runs a box landed on a
  rack's only pick face, and that task waited for the box to be cleared.
- **Charging itself is the biggest cost** (7.89 → 5.36 tasks per 100 ticks), not the faults on top of it.

**Live** (`python scripts/benchmark_fleet.py --only live_recovery`): 10 simulated robots doing 200 tasks through the
real API, one tick = 10 ms. Working robots send a heartbeat every 25 ticks on a 2 s lease; the sweeper runs every
0.25 s. About every 120 ticks a working robot breaks down: every other one reports it (`POST /tasks/{id}/fail`),
the rest go silent.

| Result | |
|---|---|
| Breakdowns | 15 (8 reported, 7 silent) |
| Task claimed again after a **reported** failure | median **0.11 s**, max 0.42 s |
| Task claimed again after a robot **went silent** | median **2.17 s**, max 2.45 s (the 2 s lease, then the next sweep) |
| Silent robots that came back after repair and tried to resume their old task | 7 of 7 refused |
| Tasks in PostgreSQL afterwards | **200 of 200 completed, 0 lost, 0 completed twice**; 11 needed a second robot |

**What the live recovery run found.** Its first attempt never finished: one task was "queued" in PostgreSQL but in
neither Redis queue, so no robot could ever claim it. The sweeper put an expired task back into Redis *before*
marking it queued in the database. A robot claiming in that gap found the database still saying "assigned to the
silent robot", treated the task as not claimable, and dropped it from Redis. Now the database is updated first and
the task only becomes claimable afterwards; a regression test claims in the middle of a sweep.

## Tasks

A task is an inventory move: pick from a rack, deliver to a packing station. PostgreSQL is the source of truth for
every task's state and history.

| Endpoint | What it does |
|---|---|
| `POST /tasks` | Queue a task (`rack`, `destination`, `priority` 1–5). Validated against the warehouse, with its A\* route length estimated. Send a `request_id` to retry safely: the task is created once |
| `GET /tasks?status=` | Open work, most urgent first |
| `GET /tasks/{id}` | A task with its full event history |
| `POST /tasks/{id}/cancel` | Cancel a task that no robot has started yet |

### Robots and the Redis queue

| Endpoint | What it does |
|---|---|
| `POST /robots/{id}/claim?lease_seconds=30` | A free robot gets the most urgent task (oldest first within a priority), leased to it; 204 if there's none |
| `POST /tasks/{id}/heartbeat` | The robot holding the task renews its lease while working; 409 once the lease is gone (the task may be with another robot) |
| `POST /tasks/{id}/complete` | The robot holding the task finished it |
| `POST /tasks/{id}/fail` | The robot couldn't finish; the task is retried by the next free robot, up to 3 attempts in total |
| `POST /maintenance/requeue-expired` | Sweep now: tasks whose robot went silent past its lease go back to the front of their priority (the API also sweeps by itself every 5 s) |
| `GET /queue` | Redis queue depth (ready, leased) and task counts by status |
| `GET /health` · `GET /ready` | Liveness; readiness checks PostgreSQL and Redis and answers 503 naming whichever is down |

How the queue stays correct:

- **One robot per task.** Claiming is a single Lua script in Redis (take the best ready task, move it to the leased
  set), so concurrent claims can't hand out the same task. Tested with 50 robots claiming 200 tasks at once: every task
  exactly once.
- **No lost work.** A claimed task is leased, not removed. A working robot renews its lease with heartbeats, so the
  lease can be short. If the robot crashes, the lease expires and the task is requeued; a robot that reports back
  after losing its lease is refused, so the task is never done twice.
- **PostgreSQL is the source of truth.** A task is saved before it's queued. If Redis is down when a task arrives, or
  Redis loses its data, the queue is rebuilt from the database on startup.
- **Recovery runs by itself.** A background sweeper requeues expired leases every few seconds, and keeps running
  through a temporary outage. It marks a task queued in PostgreSQL before making it claimable in Redis (see
  [what the live recovery run found](#failure-recovery)).

The database rejects impossible states on its own: a finished task must have a finish time, and an assigned task
must name its robot. Every status change is written to `task_events`, the trail used later for throughput and
recovery benchmarks. Connections come from a pool (up to 20), so many concurrent requests share connections.

## The warehouse

Layouts are plain text, so a new warehouse is one file. The default,
[layouts/warehouse_50x50.txt](layouts/warehouse_50x50.txt) (generated by `scripts/make_layout.py`), is sized for
10 robots:

| | |
|---|---|
| Grid | 50 × 50 cells, 1,445 of them drivable |
| Storage | 1,050 rack cells in 2-wide columns with 1-cell aisles and cross-aisles every 7 rows |
| Stations | 6 packing stations along the bottom wall, 10 charging docks (one per robot) on the right wall |
| Obstacles | 5 building pillars in the staging area, plus temporary obstacles at runtime |

A smaller demo layout ([layouts/small.txt](layouts/small.txt), 10 × 20) is used for examples and tests:

```
....................      .  floor / aisle
.##.##.##.##.##.##..      #  storage rack (named like spreadsheet cells: B2, C3, ...)
.##.##.##.##.##.##..      X  wall or pillar
....................      P  packing station (P1, P2, ...)
.##.##.##.##.##.##..      C  charging dock (CH1, CH2, ...)
.##.##.##.##.##.##..
....................
.......X......X.....
....................
C..C.....P....P....P
```

Robots move one cell at a time (up, down, left, right). They pick from a rack's *pick face*, the free aisle cell
next to it. Temporary obstacles (a dropped box, a cleaning crew) can block any floor cell. Layouts are validated:
ragged rows, unknown cells, no packing station, or racks nobody can reach are rejected with a clear message.

## Routing with A\*

`POST /routes` plans the cheapest route between two places (a rack, a packing station or a charger) around racks,
walls and temporary obstacles. Example on the demo layout, charger CH1 to rack R2 (26 moves, 1 turn):

```
*****************G..      S  start (charger CH1)
*##.##.##.##.##.##..      G  goal (the aisle cell in front of rack R2)
*##.##.##.##.##.##..      *  route
*...................
*##.##.##.##.##.##..
*##.##.##.##.##.##..
*...................
*......X......X.....
*...................
S..C.....P....P....P
```

- **Always a shortest route.** The heuristic (Manhattan distance) never overestimates, and a test checks A\* against
  brute-force breadth-first search on 300 random warehouses.
- **Fewer turns when asked.** With `turn_cost` > 0 the search also tracks the robot's heading and picks, among the
  shortest routes, the one with fewer turns: real robots slow down to turn.
- **Detours.** Temporary obstacles and an `avoid` list (cells another robot is using) are routed around; if the goal
  is cut off, the API answers 409 instead of hanging.

**Speed on the 50 × 50 warehouse:** every rack to every packing station, 6,300 routes
(`python scripts/benchmark_routes.py`):

| Algorithm | Time per route | Cells explored (mean) | Moves (mean / max) |
|---|---:|---:|---:|
| **A\*** | **0.15 ms** | **44** | 43.1 / 91 |
| A\* with turn cost 1 | 0.31 ms | 72 | 43.1 / 91 |
| Dijkstra (same code, no heuristic) | 2.6 ms | 977 | 43.1 / 91 |

At 0.15 ms per route, re-planning for 10 robots after every move costs about 1.5 ms.

**Scaling check** on a 301 × 301 warehouse (90,601 cells, ~44% racks), corner to corner, median of 5 runs:

| Algorithm | Cells explored | Time | Route |
|---|---:|---:|---:|
| **A\*** | **595** | **2 ms** | 594 moves |
| Dijkstra (same code, no heuristic) | 50,585 | 160 ms | 594 moves |
| A\* with turn cost 2 | 892 | 4 ms | 594 moves, 1 turn |

The heuristic points the search straight at the goal: 85× fewer cells explored for the same optimal route.

## Backend benchmarks

`python scripts/load_test.py` starts the API (uvicorn, 1 worker) against a scratch PostgreSQL database and Redis,
then measures. Results on a 4-CPU machine with the load generator on the same machine (median of 3 runs; raw numbers
in [docs/load_test_results.json](docs/load_test_results.json)):

| Benchmark | Result |
|---|---|
| **Task intake:** 1,000 `POST /tasks` from **100 concurrent clients** | **~405 requests/s**; latency p50 218 ms, p95 265 ms, p99 283 ms; **0 errors** |
| Afterwards | All 1,000 tasks in PostgreSQL and in the Redis queue, **each exactly once** |
| **Robot throughput:** 10 robots claim and complete until the queue is empty | **~195 tasks/s**; claim + complete p50 50 ms; 1,000 completed, **0 duplicates** |
| Single request, no load | `POST /tasks` 3.6 ms, claim 2.8 ms, complete 3.3 ms |

Reading the numbers: one request costs ~3.6 ms; under load, the latency is queueing. 100 clients sharing ~400
requests/s wait ~250 ms each (Little's law), which is what the p50–p95 show. More server processes raise throughput
(4 workers: ~580 requests/s, p95 137 ms), but in this environment the multi-process mode added a fixed ~44 ms to
every request, even `/health`; that's a deployment setting to tune, not application logic.

**What the load test found.** The first run deadlocked: requests timed out after 30 s waiting for a database
connection. Each endpoint held its connection in a FastAPI `yield` dependency, whose cleanup runs on the same
40-thread pool. With 100 concurrent requests, all 40 threads were waiting for one of the 20 connections, and the
connections could only be returned by cleanups that had no thread to run on. The fix: every endpoint borrows a
connection only around its own database calls (`with pool.connection()`), and returns it before responding. Two
tests now fire 100 concurrent requests on every CI run: 100 different tasks, and 100 retries of the same request
(one task created, 99 get it back).

Failure-recovery benchmarks are under [Failure recovery](#failure-recovery). Still planned: routing efficiency
under traffic.

## Roadmap

| Stage | Scope | Status |
|---|---|---|
| **0. Setup** | Project structure, API skeleton, Docker Compose (API, Redis, PostgreSQL), CI | ✅ Done |
| **1. Warehouse + A\*** | 50 × 50 grid with racks, pick faces, packing and charging stations; A\* routing around obstacles | ✅ Done |
| **2. Task backend** | REST API for tasks, Redis leased queue, PostgreSQL persistence, readiness, automatic recovery of silent robots' tasks, load test with 100 concurrent clients | ✅ Done |
| **3. Robots + allocation** | 10 concurrent simulated robots; dynamic allocation to the nearest free robot; space-time reservations so robots never collide; deadlock breaking; fleet driven through the live backend; scaling and allocation benchmarks | ✅ Done |
| **4. Failure recovery** | Breakdowns, low battery and blocked aisles; tasks retried by another robot, never lost or done twice (checked every tick); lease heartbeats; recovery benchmarks, simulated and through the live backend | ✅ Done |
| **5. Benchmarks + monitoring** | Routing-under-traffic benchmarks, live metrics | Next |

## Run it

```bash
make venv      # virtualenv + dependencies
python scripts/migrate.py --reset   # create the PostgreSQL database (DATABASE_URL, default postgresql:///roboflow)
make run       # API on http://localhost:8000/docs
make test      # 97 tests (needs PostgreSQL and Redis running)
```

Or with Docker: `docker compose up --build` starts the API with Redis and PostgreSQL. The API container applies
the migrations on start and reports healthy once `/ready` sees both services.

```bash
python scripts/benchmark_routes.py     # routing benchmark on the 50 x 50 warehouse
python scripts/load_test.py            # 1,000 task requests from 100 concurrent clients, then 10 robots
python scripts/benchmark_fleet.py      # fleet scaling, allocation, failure recovery, and 10 robots through the live backend
pip install -r requirements-dev.txt && python scripts/animate_fleet.py   # regenerate docs/images/fleet.gif
python scripts/make_layout.py          # regenerate the default layout
```

## Tech

Python, FastAPI, Pydantic, Redis, PostgreSQL, Docker Compose, A\* search, pytest, GitHub Actions.

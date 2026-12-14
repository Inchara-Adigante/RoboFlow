# RoboFlow

[![CI](https://github.com/Inchara-Adigante/RoboFlow/actions/workflows/ci.yml/badge.svg)](https://github.com/Inchara-Adigante/RoboFlow/actions/workflows/ci.yml)

**An intelligent warehouse robot simulator.** Autonomous robots receive tasks, plan efficient routes with A\*,
avoid racks, obstacles and each other, and carry inventory between storage racks and packing stations, coordinated by
a backend with REST APIs, Redis task queues and PostgreSQL persistence.

> **Status: complete.** The 50 × 50 warehouse, A\* routing, the task backend (REST API, Redis queue, PostgreSQL),
> a 10-robot fleet with dynamic allocation and collision-free traffic, failure recovery (breakdowns, blocked aisles,
> batteries, silent robots) and live monitoring (Prometheus metrics and a monitor page) are built, tested and
> benchmarked. 104 tests; every stage on the [roadmap](#roadmap) is done.

## Targets

| Target | Status |
|---|---|
| **10 concurrent autonomous robots** across a **50 × 50 grid** | ✅ 10 robots, collision-free (checked every tick), deadlocks broken by stepping aside |
| **A\* pathfinding and obstacle avoidance** | ✅ 0.15 ms per route on the 50 × 50 grid |
| **Dynamic task allocation** (each task goes to the best free robot) | ✅ nearest free robot, including robots on their way home |
| **100 concurrent task requests** through the REST API | ✅ ~405 requests/s, p95 265 ms, 0 errors, every task stored and queued once |
| **Redis task queues**, **PostgreSQL persistence**, **Docker deployment** | ✅ Redis leased queue · PostgreSQL persistence · Docker Compose (+ Prometheus) |
| **Failure recovery** | ✅ breakdowns, blocked aisles, low batteries, robots that go silent; heartbeats; every task done exactly once |
| **Monitoring** | ✅ Prometheus `/metrics`, live `/monitor` page |
| **Benchmarks:** response latency, task throughput, failure recovery | ✅ Routing · latency and throughput · failure recovery: 200/200 tasks done with 20 robots failing, 0 lost, 0 duplicated |

## Architecture

```mermaid
flowchart LR
    C["Clients<br/>(WMS, operators,<br/>load tests)"] -->|"POST /tasks"| API["FastAPI backend"]
    API -->|"save first"| DB[("PostgreSQL<br/>tasks · task events · robots")]
    API -->|enqueue| Q[("Redis<br/>leased priority queue")]
    R["Fleet: 10 simulated robots<br/>space-time A* · reservations<br/>step-aside · re-planning"] -->|"claim · heartbeat ·<br/>complete · fail · offline"| API
    Q -->|"most urgent task,<br/>leased to one robot"| API
    SW["lease sweeper"] -->|"requeue tasks of<br/>silent robots"| Q
    API -->|"/metrics · /stats"| M["Prometheus · /monitor"]
    G["50 × 50 warehouse<br/>racks · aisles · stations · chargers"] --- R
```

PostgreSQL holds the truth about every task and robot; Redis holds the queue and the leases and can be rebuilt from
PostgreSQL. Robots claim work, keep their leases alive with heartbeats, and report completion, failure or a
breakdown; a robot that goes quiet loses its lease and its task goes to another robot.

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

### Failure recovery

![A robot breaks down and aisles are blocked; the fleet recovers](docs/images/recovery.gif)

*`python scripts/animate_fleet.py --recovery`: R1 breaks down carrying a bin (red cross) and another robot takes over
its task; at tick 200, four aisle cells right in front of moving robots are blocked (pink) and every robot re-plans.
The collision check runs on every frame.*

Things go wrong on a warehouse floor. The simulation handles three kinds of failure, and in every case each task is
still done **exactly once** and no two robots ever meet:

| Failure | What happens |
|---|---|
| **Breakdown** (`fleet.break_down("R4")`, or random with `breakdown_rate`) | The robot stops where it is and becomes an obstacle until repaired. Its task goes to the **front** of the queue (a bin it was carrying goes back to the rack) and the next free robot does it from the start. With tasks from the API, the task is handed back so the robot can report `POST /tasks/{id}/fail`. |
| **Blocked aisle** (`fleet.block(cell)`) | Every robot re-plans from where it stands. Tasks whose pick face is blocked switch to the rack's other side; a robot stepping aside onto it continues its trip instead. |
| **Low battery** (`Fleet(battery=Battery())`) | Moves use charge and robots charge while idle on their dock. A robot only gets a task if it can drive there, deliver and get home with a 1.5× margin and keep a 10% reserve; trips longer than one charge are refused. A battery that still runs flat counts as a breakdown, and the robot is recharged during the repair. |

**Re-planning safely.** When the floor changes mid-route, the robots' old bookings may cross the new obstacle. Every
robot's future bookings are dropped, every robot is parked where it stands, and robots re-plan one at a time around
the ones still parked. A robot that finds no route stays parked, which is exactly what everyone after it planned
around, so the bookings are consistent at every tick.

Tested (`tests/test_recovery.py`): a robot breaks down while carrying a bin, sits still for 80 ticks while everyone
drives around it, and another robot delivers the bin; 120 tasks with random breakdowns (more than 10) are each done
once; a cell blocked right in front of a moving robot is never entered; with small batteries the fleet is slower
(4.65 vs 7.65 tasks per 100 ticks) but no robot runs flat (lowest charge 18.6%).

### Recovery benchmarks

`python scripts/benchmark_recovery.py` (raw numbers in [docs/recovery_benchmark.json](docs/recovery_benchmark.json)).
10 robots, 200 tasks, mean of 3 seeds. Every run checks that each task is done exactly once and that no two robots
ever meet.

**Breakdowns** at random while working, each repaired after 60 ticks:

| Breakdown chance (per robot, per tick) | Breakdowns | Tasks redone by another robot | Breakdown → new robot | Throughput |
|---:|---:|---:|---:|---:|
| 0 | 0 | 0 | – | 100% |
| 0.1% | 27 | 24 | 12 ticks | 91% |
| 0.2% | 61 | 47 | 15 ticks | 80% |
| 0.5% | 167 | 88 | 18 ticks | 62% |

Lost tasks: 0. Tasks done twice: 0. Throughput falls about in line with the robot-time lost to repairs.

**Blocked aisles**: random aisle cells blocked at tick 100, while robots are moving:

| Cells blocked | Throughput | Travel efficiency | Whole-fleet re-plans |
|---:|---:|---:|---:|
| 0 | 100% | 0.71 | 0 |
| 10 | 100% | 0.71 | 10 |
| 25 | 100% | 0.72 | 25 |
| 50 | 97% | 0.72 | 50 |

The warehouse has parallel aisles, so there is almost always a detour. The first version of this benchmark
gridlocked: 25 random blocks closed both ends of a short aisle, its racks could never be picked, and robots waited for
them forever. Blocking a cell that would wall off part of the floor is now refused.

**Batteries**, charging on the dock at 1% per tick:

| Battery | Throughput | Lowest charge seen | Flat batteries |
|---|---:|---:|---:|
| unlimited | 100% | 100% | 0 |
| 600 moves | 54% | 14.3% | 0 |
| 400 moves | 50% | 17.0% | 0 |

Charging is the bottleneck: a robot spends about as long on the dock as it drives. No robot ever ran flat.

**Live chaos**: 10 simulated robots, 200 tasks through the real backend (PostgreSQL + Redis), with 20 robots failing
mid-task. Half report the breakdown (`POST /robots/{id}/offline`); the other half go silent for longer than their
2-second lease. Working robots send heartbeats listing the tasks they have.

| | Result |
|---|---|
| Tasks completed | **200 / 200**, lost 0, done twice 0 |
| Reported breakdown → another robot has the task | median **0.05 s**, max 0.11 s |
| Silent robot → another robot has the task | median **1.5 s**, max 1.6 s (lease runs out + sweep every 0.5 s) |
| Queue afterwards | empty; every robot back online |

This run found a bug too: a silent robot came back after its repair and kept sending heartbeats, which renewed the
lease on a task it had forgotten (silent recovery was 8 s instead of about 2 s). Heartbeats now list the tasks the
robot really has, and any other task recorded against it goes straight back to the queue.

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
PostgreSQL, each recorded against the robot that did it, queue empty afterwards. 3.1 s wall time, 632 API calls.

**Routing under traffic**: the same scaling runs, from the planner's side.

| Robots | Plans per task | Failed plans per task | Plan time p95 | Waits per task | Travel efficiency |
|---:|---:|---:|---:|---:|---:|
| 1 | 2.0 | 0.0 | 0.49 ms | 0.0 | 1.00 |
| 2 | 2.6 | 0.6 | 1.12 ms | 0.1 | 0.97 |
| 5 | 4.8 | 2.8 | 2.28 ms | 0.4 | 0.88 |
| 10 | 9.2 | 7.2 | 0.52 ms | 0.4 | 0.71 |

A lone robot plans twice per task (to the rack, to the station) and never waits. With 10 robots most extra plans
are retries when another robot is standing on the goal; those fail in microseconds (fail-fast), which is why the
p95 planning time stays under 2.5 ms. The cost of traffic shows up as longer routes (travel efficiency 0.71), not as
waiting in place.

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
| `POST /tasks/{id}/complete` | The robot holding the task finished it |
| `POST /tasks/{id}/fail` | The robot couldn't finish; the task is retried by the next free robot, up to 3 attempts in total |
| `POST /robots/{id}/heartbeat` | A working robot checks in (optionally with its battery %): every lease it holds is extended, so a long trip isn't mistaken for a silent robot. Reports any task whose lease had already run out |
| `POST /robots/{id}/offline` | The robot broke down: it gets no more work (claims answer 409) and its tasks go **straight back** to the queue, each counting a failed attempt, instead of waiting for their leases to run out |
| `POST /robots/{id}/online` | Repaired: the robot can claim work again |
| `GET /robots` | Every robot heard from: status, battery, seconds since last contact, breakdowns, tasks in hand |
| `POST /maintenance/requeue-expired` | Sweep now: tasks whose robot went silent past its lease go back to the front of their priority (the API also sweeps by itself every 5 s) |
| `GET /queue` | Redis queue depth (ready, leased) and task counts by status |
| `GET /health` · `GET /ready` | Liveness; readiness checks PostgreSQL and Redis and answers 503 naming whichever is down |

How the queue stays correct:

- **One robot per task.** Claiming is a single Lua script in Redis (take the best ready task, move it to the leased
  set), so concurrent claims can't hand out the same task. Tested with 50 robots claiming 200 tasks at once: every task
  exactly once.
- **No lost work.** A claimed task is leased, not removed. If the robot crashes, the lease expires and the task is
  requeued; a robot that reports back after losing its lease is refused, so the task is never done twice.
- **PostgreSQL is the source of truth.** A task is saved before it's queued. If Redis is down when a task arrives, or
  Redis loses its data, the queue is rebuilt from the database on startup.
- **Two ways to notice a failed robot.** A robot that can still talk reports `offline` and its tasks move to
  other robots at once; a robot that just goes quiet stops sending heartbeats, and its leases run out. A task that
  breaks 3 robots is marked failed instead of breaking a 4th.
- **Recovery runs by itself.** A background sweeper requeues expired leases every few seconds, and keeps running
  through a temporary outage. It records the task as queued in PostgreSQL **before** putting it back in Redis. The
  other order had a race: a robot claiming in between was refused (the database still said "assigned"), the claim
  dropped the task from Redis, and the task was left queued in the database but in no queue until a restart.
  `tests/test_sweeper_race.py` replays that interleaving.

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

Still planned: **failure-recovery benchmarks** (time until a failed robot's task is picked up again, tasks lost:
target 0) with the simulated robots of stages 3–4, and routing efficiency under traffic.

## Monitoring

![Live monitor](docs/images/monitor.png)

*`/monitor` during a live run: 10 robots working through a backlog, R4 reported a drive motor fault, R8 has gone
quiet (it turns "silent" after 30 s without a heartbeat, and its task has already been requeued).*

| Endpoint | What it shows |
|---|---|
| `GET /monitor` | Live page, refreshed every 2 s: completions per 5 s over the last 2 minutes, task time p50/p95, queue depth, robots working / silent / offline, requeues, and every robot's status, battery and last contact |
| `GET /stats` | The same numbers as JSON |
| `GET /metrics` | Prometheus metrics (below) |

Prometheus metrics:

| Metric | Type | Labels |
|---|---|---|
| `roboflow_http_requests_total` | counter | method, route (the template, e.g. `/tasks/{task_id}`), status |
| `roboflow_http_request_duration_seconds` | histogram | route |
| `roboflow_tasks_finished_total` | counter | outcome: completed, failed |
| `roboflow_tasks_requeued_total` | counter | reason: lease_expired, robot_failed, robot_offline, forgotten |
| `roboflow_task_duration_seconds` | histogram | claim → completion |
| `roboflow_tasks` | gauge | status (read from PostgreSQL at scrape time) |
| `roboflow_queue_depth` | gauge | state: ready, leased (read from Redis) |
| `roboflow_robots` · `roboflow_robot_battery_percent` · `roboflow_robot_seconds_since_seen` | gauge | status / robot |

The gauges are read from PostgreSQL and Redis when Prometheus scrapes, so they are correct however many API
processes are running; counters are per process. `docker compose --profile monitoring up` also starts Prometheus on
port 9090, scraping the API every 5 seconds (`deploy/prometheus.yml`). Useful queries:

```promql
rate(roboflow_tasks_finished_total{outcome="completed"}[1m]) * 60        # tasks per minute
histogram_quantile(0.95, rate(roboflow_task_duration_seconds_bucket[5m])) # p95 task time
sum by (reason) (rate(roboflow_tasks_requeued_total[5m]))                 # why work is being redone
```

## Roadmap

| Stage | Scope | Status |
|---|---|---|
| **0. Setup** | Project structure, API skeleton, Docker Compose (API, Redis, PostgreSQL), CI | ✅ Done |
| **1. Warehouse + A\*** | 50 × 50 grid with racks, pick faces, packing and charging stations; A\* routing around obstacles | ✅ Done |
| **2. Task backend** | REST API for tasks, Redis leased queue, PostgreSQL persistence, readiness, automatic recovery of silent robots' tasks, load test with 100 concurrent clients | ✅ Done |
| **3. Robots + allocation** | 10 concurrent simulated robots; dynamic allocation to the nearest free robot; space-time reservations so robots never collide; deadlock breaking; fleet driven through the live backend; scaling and allocation benchmarks | ✅ Done |
| **4. Failure recovery** | Breakdowns, low battery and blocked aisles; tasks retried by another robot, never lost or done twice; recovery benchmarks | ✅ Done |
| **5. Benchmarks + monitoring** | Recovery and routing-under-traffic benchmarks, robots 1 → 10 scaling, live metrics: Prometheus and a monitor page | ✅ Done |

## Run it

```bash
make venv      # virtualenv + dependencies
python scripts/migrate.py --reset   # create the PostgreSQL database (DATABASE_URL, default postgresql:///roboflow)
make run       # API on http://localhost:8000/docs
make test      # 104 tests (needs PostgreSQL and Redis running)
```

Or with Docker: `docker compose up --build` starts the API with Redis and PostgreSQL. The API container applies
the migrations on start and reports healthy once `/ready` sees both services. Open http://localhost:8000/monitor
for the live monitor; add `--profile monitoring` for Prometheus on http://localhost:9090.

```bash
python scripts/benchmark_routes.py     # routing benchmark on the 50 x 50 warehouse
python scripts/load_test.py            # 1,000 task requests from 100 concurrent clients, then 10 robots
python scripts/benchmark_fleet.py      # fleet scaling, allocation, and 10 robots through the live backend
python scripts/benchmark_recovery.py   # breakdowns, blocked aisles, batteries, and live chaos through the backend
pip install -r requirements-dev.txt && python scripts/animate_fleet.py   # regenerate docs/images/fleet.gif
python scripts/animate_fleet.py --recovery                               # regenerate docs/images/recovery.gif
python scripts/make_layout.py          # regenerate the default layout
```

## Tech

Python, FastAPI, Pydantic, Redis (Lua scripts), PostgreSQL (psycopg 3, connection pool), Prometheus, Docker Compose, A\* and space-time A\* search, Pillow, pytest, GitHub Actions.

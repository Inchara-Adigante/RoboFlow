# RoboFlow

[![CI](https://github.com/Inchara-Adigante/RoboFlow/actions/workflows/ci.yml/badge.svg)](https://github.com/Inchara-Adigante/RoboFlow/actions/workflows/ci.yml)

**An intelligent warehouse robot simulator.** Many autonomous robots receive tasks, plan efficient routes with A\*,
avoid racks, obstacles and each other, and carry inventory between storage racks and fulfillment stations. When a
robot fails, its task is recovered and retried.

> **Status:** stage 1 done: the warehouse grid and A\* routing work end to end. Task scheduling is next.

## The warehouse

Layouts are plain text, so a new warehouse is one file. The sample in [layouts/small.txt](layouts/small.txt):

```
....................      .  floor / aisle
.##.##.##.##.##.##..      #  storage rack (48 here, named like spreadsheet cells: B2, C3, ...)
.##.##.##.##.##.##..      X  wall or pillar
....................      P  packing station (P1-P3)
.##.##.##.##.##.##..      C  charging dock (C1-C2)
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
walls and temporary obstacles. Route from charger C1 to rack R2 (26 moves, 1 turn):

```
*****************G..      S  start (charger C1)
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

**Speed** on a 301 × 301 warehouse (90,601 cells, ~44% racks), corner to corner, median of 5 runs:

| Algorithm | Cells explored | Time | Route |
|---|---:|---:|---:|
| **A\*** | **595** | **2 ms** | 594 moves |
| Dijkstra (same code, no heuristic) | 50,585 | 160 ms | 594 moves |
| A\* with turn cost 2 | 892 | 4 ms | 594 moves, 1 turn |

The heuristic points the search straight at the goal: 85× fewer cells explored for the same optimal route.

## Roadmap

| Stage | Scope | Status |
|---|---|---|
| **0. Setup** | Project structure, API skeleton, Docker, CI | ✅ Done |
| **1. Warehouse + A\*** | Grid with racks, aisles, pick faces, packing and charging stations; A\* routing around obstacles | ✅ Done |
| **2. Tasks and scheduling** | REST API for tasks ("bring bin A12 to packing station 2"); assign each to the best free robot | Next |
| **3. Multi-robot simulation** | Many robots moving at once with time-reserved cells, so two robots never collide or deadlock | Planned |
| **4. Failure recovery** | Breakdowns, low battery and blocked aisles; tasks retried by another robot, safely | Planned |
| **5. State and monitoring** | Redis for live robot state, PostgreSQL for task history, throughput and wait-time metrics, live view | Planned |

## Run it

```bash
make venv      # virtualenv + dependencies
make run       # API on http://localhost:8000/docs
make test      # 24 tests
```

Or with Docker: `docker compose up --build`.

## Tech

Python, FastAPI, Pydantic, pytest, Docker, GitHub Actions. Redis and PostgreSQL join in stage 5.

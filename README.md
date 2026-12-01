# RoboFlow

[![CI](https://github.com/Inchara-Adigante/RoboFlow/actions/workflows/ci.yml/badge.svg)](https://github.com/Inchara-Adigante/RoboFlow/actions/workflows/ci.yml)

**An intelligent warehouse robot simulator.** Many autonomous robots receive tasks, plan efficient routes with A\*,
avoid racks, obstacles and each other, and carry inventory between storage racks and fulfillment stations. When a
robot fails, its task is recovered and retried.

> **Status:** the warehouse grid is in place; A\* pathfinding is next.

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

## Roadmap

| Stage | Scope | Status |
|---|---|---|
| **0. Setup** | Project structure, API skeleton, Docker, CI | ✅ Done |
| **1. Warehouse + A\*** | Grid with racks, aisles, pick faces, packing and charging stations; A\* routing around obstacles | Next |
| **2. Tasks and scheduling** | REST API for tasks ("bring bin A12 to packing station 2"); assign each to the best free robot | Planned |
| **3. Multi-robot simulation** | Many robots moving at once with time-reserved cells, so two robots never collide or deadlock | Planned |
| **4. Failure recovery** | Breakdowns, low battery and blocked aisles; tasks retried by another robot, safely | Planned |
| **5. State and monitoring** | Redis for live robot state, PostgreSQL for task history, throughput and wait-time metrics, live view | Planned |

## Run it

```bash
make venv      # virtualenv + dependencies
make run       # API on http://localhost:8000/docs
make test
```

Or with Docker: `docker compose up --build`.

## Tech

Python, FastAPI, Pydantic, pytest, Docker, GitHub Actions. Redis and PostgreSQL join in stage 5.

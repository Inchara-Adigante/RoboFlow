"""
RoboFlow API.

Run:  uvicorn roboflow.api:app --reload      then open http://localhost:8000/docs
The warehouse layout comes from ROBOFLOW_LAYOUT (default: layouts/warehouse_50x50.txt, sized for 10 robots).
"""
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from prometheus_client import CONTENT_TYPE_LATEST
from psycopg.rows import dict_row
import redis
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field

from roboflow import metrics, store
from roboflow.grid import Warehouse
from roboflow.pathfinding import astar
from roboflow.queue import TaskQueue

LAYOUT = Path(os.getenv("ROBOFLOW_LAYOUT", Path(__file__).resolve().parents[1] / "layouts" / "warehouse_50x50.txt"))
warehouse = Warehouse.from_file(LAYOUT)

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql:///roboflow")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
REQUEUE_EVERY = float(os.getenv("ROBOFLOW_REQUEUE_EVERY", "5"))     # seconds between lease-expiry sweeps
SILENT_AFTER = float(os.getenv("ROBOFLOW_SILENT_AFTER", "30"))       # an active robot unheard this long is "silent"
log = logging.getLogger("roboflow")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # A pool, so 100 concurrent requests share ~20 connections instead of opening one each.
    app.state.pool = ConnectionPool(DATABASE_URL, min_size=2, max_size=20, open=True,
                                    kwargs={"autocommit": True, "row_factory": dict_row})
    app.state.queue = TaskQueue.from_url(REDIS_URL)
    with app.state.pool.connection() as con:          # PostgreSQL is the truth: make sure Redis agrees
        app.state.queue.rebuild(store.waiting_tasks(con))
    stop = threading.Event()
    sweeper = threading.Thread(target=requeue_loop, args=(app, stop), name="lease-sweeper", daemon=True)
    sweeper.start()
    collector = metrics.StateCollector(app)
    metrics.REGISTRY.register(collector)
    yield
    metrics.REGISTRY.unregister(collector)
    stop.set()
    sweeper.join(timeout=5)
    app.state.pool.close()


def sweep_expired(app: FastAPI) -> list[int]:
    """Requeue tasks whose robot stopped responding.

    PostgreSQL first, then Redis. The other way round, a robot claiming in between would find the task still
    'assigned' in PostgreSQL, the claim would drop it from Redis, and PostgreSQL would then mark it 'queued':
    stranded until the next restart. Recorded first, a task is only back in the queue once PostgreSQL agrees.
    """
    queue = app.state.queue
    ids = queue.expired()
    if not ids:
        return []
    with app.state.pool.connection() as con:
        reopened = store.return_to_queue(con, ids, "lease expired: robot stopped responding")
    moved = queue.requeue(reopened)
    for task_id in set(ids) - set(reopened):            # finished just before its lease ran out: forget it
        queue.ack(task_id)
    if moved:
        metrics.REQUEUED.labels("lease_expired").inc(len(moved))
        log.info("requeued %d task(s) from silent robots: %s", len(moved), moved)
    return moved


def requeue_loop(app: FastAPI, stop: threading.Event) -> None:
    while not stop.wait(REQUEUE_EVERY):
        try:
            sweep_expired(app)
        except Exception:                               # keep sweeping even if one round hits an outage
            log.exception("lease sweep failed; retrying next round")


app = FastAPI(title="RoboFlow", version="0.2.0", lifespan=lifespan,
              description="Intelligent warehouse robot simulator: routing, scheduling and recovery.")


@app.middleware("http")
async def count_requests(request: Request, call_next):
    t0 = time.perf_counter()
    response = await call_next(request)
    route = getattr(request.scope.get("route"), "path", "unmatched")     # /tasks/{task_id}, not /tasks/42
    metrics.LATENCY.labels(route).observe(time.perf_counter() - t0)
    metrics.REQUESTS.labels(request.method, route, str(response.status_code)).inc()
    return response


def get_pool(request: Request) -> ConnectionPool:
    # Endpoints borrow a connection only for their own work (`with pool.connection() as con`) and return it
    # before responding. Holding it in a yield-dependency instead deadlocks under load: FastAPI runs that
    # dependency's cleanup on the same 40-thread pool whose threads are all waiting for a connection.
    return request.app.state.pool


def get_queue(request: Request) -> TaskQueue:
    return request.app.state.queue


class RouteRequest(BaseModel):
    origin: str = Field(examples=["CH1"], description="Rack (e.g. B2), packing station (P1..) or charger (CH1..)")
    destination: str = Field(examples=["P3"])
    avoid: list[tuple[int, int]] = Field(default_factory=list, description="Extra cells to keep out of, [row, col]")
    turn_cost: float = Field(0.0, ge=0, le=10, description="Extra cost per turn; > 0 prefers straighter routes")


class NewTask(BaseModel):
    rack: str = Field(examples=["B3"], description="Rack to pick from")
    destination: str = Field(examples=["P1"], description="Packing station to deliver to")
    priority: int = Field(3, ge=1, le=5, description="1 = most urgent, 5 = least")
    request_id: str | None = Field(None, min_length=8, max_length=100,
                                   description="Send the same id when retrying, so the task is created once")


class Heartbeat(BaseModel):
    battery: float | None = Field(None, ge=0, le=100, description="Charge in %, if the robot reports it")
    lease_seconds: float = Field(30, gt=0, le=600, description="New lease for every task the robot holds")
    task_ids: list[int] | None = Field(None, description="Tasks the robot actually has. Any other task the API thinks "
                                       "it holds (e.g. from before a reboot) goes back to the queue at once")


class Breakdown(BaseModel):
    reason: str = Field("breakdown", min_length=1, max_length=200, examples=["drive motor fault"])


class RobotReport(BaseModel):
    robot_id: str = Field(min_length=1, max_length=20, examples=["R1"])
    reason: str | None = Field(None, max_length=200, examples=["gripper jammed"])


@app.get("/health")
def health() -> dict:
    """Liveness: the process is up."""
    return {"status": "ok"}


@app.get("/ready")
def ready(request: Request, response: Response) -> dict:
    """Readiness: PostgreSQL and Redis both answer. 503 (with the failing part named) otherwise."""
    checks = {}
    try:
        with request.app.state.pool.connection(timeout=2) as con:
            con.execute("SELECT 1")
        checks["postgres"] = "ok"
    except Exception as e:                              # report, don't crash: this endpoint is for probes
        checks["postgres"] = f"down: {type(e).__name__}"
    try:
        request.app.state.queue.r.ping()
        checks["redis"] = "ok"
    except Exception as e:
        checks["redis"] = f"down: {type(e).__name__}"
    ok = all(v == "ok" for v in checks.values())
    if not ok:
        response.status_code = 503
    return {"status": "ready" if ok else "not ready", **checks}


@app.get("/warehouse")
def get_warehouse() -> dict:
    """The floor plan: size, racks, packing stations, chargers and the layout as text rows."""
    return {"width": warehouse.width, "height": warehouse.height, "racks": len(warehouse.racks),
            "packing_stations": warehouse.packing, "chargers": warehouse.chargers,
            "obstacles": sorted(warehouse.obstacles), "layout": warehouse.render().splitlines()}


@app.post("/routes")
def plan_route(req: RouteRequest) -> dict:
    """Plan a route between two named places with A*, around racks, walls and obstacles."""
    try:
        start, goal = warehouse.locate(req.origin), warehouse.locate(req.destination)
    except KeyError as e:
        raise HTTPException(404, str(e.args[0])) from e
    r = astar(warehouse, start, goal, avoid=set(req.avoid), turn_cost=req.turn_cost)
    if r is None:
        raise HTTPException(409, f"no route from {req.origin} to {req.destination} right now")
    return {"origin": req.origin.upper(), "destination": req.destination.upper(), "moves": r.moves,
            "turns": r.turns, "cost": r.cost, "cells_explored": r.expanded, "path": r.path,
            "picture": warehouse.render(r.path).splitlines()}


@app.post("/tasks", status_code=201)
def create_task(req: NewTask, response: Response, pool=Depends(get_pool), queue=Depends(get_queue)) -> dict:
    """Queue an inventory move: pick from a rack, deliver to a packing station."""
    rack, dest = req.rack.upper(), req.destination.upper()
    if rack not in warehouse.racks:
        raise HTTPException(404, f"no rack called {req.rack!r}")
    if dest not in warehouse.packing:
        raise HTTPException(404, f"no packing station called {req.destination!r}")
    r = astar(warehouse, warehouse.pick_face(rack), warehouse.packing[dest])
    if r is None:
        raise HTTPException(409, f"rack {rack} can't reach {dest} right now")
    with pool.connection() as con:                     # held only for the insert
        task, created = store.create_task(con, rack, dest, req.priority, r.moves, req.request_id)
    if not created:
        response.status_code = 200
        return task
    try:
        queue.enqueue(task["task_id"], task["priority"], int(task["created_at"].timestamp() * 1000))
    except redis.RedisError:
        # The task is safe in PostgreSQL; the queue is rebuilt from it on startup.
        log.warning("Redis unavailable; task %s will be queued on the next rebuild", task["task_id"])
    return task


@app.get("/tasks")
def list_tasks(status: str | None = Query(None, pattern="^(queued|assigned|in_progress|completed|failed|cancelled)$"),
               limit: int = Query(50, ge=1, le=500), pool=Depends(get_pool)) -> list[dict]:
    with pool.connection() as con:
        return store.list_tasks(con, status, limit)


@app.get("/tasks/{task_id}")
def get_task(task_id: int, pool=Depends(get_pool)) -> dict:
    with pool.connection() as con:
        try:
            return store.get_task(con, task_id)
        except store.NotFound as e:
            raise HTTPException(404, str(e)) from e


@app.post("/tasks/{task_id}/cancel")
def cancel_task(task_id: int, pool=Depends(get_pool), queue=Depends(get_queue)) -> dict:
    with pool.connection() as con:
        try:
            task = store.cancel_task(con, task_id)
            queue.ack(task_id)
            return task
        except store.NotFound as e:
            raise HTTPException(404, str(e)) from e
        except store.Conflict as e:
            raise HTTPException(409, str(e)) from e


@app.post("/robots/{robot_id}/claim", response_model=None)
def claim_task(robot_id: str, lease_seconds: float = Query(30, gt=0, le=600), pool=Depends(get_pool),
               queue=Depends(get_queue)) -> Response | dict:
    """A free robot asks for work: it gets the most urgent task, leased for lease_seconds. 204 if none.
    409 if the robot is offline (broken down and not yet back online)."""
    with pool.connection() as con:
        if store.touch_robot(con, robot_id)["status"] == "offline":
            raise HTTPException(409, f"{robot_id} is offline; POST /robots/{robot_id}/online once it is repaired")
        while (task_id := queue.claim(robot_id, lease_seconds)) is not None:
            task = store.assign_task(con, task_id, robot_id)
            if task:
                return task
            queue.ack(task_id)            # cancelled in the meantime: drop it and try the next one
        return Response(status_code=204)


@app.post("/tasks/{task_id}/complete")
def complete_task(task_id: int, report: RobotReport, pool=Depends(get_pool), queue=Depends(get_queue)) -> dict:
    with pool.connection() as con:
        try:
            seconds = store.complete_task(con, task_id, report.robot_id)
        except store.NotFound as e:
            raise HTTPException(404, str(e)) from e
        except store.Conflict as e:
            raise HTTPException(409, str(e)) from e
        queue.ack(task_id)
        metrics.FINISHED.labels("completed").inc()
        metrics.TASK_SECONDS.observe(seconds)
        return store.get_task(con, task_id)


@app.post("/tasks/{task_id}/fail")
def fail_task(task_id: int, report: RobotReport, pool=Depends(get_pool), queue=Depends(get_queue)) -> dict:
    """A robot couldn't finish: the task is retried by the next free robot, up to 3 attempts in total."""
    with pool.connection() as con:
        try:
            retry, priority = store.fail_task(con, task_id, report.robot_id, report.reason or "unknown")
        except store.NotFound as e:
            raise HTTPException(404, str(e)) from e
        except store.Conflict as e:
            raise HTTPException(409, str(e)) from e
        if retry:
            queue.release(task_id, priority)
            metrics.REQUEUED.labels("robot_failed").inc()
        else:
            queue.ack(task_id)
            metrics.FINISHED.labels("failed").inc()
        return store.get_task(con, task_id)


@app.get("/robots")
def list_robots(pool=Depends(get_pool)) -> list[dict]:
    """Every robot the API has heard from: status, battery, seconds since last contact, tasks in hand."""
    with pool.connection() as con:
        return store.list_robots(con)


@app.post("/robots/{robot_id}/heartbeat")
def heartbeat(robot_id: str, beat: Heartbeat, pool=Depends(get_pool), queue=Depends(get_queue)) -> dict:
    """A working robot checks in: its leases are extended, so a long trip isn't mistaken for a silent robot."""
    with pool.connection() as con:
        robot = store.touch_robot(con, robot_id, beat.battery)
        if robot["status"] == "offline":
            raise HTTPException(409, f"{robot_id} is offline")
        held = store.open_tasks_of(con, robot_id)
        dropped = []
        if beat.task_ids is not None:                     # the robot forgot these: don't wait for their leases
            for task_id in sorted(set(held) - set(beat.task_ids)):
                retried, priority = store.fail_task(con, task_id, robot_id, "robot no longer has it (restarted?)")
                if retried:
                    queue.release(task_id, priority)
                    metrics.REQUEUED.labels("forgotten").inc()
                else:
                    queue.ack(task_id)
                    metrics.FINISHED.labels("failed").inc()
                dropped.append(task_id)
            held = [t for t in held if t in beat.task_ids]
    extended = [t for t in held if queue.extend(t, robot_id, beat.lease_seconds)]
    return {"robot_id": robot_id, "battery": robot["battery"], "extended": extended,
            "lost": sorted(set(held) - set(extended)),       # leases that had already run out
            "dropped": dropped}


@app.post("/robots/{robot_id}/offline")
def robot_offline(robot_id: str, report: Breakdown, pool=Depends(get_pool), queue=Depends(get_queue)) -> dict:
    """The robot broke down: it gets no more work, and its tasks go straight back to the queue for other robots
    (each counts a failed attempt) instead of waiting for their leases to run out."""
    with pool.connection() as con:
        results = store.robot_offline(con, robot_id, report.reason)
        for task_id, retried, priority in results:
            if retried:
                queue.release(task_id, priority)
                metrics.REQUEUED.labels("robot_offline").inc()
            else:
                queue.ack(task_id)
                metrics.FINISHED.labels("failed").inc()
        robot = next(r for r in store.list_robots(con) if r["robot_id"] == robot_id)
    return {**robot, "requeued": [t for t, retried, _ in results if retried],
            "gave_up": [t for t, retried, _ in results if not retried]}


@app.post("/robots/{robot_id}/online")
def robot_online(robot_id: str, pool=Depends(get_pool)) -> dict:
    """Repaired: the robot can claim work again."""
    with pool.connection() as con:
        return store.robot_online(con, robot_id)


@app.post("/maintenance/requeue-expired")
def requeue_expired(request: Request) -> dict:
    """Sweep now. The API also sweeps by itself every ROBOFLOW_REQUEUE_EVERY seconds (default 5)."""
    ids = sweep_expired(request.app)
    return {"requeued": len(ids), "task_ids": ids}


@app.get("/monitor", include_in_schema=False)
def monitor() -> FileResponse:
    """Live monitor page: throughput, task times, queue and every robot's state, refreshed every 2 seconds."""
    return FileResponse(Path(__file__).parent / "static" / "monitor.html")


@app.get("/metrics", include_in_schema=False)
def prometheus_metrics() -> Response:
    """Prometheus metrics: requests, latency, task outcomes and requeues, plus live task, queue and robot gauges."""
    return Response(metrics.render(), media_type=CONTENT_TYPE_LATEST)


@app.get("/stats")
def stats(pool=Depends(get_pool), queue=Depends(get_queue)) -> dict:
    """Live summary for the monitor page: throughput over the last 2 minutes, task times, queue and fleet state."""
    with pool.connection() as con:
        recent = store.recent_stats(con)
        robots = store.list_robots(con)
        counts = store.status_counts(con)
    return {**recent, "tasks": counts, "queue": queue.depth(),
            "robots": {"active": sum(r["status"] == "active" and r["seconds_since_seen"] <= SILENT_AFTER for r in robots),
                       "silent": sum(r["status"] == "active" and r["seconds_since_seen"] > SILENT_AFTER for r in robots),
                       "offline": sum(r["status"] == "offline" for r in robots)}}


@app.get("/queue")
def queue_status(pool=Depends(get_pool), queue=Depends(get_queue)) -> dict:
    with pool.connection() as con:
        return {"redis": queue.depth(), "tasks": store.status_counts(con)}

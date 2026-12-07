"""
RoboFlow API.

Run:  uvicorn roboflow.api:app --reload      then open http://localhost:8000/docs
Live monitoring: http://localhost:8000/dashboard, and GET /metrics for Prometheus (see roboflow/metrics.py).
The warehouse layout comes from ROBOFLOW_LAYOUT (default: layouts/warehouse_50x50.txt, sized for 10 robots).
"""
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, PlainTextResponse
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
log = logging.getLogger("roboflow")
http_metrics = metrics.Http()
DASHBOARD = Path(__file__).resolve().parent / "static" / "dashboard.html"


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
    yield
    stop.set()
    sweeper.join(timeout=5)
    app.state.pool.close()


def sweep_expired(app: FastAPI) -> list[int]:
    """
    Requeue tasks whose robot stopped responding: the database record first, then the Redis queue.

    In that order, a task is only claimable once PostgreSQL says it's queued. The other way round, a robot could
    claim it in between, find the database still saying "assigned", and drop it from Redis: queued in the
    database but in no queue, never handed out again (found by the live recovery benchmark).
    """
    queue = app.state.queue
    now = time.time()
    ids = queue.expired(now)
    if not ids:
        http_metrics.swept(0)
        return []
    with app.state.pool.connection() as con:
        store.return_to_queue(con, ids, "lease expired: robot stopped responding")
    ids = queue.requeue(ids, now)
    http_metrics.swept(len(ids))
    log.info("requeued %d task(s) from silent robots: %s", len(ids), ids)
    return ids


def requeue_loop(app: FastAPI, stop: threading.Event) -> None:
    while not stop.wait(REQUEUE_EVERY):
        try:
            sweep_expired(app)
        except Exception:                               # keep sweeping even if one round hits an outage
            log.exception("lease sweep failed; retrying next round")


app = FastAPI(title="RoboFlow", version="0.4.0", lifespan=lifespan,
              description="Intelligent warehouse robot simulator: routing, scheduling, recovery and monitoring.")
app.add_middleware(metrics.Middleware, http=http_metrics)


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
    robot_id: str = Field(min_length=1, max_length=20, examples=["R1"])
    lease_seconds: float = Field(30, gt=0, le=600, description="New lease, counted from now")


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
    """A free robot asks for work: it gets the most urgent task, leased for lease_seconds. 204 if none."""
    with pool.connection() as con:
        while (task_id := queue.claim(robot_id, lease_seconds)) is not None:
            task = store.assign_task(con, task_id, robot_id)
            if task:
                return task
            queue.ack(task_id)            # cancelled in the meantime: drop it and try the next one
        return Response(status_code=204)


@app.post("/tasks/{task_id}/heartbeat")
def heartbeat(task_id: int, beat: Heartbeat, queue=Depends(get_queue)) -> dict:
    """A working robot renews its lease. 409 if the lease is gone: the task may be with another robot, so stop."""
    if not queue.renew(task_id, beat.robot_id, beat.lease_seconds):
        raise HTTPException(409, f"{beat.robot_id} no longer holds task {task_id}")
    return {"task_id": task_id, "robot_id": beat.robot_id, "lease_seconds": beat.lease_seconds}


@app.post("/tasks/{task_id}/complete")
def complete_task(task_id: int, report: RobotReport, pool=Depends(get_pool), queue=Depends(get_queue)) -> dict:
    with pool.connection() as con:
        try:
            store.complete_task(con, task_id, report.robot_id)
        except store.NotFound as e:
            raise HTTPException(404, str(e)) from e
        except store.Conflict as e:
            raise HTTPException(409, str(e)) from e
        queue.ack(task_id)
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
        else:
            queue.ack(task_id)
        return store.get_task(con, task_id)


@app.post("/maintenance/requeue-expired")
def requeue_expired(request: Request) -> dict:
    """Sweep now. The API also sweeps by itself every ROBOFLOW_REQUEUE_EVERY seconds (default 5)."""
    ids = sweep_expired(request.app)
    return {"requeued": len(ids), "task_ids": ids}


@app.get("/queue")
def queue_status(pool=Depends(get_pool), queue=Depends(get_queue)) -> dict:
    with pool.connection() as con:
        return {"redis": queue.depth(), "tasks": store.status_counts(con)}


# ---------------------------------------------------------------- monitoring
@app.get("/metrics", response_class=PlainTextResponse)
def prometheus_metrics(pool=Depends(get_pool), queue=Depends(get_queue)) -> PlainTextResponse:
    """Prometheus text format: tasks and queue (read from PostgreSQL and Redis now), plus request metrics."""
    with pool.connection() as con:
        tasks, totals, recent = store.status_counts(con), store.event_totals(con), store.activity(con, 300)
    return PlainTextResponse(metrics.render(tasks, totals, queue.snapshot(), recent, http_metrics),
                             media_type="text/plain; version=0.0.4")


ROBOT_ROUTES = {"/robots/{robot_id}/claim", "/tasks/{task_id}/heartbeat", "/tasks/{task_id}/complete",
                "/tasks/{task_id}/fail"}


@app.get("/metrics/summary")
def metrics_summary(window: float = Query(60, gt=0, le=3600), pool=Depends(get_pool), queue=Depends(get_queue)) -> dict:
    """What the dashboard shows: tasks by state, the queue, robots working, and the last `window` seconds."""
    with pool.connection() as con:
        tasks, recent, events = store.status_counts(con), store.activity(con, window), store.recent_events(con, 15)
    q = queue.snapshot()
    p95 = http_metrics.latency_quantile(0.95, ROBOT_ROUTES)
    return {"at": time.time(), "tasks": {s: tasks.get(s, 0) for s in metrics.STATUSES},
            "queue": {k: q[k] for k in ("ready", "leased", "expired_not_swept")},
            "robots_working": sorted(set(q["holders"].values())),
            "recent": recent, "robot_call_p95_ms": None if p95 is None else round(p95 * 1000, 1),
            "events": events}


@app.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
def dashboard() -> HTMLResponse:
    """A live page: tasks, queue, robots working, throughput and the latest events, updated every second."""
    return HTMLResponse(DASHBOARD.read_text())

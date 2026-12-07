"""PostgreSQL persistence for tasks: the source of truth for every task's state and history."""
import psycopg

TASK_COLUMNS = ("task_id, request_id, rack, destination, priority, status, robot_id, attempts, estimated_moves, "
                "created_at, updated_at, finished_at")


class NotFound(LookupError):
    pass


class Conflict(Exception):
    pass


def create_task(con: psycopg.Connection, rack: str, destination: str, priority: int, estimated_moves: int,
                request_id: str | None = None) -> tuple[dict, bool]:
    """Insert a queued task. Returns (task, created); a repeated request_id returns the original task."""
    with con.transaction():
        row = con.execute(f"""
            INSERT INTO tasks (request_id, rack, destination, priority, estimated_moves)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (request_id) DO NOTHING
            RETURNING {TASK_COLUMNS}""", (request_id, rack, destination, priority, estimated_moves)).fetchone()
        if row is None:                                   # same request_id seen before: idempotent retry
            return con.execute(f"SELECT {TASK_COLUMNS} FROM tasks WHERE request_id = %s", (request_id,)).fetchone(), False
        con.execute("INSERT INTO task_events (task_id, status) VALUES (%s, 'queued')", (row["task_id"],))
        return row, True


def get_task(con, task_id: int) -> dict:
    row = con.execute(f"SELECT {TASK_COLUMNS} FROM tasks WHERE task_id = %s", (task_id,)).fetchone()
    if row is None:
        raise NotFound(f"task {task_id} not found")
    row["events"] = con.execute("SELECT status, robot_id, detail, happened_at FROM task_events "
                                "WHERE task_id = %s ORDER BY happened_at", (task_id,)).fetchall()
    return row


def list_tasks(con, status: str | None = None, limit: int = 50) -> list[dict]:
    return con.execute(f"""
        SELECT {TASK_COLUMNS} FROM tasks
         WHERE (%(status)s::task_status IS NULL OR status = %(status)s::task_status)
         ORDER BY priority, created_at, task_id LIMIT %(limit)s""", dict(status=status, limit=limit)).fetchall()


def cancel_task(con, task_id: int) -> dict:
    """Only a task still waiting in the queue can be cancelled; one a robot is working on must finish or fail."""
    with con.transaction():
        row = con.execute("SELECT status FROM tasks WHERE task_id = %s FOR UPDATE", (task_id,)).fetchone()
        if row is None:
            raise NotFound(f"task {task_id} not found")
        if row["status"] != "queued":
            raise Conflict(f"task {task_id} is {row['status']}; only queued tasks can be cancelled")
        con.execute("UPDATE tasks SET status = 'cancelled', finished_at = now(), updated_at = now() "
                    "WHERE task_id = %s", (task_id,))
        con.execute("INSERT INTO task_events (task_id, status) VALUES (%s, 'cancelled')", (task_id,))
    return get_task(con, task_id)


def status_counts(con) -> dict[str, int]:
    return {r["status"]: r["n"] for r in con.execute("SELECT status::text, count(*) AS n FROM tasks GROUP BY 1")}


MAX_ATTEMPTS = 3


def assign_task(con, task_id: int, robot_id: str) -> dict | None:
    """Mark a task the queue just handed to a robot. None if the database says it isn't waiting any more."""
    with con.transaction():
        row = con.execute(f"""
            UPDATE tasks SET status = 'assigned', robot_id = %s, attempts = attempts + 1, updated_at = now()
             WHERE task_id = %s AND status = 'queued'
            RETURNING {TASK_COLUMNS}""", (robot_id, task_id)).fetchone()
        if row:
            con.execute("INSERT INTO task_events (task_id, status, robot_id) VALUES (%s, 'assigned', %s)",
                        (task_id, robot_id))
        return row


def _owned_open_task(con, task_id: int, robot_id: str) -> dict:
    row = con.execute("SELECT status, robot_id, attempts, priority FROM tasks WHERE task_id = %s FOR UPDATE",
                      (task_id,)).fetchone()
    if row is None:
        raise NotFound(f"task {task_id} not found")
    if row["status"] not in ("assigned", "in_progress") or row["robot_id"] != robot_id:
        raise Conflict(f"task {task_id} is {row['status']} and not held by {robot_id}")
    return row


def complete_task(con, task_id: int, robot_id: str) -> None:
    with con.transaction():
        _owned_open_task(con, task_id, robot_id)
        con.execute("UPDATE tasks SET status = 'completed', finished_at = now(), updated_at = now() "
                    "WHERE task_id = %s", (task_id,))
        con.execute("INSERT INTO task_events (task_id, status, robot_id) VALUES (%s, 'completed', %s)",
                    (task_id, robot_id))


def fail_task(con, task_id: int, robot_id: str, reason: str) -> tuple[bool, int]:
    """Record a failure. Returns (retry, priority): retried until MAX_ATTEMPTS, then marked failed for good."""
    with con.transaction():
        row = _owned_open_task(con, task_id, robot_id)
        retry = row["attempts"] < MAX_ATTEMPTS
        if retry:
            con.execute("UPDATE tasks SET status = 'queued', robot_id = NULL, updated_at = now() WHERE task_id = %s",
                        (task_id,))
            con.execute("INSERT INTO task_events (task_id, status, robot_id, detail) VALUES (%s, 'queued', %s, %s)",
                        (task_id, robot_id, f"retry after failure: {reason}"))
        else:
            con.execute("UPDATE tasks SET status = 'failed', finished_at = now(), updated_at = now() "
                        "WHERE task_id = %s", (task_id,))
            con.execute("INSERT INTO task_events (task_id, status, robot_id, detail) VALUES (%s, 'failed', %s, %s)",
                        (task_id, robot_id, f"gave up after {row['attempts']} attempts: {reason}"))
        return retry, row["priority"]


def return_to_queue(con, task_ids: list[int], detail: str) -> int:
    """Tasks whose robot stopped responding go back to 'queued' (the Redis lease already expired)."""
    if not task_ids:
        return 0
    with con.transaction():
        rows = con.execute("""
            UPDATE tasks SET status = 'queued', robot_id = NULL, updated_at = now()
             WHERE task_id = ANY(%s) AND status IN ('assigned', 'in_progress')
            RETURNING task_id""", (task_ids,)).fetchall()
        for r in rows:
            con.execute("INSERT INTO task_events (task_id, status, detail) VALUES (%s, 'queued', %s)",
                        (r["task_id"], detail))
        return len(rows)


def waiting_tasks(con) -> list[tuple[int, int, int]]:
    """(task_id, priority, created_ms) for every task the database says is waiting: used to rebuild the queue."""
    return [(r["task_id"], r["priority"], r["ms"]) for r in con.execute(
        "SELECT task_id, priority, (extract(epoch FROM created_at) * 1000)::bigint AS ms "
        "FROM tasks WHERE status = 'queued'")]


# ---------------------------------------------------------------- live metrics (GET /metrics, /dashboard)
def event_totals(con) -> dict[str, int]:
    """Every status change ever recorded, by status: monotonic counters that survive API restarts."""
    return {r["status"]: r["n"] for r in con.execute("SELECT status::text, count(*) AS n FROM task_events GROUP BY 1")}


def activity(con, seconds: float = 60) -> dict:
    """What happened in the last `seconds`: events by kind, and how long tasks waited and took."""
    since = "now() - make_interval(secs => %(s)s)"
    counts = con.execute(f"""
        SELECT CASE WHEN status = 'queued' AND detail LIKE 'lease expired%%' THEN 'requeued_silent_robot'
                    WHEN status = 'queued' AND detail LIKE 'retry%%' THEN 'requeued_after_failure'
                    WHEN status = 'queued' THEN 'created'
                    ELSE status::text END AS kind, count(*) AS n
          FROM task_events WHERE happened_at > {since} GROUP BY 1""", {"s": seconds}).fetchall()
    # Wait: from the task (re)entering the queue to a robot claiming it. Cycle: from that claim to completion.
    waits = con.execute(f"""
        SELECT extract(epoch FROM e.happened_at - prev.happened_at) AS s
          FROM task_events e
          CROSS JOIN LATERAL (SELECT happened_at FROM task_events p
                               WHERE p.task_id = e.task_id AND p.happened_at < e.happened_at AND p.status = 'queued'
                               ORDER BY p.happened_at DESC LIMIT 1) prev
         WHERE e.status = 'assigned' AND e.happened_at > {since}""", {"s": seconds}).fetchall()
    cycles = con.execute(f"""
        SELECT extract(epoch FROM e.happened_at - prev.happened_at) AS s
          FROM task_events e
          CROSS JOIN LATERAL (SELECT happened_at FROM task_events p
                               WHERE p.task_id = e.task_id AND p.happened_at < e.happened_at AND p.status = 'assigned'
                               ORDER BY p.happened_at DESC LIMIT 1) prev
         WHERE e.status = 'completed' AND e.happened_at > {since}""", {"s": seconds}).fetchall()
    return {"window_seconds": seconds, "events": {r["kind"]: r["n"] for r in counts},
            "wait_seconds": _quantiles([float(r["s"]) for r in waits]),
            "cycle_seconds": _quantiles([float(r["s"]) for r in cycles])}


def recent_events(con, limit: int = 20) -> list[dict]:
    return con.execute("""
        SELECT e.task_id, e.status::text AS status, e.robot_id, e.detail, e.happened_at, t.rack, t.destination
          FROM task_events e JOIN tasks t USING (task_id)
         ORDER BY e.happened_at DESC LIMIT %s""", (limit,)).fetchall()


def _quantiles(xs: list[float]) -> dict:
    if not xs:
        return {"n": 0, "p50": None, "p95": None, "max": None}
    xs.sort()
    return {"n": len(xs), "p50": round(xs[len(xs) // 2], 3), "p95": round(xs[min(int(len(xs) * 0.95), len(xs) - 1)], 3),
            "max": round(xs[-1], 3)}

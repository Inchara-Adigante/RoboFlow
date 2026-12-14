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


def complete_task(con, task_id: int, robot_id: str) -> float:
    """Mark the task done; returns the seconds since this robot claimed it."""
    with con.transaction():
        _owned_open_task(con, task_id, robot_id)
        con.execute("UPDATE tasks SET status = 'completed', finished_at = now(), updated_at = now() "
                    "WHERE task_id = %s", (task_id,))
        con.execute("INSERT INTO task_events (task_id, status, robot_id) VALUES (%s, 'completed', %s)",
                    (task_id, robot_id))
        return con.execute("""SELECT extract(epoch FROM clock_timestamp() - max(happened_at))::float AS s
                                FROM task_events WHERE task_id = %s AND status = 'assigned'""",
                           (task_id,)).fetchone()["s"] or 0.0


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


def return_to_queue(con, task_ids: list[int], detail: str) -> list[int]:
    """Tasks whose robot stopped responding go back to 'queued'. Returns the ids that were still open (a task
    completed or failed just before its lease ran out is left alone)."""
    if not task_ids:
        return []
    with con.transaction():
        rows = con.execute("""
            UPDATE tasks SET status = 'queued', robot_id = NULL, updated_at = now()
             WHERE task_id = ANY(%s) AND status IN ('assigned', 'in_progress')
            RETURNING task_id""", (task_ids,)).fetchall()
        for r in rows:
            con.execute("INSERT INTO task_events (task_id, status, detail) VALUES (%s, 'queued', %s)",
                        (r["task_id"], detail))
        return [r["task_id"] for r in rows]


def waiting_tasks(con) -> list[tuple[int, int, int]]:
    """(task_id, priority, created_ms) for every task the database says is waiting: used to rebuild the queue."""
    return [(r["task_id"], r["priority"], r["ms"]) for r in con.execute(
        "SELECT task_id, priority, (extract(epoch FROM created_at) * 1000)::bigint AS ms "
        "FROM tasks WHERE status = 'queued'")]


# ---------------------------------------------------------------- robots
ROBOT_COLUMNS = "robot_id, status::text AS status, battery::float AS battery, last_seen, offline_since, offline_reason, breakdowns"


def touch_robot(con, robot_id: str, battery: float | None = None) -> dict:
    """Record that a robot was heard from (registering it on first contact); keeps its last battery if none given."""
    return con.execute(f"""
        INSERT INTO robots (robot_id, battery) VALUES (%s, %s)
        ON CONFLICT (robot_id) DO UPDATE SET last_seen = now(), battery = coalesce(EXCLUDED.battery, robots.battery)
        RETURNING {ROBOT_COLUMNS}""", (robot_id, battery)).fetchone()


def open_tasks_of(con, robot_id: str) -> list[int]:
    return [r["task_id"] for r in con.execute(
        "SELECT task_id FROM tasks WHERE robot_id = %s AND status IN ('assigned', 'in_progress') ORDER BY task_id",
        (robot_id,))]


def robot_offline(con, robot_id: str, reason: str) -> list[tuple[int, bool, int]]:
    """The robot broke down. It gets no more work; each task it held counts a failed attempt and is retried by
    another robot (or given up after MAX_ATTEMPTS). Returns (task_id, retried, priority) per task."""
    with con.transaction():
        touch_robot(con, robot_id)
        con.execute("""UPDATE robots SET status = 'offline', offline_since = coalesce(offline_since, now()),
                              offline_reason = %s, breakdowns = breakdowns + (status = 'active')::int
                        WHERE robot_id = %s""", (reason, robot_id))
        return [(task_id, *fail_task(con, task_id, robot_id, f"robot offline: {reason}"))
                for task_id in open_tasks_of(con, robot_id)]


def robot_online(con, robot_id: str) -> dict:
    with con.transaction():
        touch_robot(con, robot_id)
        return con.execute(f"""UPDATE robots SET status = 'active', offline_since = NULL, offline_reason = NULL
                                WHERE robot_id = %s RETURNING {ROBOT_COLUMNS}""", (robot_id,)).fetchone()


def list_robots(con) -> list[dict]:
    return con.execute(f"""
        SELECT {ROBOT_COLUMNS}, round(extract(epoch FROM now() - last_seen)::numeric, 1)::float AS seconds_since_seen,
               (SELECT count(*) FROM tasks t WHERE t.robot_id = r.robot_id
                                             AND t.status IN ('assigned', 'in_progress')) AS open_tasks
          FROM robots r ORDER BY length(robot_id), robot_id""").fetchall()


# ---------------------------------------------------------------- live statistics
def recent_stats(con, window_seconds: int = 120, bucket_seconds: int = 5) -> dict:
    """Completions per bucket over the window (oldest first), plus the last minute's throughput and task times."""
    buckets = window_seconds // bucket_seconds
    counts = {r["ago"]: r["n"] for r in con.execute("""
        SELECT floor(extract(epoch FROM clock_timestamp() - happened_at) / %(b)s)::int AS ago, count(*) AS n
          FROM task_events
         WHERE status = 'completed' AND happened_at > clock_timestamp() - make_interval(secs => %(w)s)
         GROUP BY 1""", {"b": bucket_seconds, "w": window_seconds})}
    minute = con.execute("""
        SELECT count(*) FILTER (WHERE status = 'completed') AS completed,
               count(*) FILTER (WHERE status = 'queued' AND detail IS NOT NULL) AS requeued,
               count(*) FILTER (WHERE status = 'failed') AS failed
          FROM task_events WHERE happened_at > clock_timestamp() - interval '1 minute'""").fetchone()
    times = con.execute("""
        SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY s) AS p50,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY s) AS p95
          FROM (SELECT extract(epoch FROM c.happened_at - a.happened_at) AS s
                  FROM task_events c
                  CROSS JOIN LATERAL (SELECT max(happened_at) AS happened_at FROM task_events
                                       WHERE task_id = c.task_id AND status = 'assigned'
                                         AND happened_at <= c.happened_at) a
                 WHERE c.status = 'completed' AND c.happened_at > clock_timestamp() - interval '5 minutes') d
        """).fetchone()
    return {"bucket_seconds": bucket_seconds,
            "completed_per_bucket": [counts.get(ago, 0) for ago in range(buckets - 1, -1, -1)],
            "last_minute": minute,
            "task_seconds_last_5_min": {k: round(v, 3) if v is not None else None for k, v in times.items()}}

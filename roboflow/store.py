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

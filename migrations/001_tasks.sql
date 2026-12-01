-- 001 Tasks: "bring the bin from rack B3 to packing station P1", and their history.

CREATE TYPE task_status AS ENUM ('queued', 'assigned', 'in_progress', 'completed', 'failed', 'cancelled');

CREATE TABLE tasks (
    task_id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    request_id       text UNIQUE CHECK (length(request_id) BETWEEN 8 AND 100),   -- client retry key
    rack             text        NOT NULL,
    destination      text        NOT NULL,
    priority         smallint    NOT NULL DEFAULT 3 CHECK (priority BETWEEN 1 AND 5),  -- 1 = most urgent
    status           task_status NOT NULL DEFAULT 'queued',
    robot_id         text,
    attempts         integer     NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    estimated_moves  integer     NOT NULL CHECK (estimated_moves >= 0),
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    finished_at      timestamptz,
    CHECK ((status IN ('completed', 'failed', 'cancelled')) = (finished_at IS NOT NULL)),
    CHECK (status NOT IN ('assigned', 'in_progress') OR robot_id IS NOT NULL)
);
COMMENT ON TABLE tasks IS 'Inventory moves requested through the API; the source of truth for task state';
COMMENT ON COLUMN tasks.estimated_moves IS 'A* moves from the rack pick face to the destination, computed when the task is created';

CREATE INDEX tasks_open ON tasks (priority, created_at) WHERE status IN ('queued', 'assigned', 'in_progress');

CREATE TABLE task_events (
    task_id     bigint      NOT NULL REFERENCES tasks ON DELETE CASCADE,
    status      task_status NOT NULL,
    robot_id    text,
    detail      text,
    happened_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
COMMENT ON TABLE task_events IS 'Every status change of every task: the audit trail used for benchmarks and recovery analysis';
CREATE INDEX task_events_task ON task_events (task_id, happened_at);

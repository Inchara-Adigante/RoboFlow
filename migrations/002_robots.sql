-- 002 Robots: which robots exist, whether they can take work, when they were last heard from.

CREATE TYPE robot_status AS ENUM ('active', 'offline');

CREATE TABLE robots (
    robot_id       text PRIMARY KEY CHECK (length(robot_id) BETWEEN 1 AND 20),
    status         robot_status NOT NULL DEFAULT 'active',
    battery        numeric(4, 1) CHECK (battery BETWEEN 0 AND 100),     -- % as last reported
    last_seen      timestamptz  NOT NULL DEFAULT now(),
    offline_since  timestamptz,
    offline_reason text,
    breakdowns     integer      NOT NULL DEFAULT 0 CHECK (breakdowns >= 0),
    CHECK ((status = 'offline') = (offline_since IS NOT NULL))
);
COMMENT ON TABLE robots IS 'Registered on first contact; an offline robot gets no work until it is back online';

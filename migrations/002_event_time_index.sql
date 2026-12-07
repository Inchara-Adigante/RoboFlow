-- 002 Live metrics read recent task events ("completed in the last minute", the latest events on the dashboard).

CREATE INDEX task_events_time ON task_events (happened_at, status);

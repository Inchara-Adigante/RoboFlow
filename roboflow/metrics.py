"""
Prometheus metrics for GET /metrics.

    counted as they happen (per API process)
        roboflow_http_requests_total{method, route, status}
        roboflow_http_request_duration_seconds{route}          histogram
        roboflow_tasks_finished_total{outcome}                  completed / failed
        roboflow_tasks_requeued_total{reason}                   lease_expired / robot_failed / robot_offline / forgotten
        roboflow_task_duration_seconds                          claim -> completion, histogram

    read when scraped (the same for every API process: they come from PostgreSQL and Redis)
        roboflow_tasks{status}                                  tasks by status
        roboflow_queue_depth{state}                             ready / leased
        roboflow_robots{status}                                 active / offline
        roboflow_robot_battery_percent{robot}
        roboflow_robot_seconds_since_seen{robot}

With several uvicorn workers each process keeps its own counters; Prometheus sums them per target, or run one
worker per container (the Docker setup does).
"""
import logging

from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest
from prometheus_client.core import GaugeMetricFamily

from roboflow import store

log = logging.getLogger("roboflow")
REGISTRY = CollectorRegistry()

REQUESTS = Counter("roboflow_http_requests", "HTTP requests handled", ["method", "route", "status"],
                   registry=REGISTRY)
LATENCY = Histogram("roboflow_http_request_duration_seconds", "Time to handle a request", ["route"],
                    buckets=(0.002, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5), registry=REGISTRY)
FINISHED = Counter("roboflow_tasks_finished", "Tasks that reached a final state", ["outcome"], registry=REGISTRY)
REQUEUED = Counter("roboflow_tasks_requeued", "Tasks put back in the queue for another robot", ["reason"],
                   registry=REGISTRY)
TASK_SECONDS = Histogram("roboflow_task_duration_seconds", "From a robot claiming a task to completing it",
                         buckets=(0.1, 0.5, 1, 2, 5, 10, 30, 60, 120, 300, 600), registry=REGISTRY)


class StateCollector:
    """Gauges read from PostgreSQL and Redis at scrape time."""

    def __init__(self, app):
        self.app = app

    def collect(self):
        tasks = GaugeMetricFamily("roboflow_tasks", "Tasks by status", labels=["status"])
        queue = GaugeMetricFamily("roboflow_queue_depth", "Tasks in the Redis queue", labels=["state"])
        robots = GaugeMetricFamily("roboflow_robots", "Robots by status", labels=["status"])
        battery = GaugeMetricFamily("roboflow_robot_battery_percent", "Last reported charge", labels=["robot"])
        seen = GaugeMetricFamily("roboflow_robot_seconds_since_seen", "Seconds since the robot was heard from",
                                 labels=["robot"])
        try:
            with self.app.state.pool.connection(timeout=2) as con:
                counts = store.status_counts(con)
                fleet = store.list_robots(con)
            for status in ("queued", "assigned", "in_progress", "completed", "failed", "cancelled"):
                tasks.add_metric([status], counts.get(status, 0))
            for status in ("active", "offline"):
                robots.add_metric([status], sum(r["status"] == status for r in fleet))
            for r in fleet:
                seen.add_metric([r["robot_id"]], r["seconds_since_seen"])
                if r["battery"] is not None:
                    battery.add_metric([r["robot_id"]], r["battery"])
            for state, n in self.app.state.queue.depth().items():
                queue.add_metric([state], n)
        except Exception:                               # a scrape during an outage reports what it can
            log.exception("metrics: could not read PostgreSQL/Redis")
        yield from (tasks, queue, robots, battery, seen)


def render() -> bytes:
    return generate_latest(REGISTRY)

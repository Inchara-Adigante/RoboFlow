"""
Live metrics: GET /metrics (Prometheus text format), GET /metrics/summary (JSON) and the /dashboard page.

Task and queue numbers are read from PostgreSQL and Redis on every scrape, not counted inside the API process, so
they are right with several API workers and survive restarts:

    roboflow_tasks{status}                     tasks in each state now
    roboflow_task_events_total{status}         every status change ever recorded (counters: use rate() on them)
    roboflow_queue_ready / _leased             tasks waiting in Redis / held by a robot
    roboflow_leases_expired_not_swept          robots gone silent whose task the sweeper hasn't requeued yet
    roboflow_robots_working                    distinct robots holding a lease
    roboflow_queue_wait_seconds{quantile}      last 5 minutes: queued until a robot claimed it
    roboflow_task_cycle_seconds{quantile}      last 5 minutes: claimed until completed

Request metrics are per API process (the usual Prometheus model: each worker is scraped as its own target):

    roboflow_http_requests_total{method,route,status}
    roboflow_http_request_duration_seconds{route}   histogram
    roboflow_lease_sweeps_total, roboflow_sweep_requeued_total
"""
import threading
import time
from bisect import bisect_left

BUCKETS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0)


class Http:
    """Request counts and latency histograms per route template (e.g. /tasks/{task_id}), thread-safe."""

    def __init__(self):
        self._lock = threading.Lock()
        self.requests: dict[tuple[str, str, int], int] = {}
        self.hist: dict[str, list[int]] = {}             # route -> counts per bucket (+ one for +Inf)
        self.sums: dict[str, float] = {}
        self.sweeps = 0
        self.sweep_requeued = 0

    def observe(self, method: str, route: str, status: int, seconds: float) -> None:
        i = bisect_left(BUCKETS, seconds)
        with self._lock:
            key = (method, route, status)
            self.requests[key] = self.requests.get(key, 0) + 1
            h = self.hist.setdefault(route, [0] * (len(BUCKETS) + 1))
            h[i] += 1
            self.sums[route] = self.sums.get(route, 0.0) + seconds

    def swept(self, requeued: int) -> None:
        with self._lock:
            self.sweeps += 1
            self.sweep_requeued += requeued

    def latency_quantile(self, q: float, routes: set[str] | None = None) -> float | None:
        """Approximate quantile from the histogram (upper bucket bound), in seconds."""
        with self._lock:
            counts = [0] * (len(BUCKETS) + 1)
            for route, h in self.hist.items():
                if routes is None or route in routes:
                    counts = [a + b for a, b in zip(counts, h)]
        total = sum(counts)
        if not total:
            return None
        need, seen = q * total, 0
        for i, n in enumerate(counts):
            seen += n
            if seen >= need:
                return BUCKETS[i] if i < len(BUCKETS) else float("inf")
        return None

    def render(self) -> list[str]:
        with self._lock:
            requests, hist, sums = dict(self.requests), {k: list(v) for k, v in self.hist.items()}, dict(self.sums)
            sweeps, requeued = self.sweeps, self.sweep_requeued
        out = ["# HELP roboflow_http_requests_total HTTP requests handled by this API process.",
               "# TYPE roboflow_http_requests_total counter"]
        for (method, route, status), n in sorted(requests.items()):
            out.append(f'roboflow_http_requests_total{{method="{method}",route="{route}",status="{status}"}} {n}')
        out += ["# HELP roboflow_http_request_duration_seconds Time to handle a request, by route.",
                "# TYPE roboflow_http_request_duration_seconds histogram"]
        for route, h in sorted(hist.items()):
            cum = 0
            for le, n in zip((*BUCKETS, "+Inf"), h):
                cum += n
                out.append(f'roboflow_http_request_duration_seconds_bucket{{route="{route}",le="{le}"}} {cum}')
            out.append(f'roboflow_http_request_duration_seconds_sum{{route="{route}"}} {sums[route]:.6f}')
            out.append(f'roboflow_http_request_duration_seconds_count{{route="{route}"}} {cum}')
        out += gauge("roboflow_lease_sweeps_total", "Lease-expiry sweeps run by this process.", sweeps, "counter")
        out += gauge("roboflow_sweep_requeued_total", "Tasks this process requeued after their robot went silent.",
                     requeued, "counter")
        return out


class Middleware:
    """Pure ASGI (cheaper than BaseHTTPMiddleware): times every request and labels it by its route template."""

    def __init__(self, app, http: Http):
        self.app, self.http = app, http

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        start, status = time.perf_counter(), [500]

        async def capture(message):
            if message["type"] == "http.response.start":
                status[0] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, capture)
        finally:
            route = scope.get("route")
            # Unmatched paths share one label, so scanners can't create a new time series per URL.
            label = getattr(route, "path", None) or "unmatched"
            self.http.observe(scope["method"], label, status[0], time.perf_counter() - start)


def gauge(name: str, help_: str, value, kind: str = "gauge", labels: dict | None = None) -> list[str]:
    lab = "{" + ",".join(f'{k}="{v}"' for k, v in labels.items()) + "}" if labels else ""
    return [f"# HELP {name} {help_}", f"# TYPE {name} {kind}", f"{name}{lab} {value}"]


def labelled(name: str, help_: str, kind: str, label: str, values: dict) -> list[str]:
    out = [f"# HELP {name} {help_}", f"# TYPE {name} {kind}"]
    out += [f'{name}{{{label}="{k}"}} {v}' for k, v in sorted(values.items())]
    return out


STATUSES = ("queued", "assigned", "in_progress", "completed", "failed", "cancelled")


def render(tasks: dict, totals: dict, queue: dict, recent: dict, http: Http) -> str:
    out = labelled("roboflow_tasks", "Tasks in each state (PostgreSQL).", "gauge", "status",
                   {s: tasks.get(s, 0) for s in STATUSES})
    out += labelled("roboflow_task_events_total", "Task status changes ever recorded (PostgreSQL).", "counter",
                    "status", {s: totals.get(s, 0) for s in STATUSES})
    out += gauge("roboflow_queue_ready", "Tasks waiting in the Redis queue.", queue["ready"])
    out += gauge("roboflow_queue_leased", "Tasks leased to a robot.", queue["leased"])
    out += gauge("roboflow_leases_expired_not_swept", "Leases past their deadline, not requeued yet.",
                 queue["expired_not_swept"])
    out += gauge("roboflow_robots_working", "Distinct robots holding a lease.", len(set(queue["holders"].values())))
    for name, key, help_ in [("roboflow_queue_wait_seconds", "wait_seconds", "Queued until claimed, last 5 minutes."),
                             ("roboflow_task_cycle_seconds", "cycle_seconds", "Claimed until completed, last 5 minutes.")]:
        q = recent[key]
        out += [f"# HELP {name} {help_}", f"# TYPE {name} summary"]
        for quantile, k in (("0.5", "p50"), ("0.95", "p95")):
            if q[k] is not None:
                out.append(f'{name}{{quantile="{quantile}"}} {q[k]}')
        out.append(f"{name}_count {q['n']}")
    out += http.render()
    return "\n".join(out) + "\n"

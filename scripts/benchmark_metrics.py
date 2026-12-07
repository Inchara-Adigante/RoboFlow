"""
What live monitoring costs. Writes docs/metrics_benchmark.json.

    1. per request   the metrics middleware around a trivial ASGI endpoint, with and without it (in process,
                     no network), 20,000 calls each: the extra microseconds every API request pays
    2. per scrape    GET /metrics and GET /metrics/summary against the real API (uvicorn, PostgreSQL, Redis) with
                     1,000 / 10,000 / 100,000 finished tasks in the database (3 events each, spread over the last
                     hour, so about 1 in 12 fall in the 5-minute window): median and p95 of 20 scrapes

Usage: python scripts/benchmark_metrics.py
"""
import asyncio
import json
import os
import statistics
import sys
import time
from pathlib import Path

import httpx
import psycopg

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
from roboflow import metrics  # noqa: E402


def per_request(calls: int = 20_000) -> dict:
    async def endpoint(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    class Route:
        path = "/tasks/{task_id}"

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(message):
        pass

    async def run(app) -> float:
        t0 = time.perf_counter()
        for _ in range(calls):
            await app({"type": "http", "method": "GET", "route": Route}, receive, send)
        return (time.perf_counter() - t0) / calls * 1e6

    wrapped = metrics.Middleware(endpoint, metrics.Http())
    bare = min(asyncio.run(run(endpoint)) for _ in range(3))
    timed = min(asyncio.run(run(wrapped)) for _ in range(3))
    out = {"calls": calls, "bare_us": round(bare, 2), "with_metrics_us": round(timed, 2),
           "overhead_us_per_request": round(timed - bare, 2)}
    print("per request", out, flush=True)
    return out


SEED = """
WITH new AS (
    INSERT INTO tasks (rack, destination, priority, estimated_moves, status, robot_id, attempts, created_at,
                       updated_at, finished_at)
    SELECT 'B3', 'P' || (1 + i %% 6), 3, 40, 'completed', 'R' || (1 + i %% 10), 1, at, at + interval '40 seconds',
           at + interval '40 seconds'
      FROM (SELECT i, now() - make_interval(secs => (%(n)s - i) * 3600.0 / %(n)s + 41) AS at
              FROM generate_series(1, %(n)s) i) s
    RETURNING task_id, created_at, robot_id)
INSERT INTO task_events (task_id, status, robot_id, happened_at)
SELECT task_id, 'queued'::task_status, NULL, created_at FROM new
UNION ALL SELECT task_id, 'assigned'::task_status, robot_id, created_at + interval '5 seconds' FROM new
UNION ALL SELECT task_id, 'completed'::task_status, robot_id, created_at + interval '40 seconds' FROM new
"""


def per_scrape(sizes=(1_000, 10_000, 100_000), scrapes: int = 20) -> list[dict]:
    import load_test
    proc, url = load_test.start_server(workers=1)
    db = os.getenv("DATABASE_URL_BENCH", "postgresql:///roboflow_bench")
    rows = []
    try:
        with httpx.Client(base_url=url, timeout=60) as c, psycopg.connect(db, autocommit=True) as con:
            for n in sizes:
                con.execute("TRUNCATE tasks RESTART IDENTITY CASCADE")
                con.execute(SEED, {"n": n})
                con.execute("ANALYZE tasks; ANALYZE task_events")
                recent = con.execute("SELECT count(*) FROM task_events WHERE happened_at > now() - interval '5 minutes'"
                                     ).fetchone()[0]
                row = {"tasks": n, "events": 3 * n, "events_last_5_min": recent}
                for path in ("/metrics", "/metrics/summary"):
                    c.get(path)                                  # warm up
                    times = []
                    for _ in range(scrapes):
                        t0 = time.perf_counter()
                        assert c.get(path).status_code == 200
                        times.append((time.perf_counter() - t0) * 1000)
                    times.sort()
                    key = path.strip("/").replace("/", "_")
                    row[f"{key}_ms_median"] = round(statistics.median(times), 1)
                    row[f"{key}_ms_p95"] = round(times[int(len(times) * 0.95) - 1], 1)
                rows.append(row)
                print("per scrape", row, flush=True)
    finally:
        proc.terminate()
        proc.wait()
    return rows


def main() -> None:
    out = {"per_request": per_request(), "per_scrape": per_scrape()}
    (ROOT / "docs" / "metrics_benchmark.json").write_text(json.dumps(out, indent=2) + "\n")
    print("wrote docs/metrics_benchmark.json")


if __name__ == "__main__":
    main()

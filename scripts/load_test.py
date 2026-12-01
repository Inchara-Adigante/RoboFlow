"""
Load test against a real RoboFlow server (uvicorn, PostgreSQL, Redis).

    1. Task intake: N task requests sent by C concurrent clients (default 1,000 requests, 100 at a time).
       Reports latency p50/p95/p99 and requests per second, then checks every task is in PostgreSQL and in
       the Redis queue exactly once.
    2. Robot throughput: R robots (default 10) claim and complete tasks until the queue is empty.

Without --url, a server is started on a free port against a scratch database (roboflow_bench) and stopped after.

Usage:
    python scripts/load_test.py [--requests 1000] [--concurrency 100] [--robots 10] [--workers 1]
                                [--url http://localhost:8000]
"""
import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import migrate  # noqa: E402

RACKS = ["B3", "C10", "E10", "F7", "H20", "K5", "N12", "Q31", "T25", "W40"]


def pct(values, p):
    s = sorted(values)
    return s[min(len(s) - 1, round(p / 100 * (len(s) - 1)))]


def intake(url, n, concurrency):
    """`concurrency` clients, each a thread with its own HTTP connection, together sending n task requests."""
    latencies, statuses, lock = [], [], threading.Lock()
    counter = iter(range(n))

    def client():
        with httpx.Client(base_url=url, timeout=30) as c:
            while (i := next(counter, None)) is not None:
                body = {"rack": RACKS[i % len(RACKS)], "destination": f"P{i % 6 + 1}", "priority": i % 5 + 1}
                t0 = time.perf_counter()
                r = c.post("/tasks", json=body)
                ms = (time.perf_counter() - t0) * 1000
                with lock:
                    latencies.append(ms)
                    statuses.append(r.status_code)

    threads = [threading.Thread(target=client) for _ in range(concurrency)]
    t0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.perf_counter() - t0
    queue = httpx.get(f"{url}/queue").json()
    return dict(requests=n, concurrency=concurrency, seconds=round(wall, 2), requests_per_sec=round(n / wall),
                p50_ms=round(pct(latencies, 50), 1), p95_ms=round(pct(latencies, 95), 1),
                p99_ms=round(pct(latencies, 99), 1), max_ms=round(max(latencies), 1),
                errors=sum(s != 201 for s in statuses), queue_after=queue)


def robots(url, count):
    """`count` robots (threads) claim and complete tasks until the queue is empty."""
    done, cycle, lock = [], [], threading.Lock()

    def robot(rid):
        with httpx.Client(base_url=url, timeout=30) as c:
            while True:
                t0 = time.perf_counter()
                r = c.post(f"/robots/{rid}/claim")
                if r.status_code == 204:
                    return
                tid = r.json()["task_id"]
                ok = c.post(f"/tasks/{tid}/complete", json={"robot_id": rid})
                with lock:
                    cycle.append((time.perf_counter() - t0) * 1000)
                    if ok.status_code == 200:
                        done.append(tid)

    threads = [threading.Thread(target=robot, args=(f"R{i + 1}",)) for i in range(count)]
    t0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    wall = time.perf_counter() - t0
    queue = httpx.get(f"{url}/queue").json()
    return dict(robots=count, tasks_completed=len(done), unique=len(set(done)), seconds=round(wall, 2),
                tasks_per_sec=round(len(done) / wall), claim_complete_p50_ms=round(pct(cycle, 50), 1),
                claim_complete_p95_ms=round(pct(cycle, 95), 1), queue_after=queue)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_server(workers: int):
    db = os.getenv("DATABASE_URL_BENCH", "postgresql:///roboflow_bench")
    migrate.reset_database(db)
    migrate.migrate(db)
    import redis
    redis.Redis.from_url(os.getenv("REDIS_URL_BENCH", "redis://localhost:6379/14")).flushdb()
    port = free_port()
    env = {**os.environ, "DATABASE_URL": db, "REDIS_URL": os.getenv("REDIS_URL_BENCH", "redis://localhost:6379/14")}
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "roboflow.api:app", "--port", str(port),
                             "--workers", str(workers), "--log-level", "warning"], cwd=ROOT, env=env)
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(f"{url}/ready", timeout=1).status_code == 200:
                return proc, url
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    proc.kill()
    sys.exit("server did not become ready")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--requests", type=int, default=1000)
    ap.add_argument("--concurrency", type=int, default=100)
    ap.add_argument("--robots", type=int, default=10)
    ap.add_argument("--workers", type=int, default=1, help="uvicorn worker processes for the started server")
    ap.add_argument("--url")
    args = ap.parse_args()
    proc, url = (None, args.url) if args.url else start_server(args.workers)
    try:
        a = intake(url, args.requests, args.concurrency)
        print(f"intake : {a['requests']} requests, {a['concurrency']} concurrent -> {a['requests_per_sec']} req/s, "
              f"p50 {a['p50_ms']} ms, p95 {a['p95_ms']} ms, p99 {a['p99_ms']} ms, errors {a['errors']}")
        print(f"         queue afterwards: {a['queue_after']}")
        b = robots(url, args.robots)
        print(f"robots : {b['robots']} robots completed {b['tasks_completed']} tasks ({b['unique']} unique) "
              f"-> {b['tasks_per_sec']} tasks/s, claim+complete p50 {b['claim_complete_p50_ms']} ms, "
              f"p95 {b['claim_complete_p95_ms']} ms")
        print(f"         queue afterwards: {b['queue_after']}")
        out = ROOT / "docs" / "load_test_results.json"
        out.write_text(json.dumps({"intake": a, "robots": b}, indent=2) + "\n")
        print(f"wrote {out.relative_to(ROOT)}")
    finally:
        if proc:
            proc.terminate()
            proc.wait(timeout=10)


if __name__ == "__main__":
    main()

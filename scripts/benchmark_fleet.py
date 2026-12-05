"""
Fleet benchmarks on the 50 x 50 warehouse. Writes docs/fleet_benchmark.json.

    1. scaling      200 tasks queued at once, 1 / 2 / 5 / 10 robots (mean of 3 seeds); the same runs also give
                    routing under traffic: planning time, failed plans and waiting as the floor gets busier
    2. allocation   tasks arriving over time, nearest free robot vs. longest-free robot (mean of 3 seeds)
    3. live         10 simulated robots doing 200 tasks through the real backend: tasks created with POST /tasks,
                    claimed from the Redis queue with POST /robots/{id}/claim, reported with POST /tasks/{id}/complete

Usage: python scripts/benchmark_fleet.py [--skip-live]
"""
import argparse
import json
import statistics
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
from roboflow.fleet import Fleet, random_tasks  # noqa: E402
from roboflow.grid import Warehouse  # noqa: E402

WH = Warehouse.from_file(ROOT / "layouts" / "warehouse_50x50.txt")
SEEDS = (1, 2, 3)


def mean_stats(runs: list[dict]) -> dict:
    keys = ["tasks_per_100_ticks", "mean_cycle_ticks", "mean_wait_for_robot", "travel_efficiency", "step_asides"]
    return {k: round(statistics.mean(r[k] for r in runs), 3 if k == "travel_efficiency" else 2) for k in keys}


ROUTING: list[dict] = []


def scaling() -> list[dict]:
    rows = []
    for robots in (1, 2, 5, 10):
        runs = []
        for seed in SEEDS:
            f = Fleet(WH, robots=robots)
            for rack, station in random_tasks(WH, 200, seed=seed):
                f.submit(rack, station)
            f.run_until_done()
            runs.append(f.stats())
        rows.append({"robots": robots, **mean_stats(runs)})
        print(f"scaling  {robots:>2} robots: {rows[-1]}", flush=True)
        ROUTING.append({
            "robots": robots,
            "plan_ms_p50": round(statistics.mean(r["plan_ms_p50"] for r in runs), 3),
            "plan_ms_p95": round(statistics.mean(r["plan_ms_p95"] for r in runs), 2),
            "plans_per_task": round(statistics.mean(r["plans"] / r["tasks"] for r in runs), 2),
            "failed_plans_per_task": round(statistics.mean(r["plan_retries"] / r["tasks"] for r in runs), 2),
            "waits_per_task": round(statistics.mean(r["waits"] / r["tasks"] for r in runs), 1),
            "travel_efficiency": round(statistics.mean(r["travel_efficiency"] for r in runs), 3)})
        print(f"routing  {robots:>2} robots: {ROUTING[-1]}", flush=True)
    base = rows[0]["tasks_per_100_ticks"]
    for r in rows:
        r["speedup_vs_1_robot"] = round(r["tasks_per_100_ticks"] / base, 2)
    return rows


def allocation() -> list[dict]:
    rows = []
    for every in (24, 16):                          # a new task every N ticks: moderate and heavy load
        for strategy in ("first_free", "nearest"):
            runs = []
            for seed in SEEDS:
                f = Fleet(WH, robots=10, allocation=strategy)
                for i, (rack, station) in enumerate(random_tasks(WH, 300, seed=seed)):
                    while f.t < i * every:
                        f.step()
                    f.submit(rack, station)
                f.run_until_done()
                runs.append(f.stats())
            rows.append({"new_task_every_ticks": every, "allocation": strategy, **mean_stats(runs)})
            print(f"alloc    every {every:>2} {strategy:<10}: {rows[-1]}", flush=True)
    return rows


def live(n_tasks: int = 200, robots: int = 10) -> dict:
    import load_test
    proc, url = load_test.start_server(workers=1)
    calls = 0
    try:
        with httpx.Client(base_url=url, timeout=30) as c:
            for i, (rack, station) in enumerate(random_tasks(WH, n_tasks, seed=7)):
                c.post("/tasks", json={"rack": rack, "destination": station, "priority": i % 5 + 1}).raise_for_status()
                calls += 1
            f = Fleet(WH, robots=robots, allocation="external")
            reported, next_ask = 0, {r.robot_id: 0 for r in f.robots}
            t0 = time.perf_counter()
            while reported < n_tasks:
                for r in f.free_robots():
                    if r.task is None and f.t >= next_ask[r.robot_id]:
                        res = c.post(f"/robots/{r.robot_id}/claim", params={"lease_seconds": 120})
                        calls += 1
                        if res.status_code == 204:
                            next_ask[r.robot_id] = f.t + 20      # queue empty: ask again later
                            continue
                        task = res.json()
                        f.assign(r.robot_id, task["rack"], task["destination"], ref=task["task_id"])
                done_before = len(f.finished)
                f.step()
                for task in f.finished[done_before:]:
                    c.post(f"/tasks/{task.ref}/complete", json={"robot_id": task.robot}).raise_for_status()
                    calls += 1
                    reported += 1
                if f.t > 50_000:
                    raise TimeoutError("live run did not finish")
            wall = time.perf_counter() - t0
            queue = c.get("/queue").json()
            by_db = {t["task_id"]: t for t in c.get("/tasks", params={"status": "completed", "limit": 500}).json()}
        mismatched = sum(1 for t in f.finished if by_db[t.ref]["robot_id"] != t.robot)
        s = f.stats()
        out = {"robots": robots, "tasks": n_tasks, "simulated_ticks": s["ticks"], "wall_seconds": round(wall, 2),
               "tasks_per_second_wall": round(n_tasks / wall, 1), "api_calls": calls,
               "tasks_per_100_ticks": s["tasks_per_100_ticks"], "travel_efficiency": s["travel_efficiency"],
               "queue_after": queue, "robot_recorded_correctly": mismatched == 0}
        print(f"live     {out}", flush=True)
        return out
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--skip-live", action="store_true", help="only the simulation benchmarks (no PostgreSQL/Redis)")
    args = ap.parse_args()
    results = {"scaling": scaling()}
    results["routing_under_traffic"] = ROUTING
    results["allocation"] = allocation()
    if not args.skip_live:
        results["live"] = live()
    (ROOT / "docs" / "fleet_benchmark.json").write_text(json.dumps(results, indent=2) + "\n")
    print("wrote docs/fleet_benchmark.json")


if __name__ == "__main__":
    main()

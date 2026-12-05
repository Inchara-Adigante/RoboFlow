"""
Failure-recovery benchmarks on the 50 x 50 warehouse, 10 robots. Writes docs/recovery_benchmark.json.

    1. breakdowns     200 tasks, robots break down at random (per robot, per working tick), repaired after 60 ticks
    2. blocked aisles 200 tasks, 0 / 10 / 25 / 50 random aisle cells blocked at tick 100 while robots are moving
    3. batteries      200 tasks, unlimited vs. 600- and 400-move batteries charging on the dock
    4. live chaos     10 simulated robots, 200 tasks through the real backend while robots fail: half of the
                      breakdowns are reported (POST /robots/{id}/offline); the other half go silent for longer than
                      their lease, so the lease runs out. Working robots send heartbeats listing the tasks they have.

Every scenario checks: every task done exactly once (none lost, none repeated) and no collisions (checked every tick).
Simulation results are the mean of 3 seeds.

Usage: python scripts/benchmark_recovery.py [--skip-live | --live-only]
"""
import argparse
import json
import os
import random
import statistics
import sys
import time
from collections import Counter
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
from roboflow.fleet import Battery, Fleet, random_tasks  # noqa: E402
from roboflow.grid import LayoutError, Warehouse  # noqa: E402

WH = Warehouse.from_file(ROOT / "layouts" / "warehouse_50x50.txt")
SEEDS = (1, 2, 3)
TASKS = 200


def exactly_once(f: Fleet, n: int) -> bool:
    ids = [t.task_id for t in f.finished]
    return len(ids) == n == len(set(ids)) and not f.pending


def fleet_run(seed: int, **kw) -> Fleet:
    f = Fleet(WH, robots=10, seed=seed, **kw)
    for rack, station in random_tasks(WH, TASKS, seed=seed):
        f.submit(rack, station)
    f.run_until_done(max_ticks=100_000)
    assert exactly_once(f, TASKS), "a task was lost or done twice"
    return f


def summarize(runs: list[dict], keys: list[str]) -> dict:
    return {k: round(statistics.mean(r[k] for r in runs), 2) for k in keys}


def with_baseline(rows: list[dict]) -> list[dict]:
    base = rows[0]["tasks_per_100_ticks"]
    for r in rows:
        r["throughput_vs_no_failures"] = f"{100 * r['tasks_per_100_ticks'] / base:.0f}%"
    return rows


def breakdowns() -> list[dict]:
    rows = []
    for rate in (0.0, 0.001, 0.002, 0.005):
        runs = [fleet_run(seed, breakdown_rate=rate, repair_ticks=60).stats() for seed in SEEDS]
        rows.append({"breakdown_rate": rate, **summarize(runs, ["tasks_per_100_ticks", "breakdowns", "tasks_retried",
                                                                "mean_recovery_ticks", "mean_cycle_ticks"]),
                     "lost": 0, "done_twice": 0})
        print(f"breakdowns rate {rate:<6}: {rows[-1]}", flush=True)
    return with_baseline(rows)


def blocked_aisles() -> list[dict]:
    rows = []
    aisle = [c for c in WH.free_cells() if WH.kind(c) == "."]
    for n_blocked in (0, 10, 25, 50):
        runs = []
        for seed in SEEDS:
            f = Fleet(WH, robots=10, seed=seed)
            for rack, station in random_tasks(WH, TASKS, seed=seed):
                f.submit(rack, station)
            for _ in range(100):
                f.step()
            rng, blocked = random.Random(seed), 0
            for cell in rng.sample(aisle, len(aisle)):
                if blocked == n_blocked:
                    break
                try:
                    f.block(cell)
                    blocked += 1
                except (ValueError, LayoutError):     # a robot is there, or it would wall a rack in
                    continue
            f.run_until_done(max_ticks=100_000)
            assert exactly_once(f, TASKS)
            runs.append(f.stats())
        rows.append({"blocked_cells": n_blocked, **summarize(runs, ["tasks_per_100_ticks", "travel_efficiency",
                                                                    "replans", "mean_cycle_ticks"])})
        print(f"blocked {n_blocked:>2}: {rows[-1]}", flush=True)
    return with_baseline(rows)


def batteries() -> list[dict]:
    rows = []
    for label, pack in (("unlimited", None), ("600 moves", Battery(moves_per_charge=600)),
                        ("400 moves", Battery(moves_per_charge=400))):
        runs = [fleet_run(seed, battery=pack).stats() for seed in SEEDS]
        rows.append({"battery": label, **summarize(runs, ["tasks_per_100_ticks", "mean_wait_for_robot"]),
                     "lowest_battery": min(r["lowest_battery"] for r in runs),
                     "flat_batteries": sum(r["flat_batteries"] for r in runs)})
        print(f"battery {label:<9}: {rows[-1]}", flush=True)
    return with_baseline(rows)


def live(n_tasks: int = TASKS, robots: int = 10, failures: int = 20, lease: float = 2.0) -> dict:
    """The fleet drives the real API while robots fail. Recovery time = breakdown -> another robot claims the task."""
    os.environ["ROBOFLOW_REQUEUE_EVERY"] = "0.5"         # lease sweeper interval for the started server
    import load_test
    proc, url = load_test.start_server(workers=1)
    rng = random.Random(5)
    calls = Counter()
    try:
        with httpx.Client(base_url=url, timeout=30) as c:
            def api(method, path, **kw):
                parts = path.strip("/").split("/")
                label = parts[-1] if len(parts) == 3 else ("create task" if method == "POST" else "read " + parts[0])
                calls[label] += 1
                return c.request(method, path, **kw)

            for i, (rack, station) in enumerate(random_tasks(WH, n_tasks, seed=8)):
                api("POST", "/tasks", json={"rack": rack, "destination": station, "priority": i % 5 + 1}).raise_for_status()
            f = Fleet(WH, robots=robots, allocation="external", repair_ticks=40)
            next_ask = {r.robot_id: 0 for r in f.robots}
            silent: set[str] = set()                     # broken without telling anyone
            benched: set[str] = set()                    # reported offline, waiting for repair
            log: list[str] = []                          # how each breakdown happened
            broke_at: list[tuple[int, float, str]] = []  # (backend task id, wall time, how) per breakdown
            fail_ticks = sorted(rng.sample(range(30, 1500), failures))
            done, t0 = 0, time.perf_counter()
            while True:
                status = api("GET", "/queue").json()["tasks"] if f.t % 50 == 0 else {}
                if status and status.get("completed", 0) + status.get("failed", 0) == n_tasks:
                    break
                if fail_ticks and f.t >= fail_ticks[0]:
                    fail_ticks.pop(0)
                    working = [r for r in f.robots if r.task and r.phase != "broken"]
                    if working:
                        r = rng.choice(working)
                        how = "reported" if len(log) % 2 == 0 else "silent"
                        log.append(how)
                        # A silent robot is down for ~4 s of wall time, longer than its 2 s lease.
                        task = f.break_down(r.robot_id, repair_ticks=40 if how == "reported" else 400)
                        broke_at.append((task.ref, time.time(), how))
                        if how == "reported":
                            api("POST", f"/robots/{r.robot_id}/offline", json={"reason": "simulated fault"})
                        else:
                            silent.add(r.robot_id)
                        if how == "reported":
                            benched.add(r.robot_id)
                        f.released.clear()               # the backend decides what happens to the task
                for r in f.robots:                       # repaired robots come back
                    if r.phase == "returning" and r.breakdowns and r.robot_id in silent:
                        silent.discard(r.robot_id)              # rebooted: tells the API it holds nothing
                        api("POST", f"/robots/{r.robot_id}/heartbeat", json={"task_ids": []})
                    elif r.phase == "returning" and r.robot_id in benched:
                        benched.discard(r.robot_id)
                        api("POST", f"/robots/{r.robot_id}/online")
                for r in f.free_robots():
                    if r.task is None and f.t >= next_ask[r.robot_id]:
                        res = api("POST", f"/robots/{r.robot_id}/claim", params={"lease_seconds": lease})
                        if res.status_code == 204:
                            next_ask[r.robot_id] = f.t + 20
                            continue
                        res.raise_for_status()
                        got = res.json()
                        f.assign(r.robot_id, got["rack"], got["destination"], ref=got["task_id"])
                if f.t % 10 == 0:                        # heartbeats from robots that are working
                    for r in f.robots:
                        if r.task and r.robot_id not in silent:
                            api("POST", f"/robots/{r.robot_id}/heartbeat",
                                json={"lease_seconds": lease, "task_ids": [r.task.ref]})
                before = len(f.finished)
                f.step()
                for task in f.finished[before:]:
                    res = api("POST", f"/tasks/{task.ref}/complete", json={"robot_id": task.robot})
                    if res.status_code == 200:
                        done += 1
                if not any(r.task for r in f.robots):
                    time.sleep(0.01)                     # waiting for a lease to run out: don't spin
                if f.t > 200_000:
                    raise TimeoutError("live chaos run did not finish")
            wall = time.perf_counter() - t0
            tasks = api("GET", "/tasks", params={"limit": 500, "status": "completed"}).json()
            failed = api("GET", "/tasks", params={"limit": 500, "status": "failed"}).json()
            recovery = {"reported": [], "silent": []}
            events = {t["task_id"]: api("GET", f"/tasks/{t['task_id']}").json()["events"] for t in tasks + failed}
            completed_events = sum(e["status"] == "completed" for ev in events.values() for e in ev)
            for ref, when, how in broke_at:              # breakdown -> the next robot to claim that task
                later = [e for e in events[ref] if e["status"] == "assigned" and _ts(e["happened_at"]) > when]
                if later:
                    recovery[how].append(_ts(later[0]["happened_at"]) - when)
            robots_after = api("GET", "/robots").json()
            queue = api("GET", "/queue").json()
        out = {"robots": robots, "tasks": n_tasks, "breakdowns": len(log),
               "reported": log.count("reported"), "silent": log.count("silent"),
               "completed": len(tasks), "failed_after_3_attempts": len(failed),
               "lost": n_tasks - len(tasks) - len(failed), "done_twice": completed_events - len(tasks),
               "recovery_seconds_reported": _stats(recovery["reported"]),
               "recovery_seconds_silent": _stats(recovery["silent"]),
               "lease_seconds": lease, "sweep_every_seconds": 0.5,
               "wall_seconds": round(wall, 1), "api_calls": dict(calls), "queue_after": queue["redis"],
               "robots_offline_after": sum(r["status"] == "offline" for r in robots_after)}
        print(f"live chaos: {out}", flush=True)
        return out
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def _ts(iso: str) -> float:
    from datetime import datetime
    return datetime.fromisoformat(iso).timestamp()


def _stats(xs: list[float]) -> dict:
    if not xs:
        return {}
    xs = sorted(xs)
    return {"n": len(xs), "median": round(statistics.median(xs), 3), "max": round(xs[-1], 3)}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--skip-live", action="store_true", help="only the simulation benchmarks (no PostgreSQL/Redis)")
    ap.add_argument("--live-only", action="store_true", help="only the live run; keeps the saved simulation results")
    args = ap.parse_args()
    out = ROOT / "docs" / "recovery_benchmark.json"
    if args.live_only:
        results = json.loads(out.read_text()) if out.exists() else {}
    else:
        results = {"breakdowns": breakdowns(), "blocked_aisles": blocked_aisles(), "batteries": batteries()}
    if not args.skip_live:
        results["live_chaos"] = live()
    out.write_text(json.dumps(results, indent=2) + "\n")
    print("wrote docs/recovery_benchmark.json")


if __name__ == "__main__":
    main()

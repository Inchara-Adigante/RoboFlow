"""
Fleet benchmarks on the 50 x 50 warehouse. Writes docs/fleet_benchmark.json.

    1. scaling      200 tasks queued at once, 1 / 2 / 5 / 10 robots (mean of 3 seeds)
    2. allocation   tasks arriving over time, nearest free robot vs. longest-free robot (mean of 3 seeds)
    3. recovery     10 robots, 200 tasks, under breakdowns, blocked aisles, battery faults and all three at once
                    (mean of 3 seeds): time until another robot takes a handed-back task, tasks lost, tasks done twice
    4. live         10 simulated robots doing 200 tasks through the real backend: tasks created with POST /tasks,
                    claimed from the Redis queue with POST /robots/{id}/claim, reported with POST /tasks/{id}/complete
    5. live recovery  the same with robots breaking down: half report it (POST /tasks/{id}/fail), half go silent and
                    their 2 s lease (renewed by heartbeats while working) runs out. Measures the wall time until
                    another robot claims the task, then checks PostgreSQL: every task completed exactly once.
    6. traffic      routing under traffic: 1 to 20 robots (the warehouse with 20 chargers), 200 tasks queued at once
                    (mean of 3 seeds). How much longer each trip takes than the shortest route on an empty floor,
                    split into detours and time held up by other robots; where and why robots get held up;
                    planner time. Run twice: robots whose packing station is taken wait where they stand (the
                    stage 3 behaviour) or drive to a spot near the station and queue there (the default now).

Usage: python scripts/benchmark_fleet.py [--skip-live] [--only scaling,allocation,recovery,live,live_recovery,traffic]
"""
import argparse
import json
import os
import random
import statistics
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
from roboflow.chaos import Chaos  # noqa: E402
from roboflow.fleet import Battery, Fleet, random_tasks  # noqa: E402
from roboflow.grid import Warehouse  # noqa: E402

WH = Warehouse.from_file(ROOT / "layouts" / "warehouse_50x50.txt")
SEEDS = (1, 2, 3)


def zone(wh: Warehouse, cell) -> str:
    """Which part of the floor a cell is in (see scripts/make_layout.py for the layout)."""
    r, c = cell
    if r >= wh.height - 3:
        return "in front of the packing stations"
    if r >= 42:
        return "staging area"
    if c >= wh.width - 3:
        return "charger lane"
    if r <= 1:
        return "top aisle"
    return "between the racks"


def pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(int(len(xs) * q), len(xs) - 1)]


def traffic() -> list[dict]:
    wh = Warehouse.from_file(ROOT / "layouts" / "warehouse_50x50_20.txt")
    rows = []
    for robots, queue in [(n, q) for q in (False, True) for n in (1, 2, 5, 10, 15, 20)]:
        trips, plans, held_at, why, ticks, done, step_asides, retries = [], [], {}, {}, 0, 0, 0, 0
        for seed in SEEDS:
            f = Fleet(wh, robots=robots, queue_near_station=queue)
            for rack, station in random_tasks(wh, 200, seed=seed):
                f.submit(rack, station)
            f.run_until_done()
            trips += [t for t in f.finished if t.ideal > 0]
            plans += f.plan_ms_found
            for cause, n in f.held_why.items():
                why[cause] = why.get(cause, 0) + n
            for cell, n in f.held_at.items():
                held_at[cell] = held_at.get(cell, 0) + n
            ticks, done = ticks + f.t, done + len(f.finished)
            step_asides, retries = step_asides + f.step_asides, retries + f.plan_failures
        stretch = [(t.moves + t.held) / t.ideal for t in trips]
        ideal = sum(t.ideal for t in trips)
        detour = sum(t.moves for t in trips) - ideal
        held = sum(t.held for t in trips)
        zones: dict[str, int] = {}
        for cell, n in held_at.items():
            zones[zone(wh, cell)] = zones.get(zone(wh, cell), 0) + n
        total_held = max(sum(zones.values()), 1)
        rows.append({
            "robots": robots,
            "waiting_for_a_taken_station": "near the station" if queue else "where the robot stands",
            "tasks_per_100_ticks": round(100 * done / ticks, 2),
            "trip_vs_shortest_median": round(statistics.median(stretch), 2),
            "trip_vs_shortest_p95": round(pct(stretch, 0.95), 2),
            "extra_travel_pct": round(100 * (detour + held) / ideal, 1),
            "extra_from_detours_pct": round(100 * detour / ideal, 1),
            "extra_from_being_held_pct": round(100 * held / ideal, 1),
            "trips_never_held_pct": round(100 * sum(t.held == 0 for t in trips) / len(trips), 1),
            "held_by_zone_pct": {z: round(100 * n / total_held, 1) for z, n in sorted(zones.items(), key=lambda x: -x[1])},
            "held_by_cause_pct": {c: round(100 * n / max(sum(why.values()), 1), 1)
                                  for c, n in sorted(why.items(), key=lambda x: -x[1])},
            "routes_per_task": round(len(plans) / done, 2),
            "failed_plans_per_task": round(retries / done, 2),
            "step_asides_per_100_tasks": round(100 * step_asides / done, 1),
            "plan_ms_median": round(statistics.median(plans), 3),      # plans that found a route
            "plan_ms_p95": round(pct(plans, 0.95), 3),
            "plan_ms_p99": round(pct(plans, 0.99), 3),
        })
        print(f"traffic  {robots:>2} robots, queue near station {queue}: {rows[-1]}", flush=True)
    return rows


def mean_stats(runs: list[dict]) -> dict:
    keys = ["tasks_per_100_ticks", "mean_cycle_ticks", "mean_wait_for_robot", "travel_efficiency", "step_asides"]
    return {k: round(statistics.mean(r[k] for r in runs), 3 if k == "travel_efficiency" else 2) for k in keys}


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


RECOVERY_SCENARIOS = [
    ("no failures", {}, False),
    ("breakdowns", {"breakdown_every": 60}, False),
    ("blocked aisles", {"block_every": 40}, False),
    ("battery, no faults", {}, True),
    ("battery faults", {"battery_fault_every": 80}, True),
    ("all three at once", {"breakdown_every": 80, "battery_fault_every": 120, "block_every": 60}, True),
]


def recovery(n_tasks: int = 200) -> list[dict]:
    """Failures on average every N ticks; breakdowns repaired after 150 ticks, boxes cleared after 120."""
    rows = []
    for name, rates, battery in RECOVERY_SCENARIOS:
        runs, recov, lost, twice = [], [], 0, 0
        for seed in SEEDS:
            f = Fleet(WH, robots=10, battery=Battery() if battery else None)
            for rack, station in random_tasks(WH, n_tasks, seed=seed):
                f.submit(rack, station)
            Chaos(f, seed=seed, **rates).run_until_done()        # raises on a collision or a lost/doubled task
            runs.append(f.stats())
            recov += f.recovery_ticks
            ids = [t.task_id for t in f.finished]
            lost += n_tasks - len(set(ids))
            twice += len(ids) - len(set(ids))
        rows.append({
            "scenario": name, "failures_injected_every_ticks": rates, "battery": battery,
            "failures": round(statistics.mean(r["failures"] for r in runs), 1),
            "tasks_retried": round(statistics.mean(r["tasks_retried"] for r in runs), 1),
            "tasks_per_100_ticks": round(statistics.mean(r["tasks_per_100_ticks"] for r in runs), 2),
            "recovery_ticks_median": statistics.median(recov) if recov else None,
            "recovery_ticks_p95": sorted(recov)[int(len(recov) * 0.95)] if recov else None,
            "recovery_ticks_max": max(recov, default=None),
            "tasks_lost": lost, "tasks_done_twice": twice,
        })
        print(f"recovery {name:<20}: {rows[-1]}", flush=True)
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


def live_recovery(n_tasks: int = 200, robots: int = 10, tick_seconds: float = 0.01, lease: float = 2.0,
                  beat_every: int = 25, fail_every: int = 120) -> dict:
    """
    One tick = `tick_seconds` of wall time, so leases and the sweeper run on real time. Working robots send a
    heartbeat every `beat_every` ticks. On average every `fail_every` ticks a working robot breaks down (repaired
    300 ticks later): every other one reports it, the rest go silent. A silent robot that comes back after repair
    tries to carry on with its old task; the API must refuse.
    """
    import load_test
    import psycopg
    os.environ["ROBOFLOW_REQUEUE_EVERY"] = "0.25"
    proc, url = load_test.start_server(workers=1)
    rng = random.Random(11)
    recoveries: dict[str, list[float]] = {"reported": [], "silent": []}
    handed_back: dict[int, tuple[float, str]] = {}      # task id -> (wall time, how)
    stale: dict[str, int] = {}                          # silent robot -> the task it still thinks it has
    counts = {"breakdowns": 0, "late_heartbeats_refused": 0, "late_heartbeats_accepted": 0,
              "heartbeats_refused_to_healthy_robots": 0, "completions_refused": 0, "given_up": 0}
    try:
        with httpx.Client(base_url=url, timeout=30) as c:
            for i, (rack, station) in enumerate(random_tasks(WH, n_tasks, seed=8)):
                c.post("/tasks", json={"rack": rack, "destination": station, "priority": i % 5 + 1}).raise_for_status()
            f = Fleet(WH, robots=robots, allocation="external")
            next_ask = {r.robot_id: 0 for r in f.robots}
            closed, t0 = 0, time.perf_counter()
            while closed < n_tasks:
                tick_start = time.perf_counter()
                working = [r for r in f.robots if r.task]
                if working and rng.random() < 1 / fail_every:
                    r = rng.choice(working)
                    ref, how = r.task.ref, ("reported", "silent")[counts["breakdowns"] % 2]
                    counts["breakdowns"] += 1
                    f.break_down(r.robot_id, repair_ticks=300)
                    f.returned.clear()
                    handed_back[ref] = (time.perf_counter(), how)
                    if how == "reported":
                        after = c.post(f"/tasks/{ref}/fail", json={"robot_id": r.robot_id, "reason": "breakdown"})
                        if after.json()["status"] == "failed":           # third failed attempt: given up for good
                            counts["given_up"] += 1
                            closed += 1
                            handed_back.pop(ref)
                    else:
                        stale[r.robot_id] = ref
                for rid, ref in list(stale.items()):                    # repaired: tries to resume its old task
                    if f._robot(rid).phase != "broken":
                        beat = c.post(f"/tasks/{ref}/heartbeat", json={"robot_id": rid, "lease_seconds": lease})
                        counts["late_heartbeats_refused" if beat.status_code == 409 else "late_heartbeats_accepted"] += 1
                        del stale[rid]
                for r in f.free_robots():
                    if r.task is None and f.t >= next_ask[r.robot_id]:
                        res = c.post(f"/robots/{r.robot_id}/claim", params={"lease_seconds": lease})
                        if res.status_code == 204:
                            next_ask[r.robot_id] = f.t + 20
                            continue
                        task = res.json()
                        if task["task_id"] in handed_back:
                            at, how = handed_back.pop(task["task_id"])
                            recoveries[how].append(time.perf_counter() - at)
                        f.assign(r.robot_id, task["rack"], task["destination"], ref=task["task_id"])
                if f.t % beat_every == 0:
                    for r in f.robots:
                        if r.task:
                            beat = c.post(f"/tasks/{r.task.ref}/heartbeat",
                                          json={"robot_id": r.robot_id, "lease_seconds": lease})
                            counts["heartbeats_refused_to_healthy_robots"] += beat.status_code == 409
                done_before = len(f.finished)
                f.step()
                for task in f.finished[done_before:]:
                    res = c.post(f"/tasks/{task.ref}/complete", json={"robot_id": task.robot})
                    counts["completions_refused"] += res.status_code == 409
                    closed += 1
                if f.t > 60_000:
                    raise TimeoutError("live recovery run did not finish")
                time.sleep(max(0.0, tick_seconds - (time.perf_counter() - tick_start)))
            wall = time.perf_counter() - t0
        with psycopg.connect(os.getenv("DATABASE_URL_BENCH", "postgresql:///roboflow_bench")) as con:
            by_status = dict(con.execute("SELECT status::text, count(*) FROM tasks GROUP BY 1").fetchall())
            completions = [n for (n,) in con.execute(
                "SELECT count(*) FILTER (WHERE status = 'completed') FROM task_events GROUP BY task_id")]
            retried = con.execute("SELECT count(*) FROM tasks WHERE attempts > 1").fetchone()[0]
    finally:
        proc.terminate()
        proc.wait(timeout=10)

    def summary(xs):
        return {"n": len(xs), "median_s": round(statistics.median(xs), 2) if xs else None,
                "max_s": round(max(xs), 2) if xs else None}
    out = {"robots": robots, "tasks": n_tasks, "tick_seconds": tick_seconds, "lease_seconds": lease,
           "heartbeat_every_ticks": beat_every, "sweep_every_seconds": 0.25, "wall_seconds": round(wall, 1),
           **counts, "recovery_after_reported_failure": summary(recoveries["reported"]),
           "recovery_after_silent_robot": summary(recoveries["silent"]),
           "tasks_by_status": by_status, "tasks_retried": retried,
           "tasks_lost": n_tasks - by_status.get("completed", 0) - by_status.get("failed", 0),
           "tasks_completed_twice": sum(1 for n in completions if n > 1)}
    print(f"live recovery {out}", flush=True)
    return out


PARTS = {"scaling": scaling, "allocation": allocation, "recovery": recovery, "live": live,
         "live_recovery": live_recovery, "traffic": traffic}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--skip-live", action="store_true", help="only the simulation benchmarks (no PostgreSQL/Redis)")
    ap.add_argument("--only", help="comma-separated parts to run; the others keep their numbers in the JSON")
    args = ap.parse_args()
    parts = args.only.split(",") if args.only else list(PARTS)
    if args.skip_live:
        parts = [p for p in parts if not p.startswith("live")]
    out_file = ROOT / "docs" / "fleet_benchmark.json"
    results = json.loads(out_file.read_text()) if args.only and out_file.exists() else {}
    for part in parts:
        results[part] = PARTS[part]()
    out_file.write_text(json.dumps(results, indent=2) + "\n")
    print("wrote docs/fleet_benchmark.json")


if __name__ == "__main__":
    main()

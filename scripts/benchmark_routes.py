"""
Routing benchmark on the default 50 x 50 warehouse: every rack pick face to every packing station
(the main task type), with A* and with Dijkstra for comparison.

Usage: python scripts/benchmark_routes.py
"""
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from roboflow.grid import Warehouse  # noqa: E402
from roboflow.pathfinding import astar  # noqa: E402

LAYOUT = Path(__file__).resolve().parents[1] / "layouts" / "warehouse_50x50.txt"


def run(wh, pairs, **kw):
    t0 = time.perf_counter()
    routes = [astar(wh, a, b, **kw) for a, b in pairs]
    elapsed = time.perf_counter() - t0
    return routes, elapsed


def main() -> None:
    wh = Warehouse.from_file(LAYOUT)
    pairs = [(wh.locate(r), p) for r in wh.racks for p in wh.packing.values()]
    print(f"{wh.width} x {wh.height} warehouse, {len(wh.racks):,} racks, {len(wh.packing)} packing stations: "
          f"{len(pairs):,} rack-to-station routes\n")
    print(f"{'algorithm':<22}{'ms/route':>10}{'cells explored':>16}{'mean moves':>12}{'max moves':>11}")
    for name, kw in (("A*", {}), ("A*, turn cost 1", {"turn_cost": 1.0}), ("Dijkstra", {"heuristic": False})):
        routes, elapsed = run(wh, pairs, **kw)
        print(f"{name:<22}{elapsed / len(pairs) * 1000:>10.3f}{statistics.mean(r.expanded for r in routes):>16.0f}"
              f"{statistics.mean(r.moves for r in routes):>12.1f}{max(r.moves for r in routes):>11}")


if __name__ == "__main__":
    main()

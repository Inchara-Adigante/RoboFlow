"""
Random failures for stress tests and benchmarks, reproducible from a seed.

Call tick() before every Fleet.step(). On average every `breakdown_every` ticks a robot that is working on a task
breaks down (repaired `repair_ticks` later); every `battery_fault_every` ticks a working robot's battery loses most
of its charge; every `block_every` ticks a box drops in an aisle and is cleared `block_ticks` later.
"""
import random

from roboflow.fleet import Fleet
from roboflow.grid import FLOOR, Cell


class Chaos:
    def __init__(self, fleet: Fleet, seed: int = 0, breakdown_every: int | None = None,
                 battery_fault_every: int | None = None, block_every: int | None = None,
                 repair_ticks: int = 150, block_ticks: int = 120):
        if battery_fault_every and not fleet.battery:
            raise ValueError("battery faults need a fleet with a Battery")
        self.f, self.rng = fleet, random.Random(seed)
        self.breakdown_every, self.battery_fault_every, self.block_every = breakdown_every, battery_fault_every, block_every
        self.repair_ticks, self.block_ticks = repair_ticks, block_ticks
        self.unblock_at: dict[Cell, int] = {}
        wh = fleet.wh
        # Aisle cells: plain floor with exactly two open neighbours, where a dropped box really gets in the way.
        self.aisles = [c for c in wh.free_cells() if wh.kind(c) == FLOOR and len(list(wh.neighbors(c))) == 2]

    def _happens(self, every: int | None) -> bool:
        return bool(every) and self.rng.random() < 1 / every

    def tick(self) -> None:
        f = self.f
        for cell, t in list(self.unblock_at.items()):
            if f.t >= t:
                f.unblock(cell)
                del self.unblock_at[cell]
        working = [r for r in f.robots if r.task is not None]
        if working and self._happens(self.breakdown_every):
            f.break_down(self.rng.choice(working).robot_id, repair_ticks=self.repair_ticks)
        working = [r for r in f.robots if r.task is not None]
        if working and self._happens(self.battery_fault_every):
            r = self.rng.choice(working)
            f.drain(r.robot_id, r.charge * 0.9)
        if self._happens(self.block_every):
            taken = {r.pos for r in f.robots}
            options = [c for c in self.aisles if c not in taken and c not in self.unblock_at]
            if options:
                cell = self.rng.choice(options)
                f.block(cell)
                self.unblock_at[cell] = f.t + self.block_ticks

    def run_until_done(self, max_ticks: int = 100_000) -> None:
        f = self.f
        while f.pending or any(r.task for r in f.robots):
            if f.t >= max_ticks:
                raise TimeoutError(f"tasks still open after {max_ticks} ticks (gridlock?)")
            self.tick()
            f.step()

"""
Render docs/images/congestion.png: where robots are held up by other robots, before and after queueing near a
taken packing station. 20 robots on the 20-charger warehouse, 200 tasks queued at once, seed 1.

Usage: pip install -r requirements-dev.txt && python scripts/congestion_map.py
"""
import sys
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from roboflow.fleet import Fleet, random_tasks  # noqa: E402
from roboflow.grid import Warehouse  # noqa: E402

CELL, PAD, HEADER, GAP = 9, 12, 58, 24
FLOOR, RACK, WALL, PACK, CHARGE, INK, MUTED = "#f4f2ea", "#cfcabc", "#4a4a4a", "#e0a526", "#7fb3d5", "#1d2422", "#5f6b67"
HEAT = [(255, 214, 153), (240, 140, 60), (200, 50, 50), (110, 10, 40)]        # light to dark


def heat(x: float) -> tuple[int, int, int]:
    x = max(0.0, min(1.0, x)) * (len(HEAT) - 1)
    i = min(int(x), len(HEAT) - 2)
    f = x - i
    return tuple(round(a + (b - a) * f) for a, b in zip(HEAT[i], HEAT[i + 1]))


def run(wh: Warehouse, queue: bool) -> Fleet:
    f = Fleet(wh, robots=20, queue_near_station=queue)
    for rack, station in random_tasks(wh, 200, seed=1):
        f.submit(rack, station)
    f.run_until_done()
    return f


def panel(img: Image.Image, wh: Warehouse, f: Fleet, x0: int, title: str, scale: int) -> None:
    d = ImageDraw.Draw(img)
    held = sum(f.held_at.values())
    d.text((x0, 10), title, fill=INK)
    d.text((x0, 26), f"{f.t} ticks for 200 tasks   ·   {held:,} robot-ticks held up", fill=MUTED)
    for r, row in enumerate(wh.rows):
        for c, ch in enumerate(row):
            n = f.held_at.get((r, c), 0)
            color = heat(n / scale) if n else {"#": RACK, "X": WALL, "P": PACK, "C": CHARGE}.get(ch, FLOOR)
            x, y = x0 + c * CELL, HEADER + r * CELL
            d.rectangle([x, y, x + CELL - 1, y + CELL - 1], fill=color)


def main() -> None:
    wh = Warehouse.from_file(ROOT / "layouts" / "warehouse_50x50_20.txt")
    before, after = run(wh, False), run(wh, True)
    scale = max(max(before.held_at.values()), max(after.held_at.values())) * 0.6
    w = wh.width * CELL
    img = Image.new("RGB", (2 * w + GAP + 2 * PAD, HEADER + wh.height * CELL + 40), "#ffffff")
    panel(img, wh, before, PAD, "Before: wait where you stand when your station is taken", scale)
    panel(img, wh, after, PAD + w + GAP, "After: drive near the station and queue there", scale)
    d = ImageDraw.Draw(img)
    y = HEADER + wh.height * CELL + 12
    for i in range(60):
        d.rectangle([PAD + i * 3, y, PAD + i * 3 + 2, y + 10], fill=heat(i / 59))
    d.text((PAD + 190, y), "ticks robots spent held up in a cell (darker = more)   grey = racks   "
                           "orange = packing stations   blue = chargers", fill=MUTED)
    out = ROOT / "docs" / "images" / "congestion.png"
    img.save(out)
    print(f"wrote {out}: held-up ticks {sum(before.held_at.values())} -> {sum(after.held_at.values())}")


if __name__ == "__main__":
    main()

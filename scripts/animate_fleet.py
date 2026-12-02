"""
Render the fleet as an animated GIF: docs/images/fleet.gif.

10 robots on the 50 x 50 warehouse, tasks arriving every few ticks. A robot is drawn hollow when empty and filled
while carrying a bin; its last few cells fade behind it.

Usage: pip install -r requirements-dev.txt && python scripts/animate_fleet.py [--ticks 420]
"""
import argparse
import sys
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from roboflow.fleet import Fleet, random_tasks  # noqa: E402
from roboflow.grid import Warehouse  # noqa: E402

CELL, PAD, HEADER = 10, 10, 40
FLOOR, RACK, WALL, PACK, CHARGE, INK = "#f4f2ea", "#b9b3a3", "#4a4a4a", "#e0a526", "#7fb3d5", "#1d2422"
ROBOT_COLORS = ["#d1495b", "#00798c", "#edae49", "#30638e", "#6a4c93", "#2a9d8f", "#e76f51", "#8ab17d",
                "#bc6c25", "#5e548e"]


def background(wh: Warehouse) -> Image.Image:
    w, h = wh.width * CELL + 2 * PAD, wh.height * CELL + 2 * PAD + HEADER
    img = Image.new("RGB", (w, h), "#ffffff")
    d = ImageDraw.Draw(img)
    for r, row in enumerate(wh.rows):
        for c, ch in enumerate(row):
            color = {"#": RACK, "X": WALL, "P": PACK, "C": CHARGE}.get(ch, FLOOR)
            x, y = PAD + c * CELL, PAD + HEADER + r * CELL
            d.rectangle([x, y, x + CELL - 1, y + CELL - 1], fill=color)
    return img


def frame(base: Image.Image, f: Fleet, trails: dict) -> Image.Image:
    img = base.copy()
    d = ImageDraw.Draw(img)
    d.text((PAD, 8), f"tick {f.t:>4}    tasks done {len(f.finished):>3}    waiting {len(f.pending):>2}    "
                     f"10 robots, 0 collisions", fill=INK)
    d.text((PAD, 22), "robot: hollow = empty, filled = carrying a bin   grey = racks   "
                      "orange = packing stations   blue = chargers", fill="#5f6b67")
    for i, r in enumerate(f.robots):
        color = ROBOT_COLORS[i % len(ROBOT_COLORS)]
        for k, (tr, tc) in enumerate(trails[r.robot_id][:-1]):
            x, y = PAD + tc * CELL + 3, PAD + HEADER + tr * CELL + 3
            d.rectangle([x, y, x + 3, y + 3], fill=color if k >= len(trails[r.robot_id]) - 4 else "#d8d4c8")
        row, col = r.pos
        x, y = PAD + col * CELL, PAD + HEADER + row * CELL
        carrying = r.phase in ("to_drop", "dropping")
        d.ellipse([x, y, x + CELL - 1, y + CELL - 1], fill=color if carrying else "#ffffff", outline=color, width=2)
    return img


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ticks", type=int, default=420)
    ap.add_argument("--every", type=int, default=9, help="a new task every N ticks")
    args = ap.parse_args()
    wh = Warehouse.from_file(ROOT / "layouts" / "warehouse_50x50.txt")
    f = Fleet(wh, robots=10, allocation="nearest")
    tasks = iter(random_tasks(wh, 10_000, seed=11))
    base = background(wh)
    trails = {r.robot_id: [r.pos] for r in f.robots}
    frames = []
    for tick in range(args.ticks):
        if tick % args.every == 0:
            f.submit(*next(tasks))
        f.step()                                   # raises CollisionError if two robots ever meet
        for r in f.robots:
            trails[r.robot_id] = (trails[r.robot_id] + [r.pos])[-8:]
        frames.append(frame(base, f, trails).quantize(colors=64))
    out = ROOT / "docs" / "images" / "fleet.gif"
    frames[0].save(out, save_all=True, append_images=frames[1:], duration=80, loop=0, optimize=True)
    print(f"wrote {out.relative_to(ROOT)}: {len(frames)} frames, {out.stat().st_size / 1e6:.1f} MB, "
          f"{len(f.finished)} tasks done")


if __name__ == "__main__":
    main()

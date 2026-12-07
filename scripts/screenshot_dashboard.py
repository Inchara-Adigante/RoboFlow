"""
Capture docs/images/dashboard.png: the /dashboard page while 10 simulated robots work through the live backend
(a few of them breaking down, half of those going silent), as in benchmark_fleet.py's live recovery run.

Usage: pip install -r requirements-dev.txt && playwright install chromium && python scripts/screenshot_dashboard.py
       (needs PostgreSQL and Redis; CHROMIUM=/path/to/chrome uses an existing Chromium instead)
"""
import os
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def main() -> None:
    import benchmark_fleet
    from playwright.sync_api import sync_playwright

    os.environ["ROBOFLOW_REQUEUE_EVERY"] = "0.25"
    import load_test
    real_start = load_test.start_server
    started = {}

    def start_and_remember(workers):                 # reuse the benchmark's server: same setup as its numbers
        proc, url = real_start(workers)
        started["url"] = url
        return proc, url

    load_test.start_server = start_and_remember
    run = threading.Thread(target=benchmark_fleet.live_recovery, kwargs={"n_tasks": 400, "tick_seconds": 0.02},
                           daemon=True)
    run.start()
    while "url" not in started and run.is_alive():
        run.join(0.1)
    out = ROOT / "docs" / "images" / "dashboard.png"
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.getenv("CHROMIUM") or None)
        page = browser.new_page(viewport={"width": 1100, "height": 900}, device_scale_factor=2)
        page.goto(f"{started['url']}/dashboard")
        page.wait_for_timeout(40_000)                # let the chart fill and a silent robot show up
        page.screenshot(path=str(out), full_page=True)
        browser.close()
    print(f"wrote {out}")
    run.join()


if __name__ == "__main__":
    main()

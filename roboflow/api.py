"""
RoboFlow API.

Run:  uvicorn roboflow.api:app --reload      then open http://localhost:8000/docs
The warehouse layout comes from ROBOFLOW_LAYOUT (default: layouts/small.txt).
"""
import os
from pathlib import Path

from fastapi import FastAPI

from roboflow.grid import Warehouse

LAYOUT = Path(os.getenv("ROBOFLOW_LAYOUT", Path(__file__).resolve().parents[1] / "layouts" / "small.txt"))
warehouse = Warehouse.from_file(LAYOUT)

app = FastAPI(title="RoboFlow", version="0.1.0",
              description="Intelligent warehouse robot simulator: routing, scheduling and recovery.")


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/warehouse")
def get_warehouse() -> dict:
    """The floor plan: size, racks, packing stations, chargers and the layout as text rows."""
    return {"width": warehouse.width, "height": warehouse.height, "racks": len(warehouse.racks),
            "packing_stations": warehouse.packing, "chargers": warehouse.chargers,
            "obstacles": sorted(warehouse.obstacles), "layout": warehouse.render().splitlines()}

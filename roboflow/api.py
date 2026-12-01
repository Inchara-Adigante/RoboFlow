"""
RoboFlow API.

Run:  uvicorn roboflow.api:app --reload      then open http://localhost:8000/docs
The warehouse layout comes from ROBOFLOW_LAYOUT (default: layouts/warehouse_50x50.txt, sized for 10 robots).
"""
import os
from pathlib import Path

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from roboflow.grid import Warehouse
from roboflow.pathfinding import astar

LAYOUT = Path(os.getenv("ROBOFLOW_LAYOUT", Path(__file__).resolve().parents[1] / "layouts" / "warehouse_50x50.txt"))
warehouse = Warehouse.from_file(LAYOUT)

app = FastAPI(title="RoboFlow", version="0.1.0",
              description="Intelligent warehouse robot simulator: routing, scheduling and recovery.")


class RouteRequest(BaseModel):
    origin: str = Field(examples=["C1"], description="Rack (e.g. B2), packing station (P1..) or charger (C1..)")
    destination: str = Field(examples=["P3"])
    avoid: list[tuple[int, int]] = Field(default_factory=list, description="Extra cells to keep out of, [row, col]")
    turn_cost: float = Field(0.0, ge=0, le=10, description="Extra cost per turn; > 0 prefers straighter routes")


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/warehouse")
def get_warehouse() -> dict:
    """The floor plan: size, racks, packing stations, chargers and the layout as text rows."""
    return {"width": warehouse.width, "height": warehouse.height, "racks": len(warehouse.racks),
            "packing_stations": warehouse.packing, "chargers": warehouse.chargers,
            "obstacles": sorted(warehouse.obstacles), "layout": warehouse.render().splitlines()}


@app.post("/routes")
def plan_route(req: RouteRequest) -> dict:
    """Plan a route between two named places with A*, around racks, walls and obstacles."""
    try:
        start, goal = warehouse.locate(req.origin), warehouse.locate(req.destination)
    except KeyError as e:
        raise HTTPException(404, str(e.args[0])) from e
    r = astar(warehouse, start, goal, avoid=set(req.avoid), turn_cost=req.turn_cost)
    if r is None:
        raise HTTPException(409, f"no route from {req.origin} to {req.destination} right now")
    return {"origin": req.origin.upper(), "destination": req.destination.upper(), "moves": r.moves,
            "turns": r.turns, "cost": r.cost, "cells_explored": r.expanded, "path": r.path,
            "picture": warehouse.render(r.path).splitlines()}

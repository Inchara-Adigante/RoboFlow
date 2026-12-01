"""
RoboFlow API.

Run:  uvicorn roboflow.api:app --reload      then open http://localhost:8000/docs
"""
from fastapi import FastAPI

app = FastAPI(title="RoboFlow", version="0.1.0",
              description="Intelligent warehouse robot simulator: routing, scheduling and recovery.")


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}

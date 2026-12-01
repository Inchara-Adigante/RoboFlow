from fastapi.testclient import TestClient

from roboflow.api import app


def test_health():
    assert TestClient(app).get("/health").json() == {"status": "ok"}


def test_warehouse_endpoint():
    w = TestClient(app).get("/warehouse").json()
    assert (w["width"], w["height"], w["racks"]) == (20, 10, 48)
    assert w["packing_stations"]["P1"] == [9, 9] and len(w["layout"]) == 10

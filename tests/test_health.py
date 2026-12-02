"""API: health, the default 50 x 50 warehouse, and route planning."""
from fastapi.testclient import TestClient

from roboflow.api import app

client = TestClient(app)


def test_health():
    assert client.get("/health").json() == {"status": "ok"}


def test_default_warehouse_is_50_by_50_for_10_robots():
    w = client.get("/warehouse").json()
    assert (w["width"], w["height"], w["racks"]) == (50, 50, 1050)
    assert len(w["packing_stations"]) == 6 and len(w["chargers"]) == 10       # one dock per robot
    assert w["packing_stations"]["P1"] == [49, 4] and len(w["layout"]) == 50


def test_route_endpoint():
    r = client.post("/routes", json={"origin": "ch1", "destination": "b3", "turn_cost": 1}).json()
    assert (r["origin"], r["destination"], r["moves"], r["turns"]) == ("CH1", "B3", 49, 1)
    assert r["path"][0] == [2, 49] and r["picture"][2].endswith("S")
    assert client.post("/routes", json={"origin": "CH1", "destination": "Z99"}).status_code == 404
    boxed_in = client.post("/routes", json={"origin": "CH1", "destination": "P1",
                                            "avoid": [[1, 49], [2, 48], [3, 49]]})   # all three exits taken
    assert boxed_in.status_code == 409

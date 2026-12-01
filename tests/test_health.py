from fastapi.testclient import TestClient

from roboflow.api import app


def test_health():
    assert TestClient(app).get("/health").json() == {"status": "ok"}


def test_warehouse_endpoint():
    w = TestClient(app).get("/warehouse").json()
    assert (w["width"], w["height"], w["racks"]) == (20, 10, 48)
    assert w["packing_stations"]["P1"] == [9, 9] and len(w["layout"]) == 10


def test_route_endpoint():
    c = TestClient(app)
    r = c.post("/routes", json={"origin": "c1", "destination": "r2", "turn_cost": 1}).json()
    assert (r["origin"], r["destination"], r["moves"], r["turns"]) == ("C1", "R2", 26, 1)
    assert r["path"][0] == [9, 0] and r["picture"][9].startswith("S")
    assert c.post("/routes", json={"origin": "C1", "destination": "Z99"}).status_code == 404
    walled = c.post("/routes", json={"origin": "C1", "destination": "P1",
                                     "avoid": [[8, 0], [9, 1]]})          # box the charger in
    assert walled.status_code == 409

from fastapi.testclient import TestClient

from roboflow.api import app


def test_health():
    assert TestClient(app).get("/health").json() == {"status": "ok"}

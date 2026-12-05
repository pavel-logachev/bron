from fastapi.testclient import TestClient

from bron.config import Settings
from bron.main import create_app


def test_health(tmp_path) -> None:
    client = TestClient(create_app(Settings(database_path=str(tmp_path / "h.db")), workers=False))
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"

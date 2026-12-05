from fastapi.testclient import TestClient

from bron.config import Settings
from bron.main import create_app


def test_health(tmp_path) -> None:
    client = TestClient(create_app(Settings(database_path=str(tmp_path / "h.db")), workers=False))
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_access_log_hides_owner_key() -> None:
    import logging

    from bron.main import _RedactKeys

    rec = logging.LogRecord(
        "uvicorn.access", 20, "", 0, '%s - "%s %s"', ("1.2.3.4", "GET", "/owner/yulia?key=SECRET&x=1"), None
    )
    _RedactKeys().filter(rec)
    assert "SECRET" not in rec.getMessage() and "key=***" in rec.getMessage()

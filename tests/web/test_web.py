import pytest
from fastapi.testclient import TestClient

from bron.agents.client import ClientAgent
from bron.config import Settings
from bron.main import create_app
from bron.seed import seed_yulia
from bron.web import routes
from tests.agents.test_client_agent import ScriptedLLM


@pytest.fixture
def client(tmp_path, monkeypatch):
    settings = Settings(database_path=str(tmp_path / "web.db"), yookassa_mcp_token="test-token")
    app = create_app(settings, workers=False)
    with app.state.services.factory() as s:
        seed_yulia(s)
        s.commit()
    return TestClient(app), app


def test_business_page_shows_prices(client) -> None:
    c, _ = client
    r = c.get("/t/yulia")
    assert r.status_code == 200
    assert "Реснички от Юли" in r.text and "3 500 ₽" in r.text and "предоплата 1 050 ₽" in r.text
    assert c.get("/t/nope").status_code == 404
    assert c.get("/", follow_redirects=False).headers["location"] == "/t/yulia"


def test_chat_roundtrip_with_scripted_agent(client, monkeypatch) -> None:
    c, _ = client
    llm = ScriptedLLM([[("find_services", {"query": "2D"})], "2D стоит 3 500 ₽"])
    monkeypatch.setattr(routes, "agent_of", lambda services: ClientAgent(llm, None))
    r = c.post("/api/t/yulia/chat", json={"session": "s" * 16, "text": "сколько стоит 2D?"})
    assert r.status_code == 200
    assert r.json() == {"reply": "2D стоит 3 500 ₽", "booking": None, "history_len": 2}
    state = c.get("/api/t/yulia/booking", params={"session": "s" * 16}).json()
    assert state["booking"] is None
    assert state["history"] == [
        {"role": "user", "text": "сколько стоит 2D?"},
        {"role": "assistant", "text": "2D стоит 3 500 ₽"},
    ]


def test_chat_validates_input(client) -> None:
    c, _ = client
    assert c.post("/api/t/yulia/chat", json={"session": "short", "text": "x"}).status_code == 422
    assert c.post("/api/t/yulia/chat", json={"session": "s" * 16, "text": ""}).status_code == 422


def test_static_assets(client) -> None:
    c, _ = client
    assert c.get("/static/chat.js").status_code == 200
    assert c.get("/static/style.css").status_code == 200


def test_hidden_attribute_beats_class_display(client) -> None:
    # Кнопка «Оплатить» имеет display: block; после оплаты ее скрывает атрибут hidden.
    c, _ = client
    css = c.get("/static/style.css").text
    assert "[hidden] { display: none !important; }" in css

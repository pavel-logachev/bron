"""Подключение своего магазина ЮKassa в мастере: проверка токена и хранение в зашифрованном виде."""

import pytest
from fastapi.testclient import TestClient

from bron.config import Settings
from bron.core.models import Tenant
from bron.core.vault import VaultError, seal, unseal
from bron.main import create_app
from bron.yookassa.errors import Forbidden
from tests.test_onboarding import RAW, StubLLM

SHOP_TOKEN = "shop-token-abc"


def test_seal_roundtrip_and_wrong_key() -> None:
    sealed = seal("k1", SHOP_TOKEN)
    assert SHOP_TOKEN not in sealed and sealed.startswith("v1:")
    assert unseal("k1", sealed) == SHOP_TOKEN
    with pytest.raises(VaultError):
        unseal("k2", sealed)
    with pytest.raises(VaultError):
        seal("", SHOP_TOKEN)


@pytest.fixture
def app(tmp_path):
    app = create_app(
        Settings(
            database_path=str(tmp_path / "shop.db"),
            onboard_code="demo-code",
            secret_key="test-secret",
            yookassa_mcp_token="demo-shop-token",
        ),
        workers=False,
    )
    services = app.state.services
    services.__dict__["llm"] = StubLLM(RAW)
    checked: list[str] = []

    async def check(token: str) -> None:
        checked.append(token)
        if token != SHOP_TOKEN:
            raise Forbidden("forbidden", "Доступ к MCP отклонен (HTTP 401)")

    services.check_shop_token = check
    app.state.checked = checked
    return app


def _create(c: TestClient, token: str, name: str):
    draft = c.post("/api/onboard/draft", json={"text": "Чистка от пыли 2500 р", "code": "demo-code"}).json()
    return c.post(
        "/api/onboard/create",
        json={"name": name, "draft": draft, "code": "demo-code", "yookassa_token": token},
    )


def test_own_shop_token_is_checked_and_encrypted(app) -> None:
    c = TestClient(app)
    r = _create(c, f"  {SHOP_TOKEN}\n", "Свой магазин")
    assert r.status_code == 200, r.text
    assert r.json()["own_shop"] is True
    assert app.state.checked == [SHOP_TOKEN]
    services = app.state.services
    with services.factory() as s:
        t = s.query(Tenant).one()
        assert t.yookassa_token_enc and SHOP_TOKEN not in t.yookassa_token_enc
        assert services.tenant_token(t) == SHOP_TOKEN


def test_rejected_token_creates_nothing(app) -> None:
    c = TestClient(app)
    r = _create(c, "wrong", "Чужой токен")
    assert r.status_code == 422
    assert "не приняла токен" in r.json()["detail"]
    with app.state.services.factory() as s:
        assert s.query(Tenant).count() == 0


def test_onboard_explains_shop_setup_and_demo_mode(app) -> None:
    page = TestClient(app).get("/onboard").text
    assert "Интеграция → Доступы к магазину" in page
    assert "mcp-server/quick-start" in page
    assert "Тестовый режим: оплаты идут в демо-магазин, в ваш магазин деньги не поступят" in page
    assert '<a class="btn" id="open-owner"' in page


def test_without_token_uses_demo_shop(app) -> None:
    c = TestClient(app)
    r = _create(c, "", "Демо")
    assert r.status_code == 200 and r.json()["own_shop"] is False
    assert app.state.checked == []
    services = app.state.services
    with services.factory() as s:
        assert services.tenant_token(s.query(Tenant).one()) == "demo-shop-token"

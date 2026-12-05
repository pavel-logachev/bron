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
    result = r.json()
    assert result["reply"] == "2D стоит 3 500 ₽" and result["history_len"] == 2
    state = c.get("/api/t/yulia/booking", params={"session": "s" * 16}).json()
    assert state["booking"] is None and result["booking"] is None
    assert (
        result["history"]
        == state["history"]
        == [
            {"role": "user", "text": "сколько стоит 2D?"},
            {"role": "assistant", "text": "2D стоит 3 500 ₽"},
        ]
    )


def test_booking_terms_show_the_business_policy_before_payment(client) -> None:
    from sqlalchemy import select

    from bron.core.models import Tenant

    c, app = client
    with app.state.services.factory() as s:
        tenant = s.scalars(select(Tenant).where(Tenant.slug == "yulia")).one()
        tenant.policy = "При отмене за 48 часов предоплату вернем."
        s.commit()
    page = c.get("/t/yulia").text
    assert "Условия записи" in page
    assert "При отмене за 48 часов предоплату вернем." in page


def test_unpaid_booking_has_one_checkout_after_move_and_no_checkout_after_cancel(client, monkeypatch):
    from bron.agents.payment_tools import payment_tools
    from tests.agents.test_client_agent import NOW
    from tests.core.test_payments import FakeGateway

    c, _ = client
    gw = FakeGateway()
    tools, schemas = payment_tools(lambda _tid: gw)
    llm = ScriptedLLM(
        [
            [
                ("set_contact", {"phone": "89100001122"}),
                ("hold_slot", {"service_id": 3, "start": "2026-12-06T14:00"}),
            ],
            [("get_payment_link", {})],
            "Записала вас. https://yoomoney.ru/checkout/1",
        ]
    )
    monkeypatch.setattr(routes, "utcnow", lambda: NOW)
    monkeypatch.setattr(routes, "agent_of", lambda _services: ClientAgent(llm, None, tools, schemas))
    session = "s" * 16

    def ask(text):
        r = c.post("/api/t/yulia/chat", json={"session": session, "text": text})
        assert r.status_code == 200
        return r.json()

    held = ask("Подтверждаю 2D на 14:00, Оля, 89100001122")
    url = held["booking"]["payment_url"]
    assert held["booking"]["hold_message"] == (
        "Держу для вас время до 12:15. Запись подтвердится после предоплаты 1 050 ₽."
    )
    assert "Записала" not in held["reply"] and url not in held["reply"]
    assert "Запись подтвердится после предоплаты" in held["reply"]

    llm.script = [[("reschedule_booking", {"start": "2026-12-06T14:30"})], "Держу новое время."]
    moved = ask("Перенесите на 14:30")
    assert moved["booking"]["start"] == "2026-12-06T14:30"
    assert moved["booking"]["payment_url"] == url and len(gw.created) == 1
    assert "Старая ссылка на оплату отключена" in moved["history"][1]["text"]
    assert url not in moved["history"][1]["text"]

    llm.script = [[("cancel_booking", {})], "Отменила бронь."]
    cancelled = ask("Отмените бронь")
    assert cancelled["booking"]["status"] == "cancelled"
    assert "payment_url" not in cancelled["booking"]
    assert cancelled["booking"]["payment_note"] == "Оплачивать ничего не нужно"
    assert all(url not in m["text"] for m in cancelled["history"])
    state = c.get("/api/t/yulia/booking", params={"session": session}).json()
    assert state["booking"] == cancelled["booking"] and state["history"] == cancelled["history"]


def test_paid_link_is_not_called_stale(client, monkeypatch) -> None:
    from bron.agents.payment_tools import payment_tools
    from tests.agents.test_client_agent import NOW
    from tests.core.test_payments import FakeGateway

    c, _ = client
    gw = FakeGateway()
    tools, schemas = payment_tools(lambda _tid: gw)
    llm = ScriptedLLM(
        [
            [
                ("set_contact", {"phone": "89100001122"}),
                ("hold_slot", {"service_id": 3, "start": "2026-12-06T14:00"}),
            ],
            [("get_payment_link", {})],
            "Ссылка",
        ]
    )
    monkeypatch.setattr(routes, "utcnow", lambda: NOW)
    monkeypatch.setattr(routes, "agent_of", lambda _services: ClientAgent(llm, None, tools, schemas))
    session = "p" * 16
    c.post("/api/t/yulia/chat", json={"session": session, "text": "2D на 14:00, 89100001122"})
    gw.pay("pay-0001")
    llm.script = [[("check_payment", {})], "Оплата получена"]
    paid = c.post("/api/t/yulia/chat", json={"session": session, "text": "я оплатила"}).json()
    assert paid["booking"]["status"] == "paid"
    assert all("Старая ссылка" not in m["text"] and "checkout" not in m["text"] for m in paid["history"])


def test_save_card_checkbox_reissues_link_with_card_saving(client, monkeypatch) -> None:
    from bron.agents.payment_tools import payment_tools
    from tests.agents.test_client_agent import NOW
    from tests.core.test_payments import FakeGateway

    c, app = client
    gw = FakeGateway()
    tools, schemas = payment_tools(lambda _tid: gw)
    llm = ScriptedLLM(
        [
            [
                ("set_contact", {"phone": "89100001122"}),
                ("hold_slot", {"service_id": 3, "start": "2026-12-06T14:00"}),
            ],
            [("get_payment_link", {})],
            "Ссылка",
        ]
    )
    monkeypatch.setattr(routes, "utcnow", lambda: NOW)
    monkeypatch.setattr(routes, "agent_of", lambda _services: ClientAgent(llm, None, tools, schemas))
    monkeypatch.setattr(app.state.services, "gateway", lambda _tid: gw)
    session = "s" * 16
    assert c.post("/api/t/yulia/save-card", json={"session": session}).status_code == 409

    held = c.post("/api/t/yulia/chat", json={"session": session, "text": "2D на 14:00, 89100001122"}).json()
    assert held["booking"]["save_card"] == "available"
    assert gw.created[0]["save_payment_method"] is None

    r = c.post("/api/t/yulia/save-card", json={"session": session})
    assert r.status_code == 200
    booking = r.json()["booking"]
    assert booking["save_card"] == "on" and booking["payment_url"] != held["booking"]["payment_url"]
    assert len(gw.created) == 2 and gw.created[1]["save_payment_method"] == "optional"
    assert gw.created[1]["amount_kop"] == gw.created[0]["amount_kop"]
    # Повторная отметка не создает третий платеж.
    assert c.post("/api/t/yulia/save-card", json={"session": session}).status_code == 200
    assert len(gw.created) == 2
    # Клиентка передумала: галочка снимается, ссылка снова без сохранения карты.
    r = c.post("/api/t/yulia/save-card", json={"session": session, "on": False})
    assert r.status_code == 200 and r.json()["booking"]["save_card"] == "available"
    assert len(gw.created) == 3 and gw.created[2]["save_payment_method"] is None
    assert c.post("/api/t/yulia/save-card", json={"session": "x" * 16}).status_code == 409


def test_booking_page_has_controls_for_the_pending_hold_and_prices(client) -> None:
    c, _ = client
    page = c.get("/t/yulia").text
    assert "Свернуть цены" in page
    assert ">Перенести</button>" in page and ">Отменить</button>" in page
    assert ">Условия отмены</button>" in page
    assert page.count('id="b-pay"') == 1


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


def test_only_last_reply_keeps_slot_buttons(client) -> None:
    from bron.core.journal import Conversation
    from bron.core.models import Tenant
    from bron.core.timeutil import utcnow

    c, app = client
    offer = {"start": "2026-12-10T15:00", "label": "четверг, 10 декабря, 15:00", "service": "Классика"}
    with app.state.services.factory() as s:
        t = s.query(Tenant).one()
        s.add(
            Conversation(
                tenant_id=t.id,
                channel="chat",
                external_id="o" * 16,
                messages=[
                    {"role": "user", "content": "классика в четверг"},
                    {"role": "assistant", "content": "Есть 15:00", "offers": [offer]},
                    {"role": "user", "content": "а в пятницу?"},
                    {
                        "role": "assistant",
                        "content": "Есть 12:00",
                        "offers": [{**offer, "start": "2026-12-11T12:00"}],
                    },
                ],
                created_at=utcnow(),
                updated_at=utcnow(),
            )
        )
        s.commit()
    history = c.get("/api/t/yulia/booking", params={"session": "o" * 16}).json()["history"]
    assert "offers" not in history[1]
    assert history[-1]["offers"][0]["start"] == "2026-12-11T12:00"
    assert 'id="offer-chips"' in c.get("/t/yulia").text

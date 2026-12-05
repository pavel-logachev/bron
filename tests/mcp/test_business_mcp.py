from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from bron.config import Settings
from bron.core.booking import Booking, BookingStatus
from bron.core.journal import AgentStep
from bron.main import create_app
from bron.seed import seed_yulia
from tests.core.test_payments import FakeGateway

URL = "/t/yulia/mcp"


@dataclass
class Mcp:
    c: TestClient
    gw: FakeGateway
    app: FastAPI
    n: int = 0

    def rpc(self, method: str, params: dict | None = None, session: str | None = "s1") -> dict:
        self.n += 1
        headers = {"Mcp-Session-Id": session} if session else {}
        r = self.c.post(
            URL,
            json={"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}},
            headers=headers,
        )
        assert r.status_code == 200, r.text
        return r.json()

    def tool(self, tool_name: str, /, **args) -> dict:
        return self.rpc("tools/call", {"name": tool_name, "arguments": args})["result"]


@pytest.fixture
def mcp(tmp_path) -> Mcp:
    app = create_app(
        Settings(
            _env_file=None,
            database_path=str(tmp_path / "mcp.db"),
            secret_key="",
            yookassa_mcp_token="test-token",
        ),
        workers=False,
    )
    services = app.state.services
    with services.factory() as s:
        seed_yulia(s)
        s.commit()
    gw = FakeGateway()
    services.mcp.now = lambda: datetime(2026, 12, 5, 12, tzinfo=UTC)
    services.mcp.gw_for = lambda _tid: gw
    return Mcp(TestClient(app), gw, app)


def test_initialize_and_tools_list(mcp: Mcp) -> None:
    r = mcp.c.post(
        URL,
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
    )
    assert r.status_code == 200
    body = r.json()["result"]
    assert body["protocolVersion"] == "2025-06-18"
    assert body["serverInfo"]["title"] == "Бронь: Реснички от Юли"
    assert r.headers["Mcp-Session-Id"]
    for marker in (
        "Europe/Moscow",
        "get_waitlist_status",
        "cancel_waitlist",
        "access_key",
        "waitlist_key",
        "не логируйте",
        "payment_status",
    ):
        assert marker in body["instructions"]
    assert mcp.c.post(URL, json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
    names = [t["name"] for t in mcp.rpc("tools/list")["result"]["tools"]]
    assert names == [
        "find_services",
        "get_slots",
        "hold_slot",
        "get_payment_link",
        "get_booking_status",
        "reschedule_booking",
        "join_waitlist",
        "get_waitlist_status",
        "cancel_waitlist",
        "cancel_booking",
    ]


def test_no_amount_anywhere_in_schemas(mcp: Mcp) -> None:
    for t in mcp.rpc("tools/list")["result"]["tools"]:
        props = t["inputSchema"]["properties"]
        assert not {"amount", "price", "sum", "prepay"} & set(props), t["name"]
        assert t["inputSchema"]["additionalProperties"] is False


def test_external_assistant_books_and_gets_link(mcp: Mcp) -> None:
    services = mcp.tool("find_services", query="2D")["structuredContent"]["services"]
    two_d = next(x for x in services if x["name"] == "2D")
    slots = mcp.tool("get_slots", service_id=two_d["service_id"], date_from="2026-12-20")[
        "structuredContent"
    ]["slots"]
    assert slots, "окна на 20.12 должны быть"
    held = mcp.tool(
        "hold_slot",
        service_id=two_d["service_id"],
        start=slots[0]["start"],
        name="Ассистент Анны",
        phone="+7 916 000-11-22",
    )
    assert held["isError"] is False
    data = held["structuredContent"]
    assert data["status"] == "hold" and data["prepay"] == "1 050 ₽" and data["access_key"]
    ref = {"booking_id": data["booking_id"], "access_key": data["access_key"]}
    before = mcp.tool("get_booking_status", **ref)["structuredContent"]
    assert (before["booking_status"], before["payment_status"]) == ("hold", "no_payment")
    link = mcp.tool("get_payment_link", **ref)["structuredContent"]
    assert (link["status"], link["booking_status"], link["payment_status"]) == ("link", "hold", "pending")
    assert link["payment_url"].startswith("https://yoomoney.ru/") and link["amount"] == "1 050 ₽"
    assert mcp.gw.created[0]["amount_kop"] == 105_000
    again = mcp.tool("get_payment_link", **ref)["structuredContent"]
    assert again["payment_url"] == link["payment_url"] and len(mcp.gw.created) == 1
    status = mcp.tool("get_booking_status", **ref)["structuredContent"]
    assert status["booking"]["status"] == "hold"
    assert (status["booking_status"], status["payment_status"]) == ("hold", "pending")
    mcp.gw.pay(next(iter(mcp.gw.payments)))
    paid = mcp.tool("get_payment_link", **ref)["structuredContent"]
    assert (paid["booking_status"], paid["payment_status"]) == ("paid", "paid")
    status = mcp.tool("get_booking_status", **ref)["structuredContent"]
    assert (status["booking_status"], status["payment_status"]) == ("paid", "paid")


def test_access_key_required(mcp: Mcp) -> None:
    held = mcp.tool("hold_slot", service_id=1, start="2026-12-20T12:00", name="Б", phone="89160001234")[
        "structuredContent"
    ]
    wrong = mcp.tool("get_booking_status", booking_id=held["booking_id"], access_key="guess")
    assert wrong["isError"] and wrong["structuredContent"]["code"] == "booking_access_denied"
    assert (
        "access_key" in wrong["structuredContent"]["error"]
        and "hold_slot" in wrong["structuredContent"]["error"]
    )
    stolen = mcp.tool("cancel_booking", booking_id=held["booking_id"], access_key="")
    assert stolen["isError"]
    cyrillic = mcp.tool("get_booking_status", booking_id=held["booking_id"], access_key="ключ")
    assert cyrillic["isError"] and "access_key" in cyrillic["structuredContent"]["error"]
    with mcp.app.state.services.factory() as s:
        assert s.get(Booking, held["booking_id"]).status is BookingStatus.HOLD


def test_extra_arguments_cannot_create_booking(mcp: Mcp) -> None:
    held = mcp.tool(
        "hold_slot",
        service_id=1,
        start="2026-12-20T12:00",
        name="Хитрый",
        phone="89160009999",
        amount=1,
        price_kop=100,
    )
    assert held["isError"] and held["structuredContent"]["code"] == "unexpected_argument"
    with mcp.app.state.services.factory() as s:
        assert s.query(Booking).count() == 0


def test_one_unpaid_hold_per_contact(mcp: Mcp) -> None:
    first = mcp.tool("hold_slot", service_id=1, start="2026-12-20T12:00", name="Бот", phone="89160007777")
    assert not first["isError"]
    second = mcp.tool("hold_slot", service_id=1, start="2026-12-20T15:00", name="Бот", phone="89160007777")
    assert second["isError"] and second["structuredContent"]["code"] == "hold_limit"


def test_cancel_unpaid_frees_slot(mcp: Mcp) -> None:
    held = mcp.tool("hold_slot", service_id=1, start="2026-12-20T12:00", name="В", phone="89160005555")[
        "structuredContent"
    ]
    ref = {"booking_id": held["booking_id"], "access_key": held["access_key"]}
    assert mcp.tool("get_payment_link", **ref)["structuredContent"]["payment_status"] == "pending"
    assert mcp.tool("cancel_booking", **ref)["structuredContent"]["status"] == "cancelled"
    # Ссылка снятой брони больше не ждет оплаты: помощнику не нужно опрашивать платеж.
    after = mcp.tool("get_booking_status", **ref)
    assert (after["structuredContent"]["booking_status"], after["structuredContent"]["payment_status"]) == (
        "cancelled",
        "not_required",
    )
    assert "платить не нужно" in after["content"][0]["text"]
    other = mcp.tool("hold_slot", service_id=1, start="2026-12-20T12:00", name="Г", phone="89160006666")
    assert not other["isError"]


def test_taken_slot_returns_alternatives(mcp: Mcp) -> None:
    mcp.tool("hold_slot", service_id=1, start="2026-12-20T12:00", name="А", phone="89160001111")
    taken = mcp.tool("hold_slot", service_id=1, start="2026-12-20T12:00", name="Б", phone="89160002222")
    assert taken["isError"] and taken["structuredContent"]["code"] == "slot_taken"
    assert taken["structuredContent"]["alternatives"]


def test_protocol_errors(mcp: Mcp) -> None:
    assert mcp.rpc("tools/call", {"name": "drop_tables", "arguments": {}})["error"]["code"] == -32602
    assert mcp.rpc("resources/list")["error"]["code"] == -32601
    assert (
        mcp.c.post("/t/nope/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()["error"][
            "code"
        ]
        == -32001
    )
    assert mcp.c.get(URL).status_code == 405
    assert mcp.c.post(URL, content=b"{oops", headers={"content-type": "application/json"}).status_code == 400


def test_calls_are_journaled_without_secrets(mcp: Mcp) -> None:
    held = mcp.tool("hold_slot", service_id=1, start="2026-12-20T12:00", name="Д", phone="89160003333")[
        "structuredContent"
    ]
    mcp.tool("get_booking_status", booking_id=held["booking_id"], access_key=held["access_key"])
    with mcp.app.state.services.factory() as s:
        steps = s.scalars(select(AgentStep).where(AgentStep.kind == "mcp")).all()
        assert [x.name for x in steps] == ["hold_slot", "get_booking_status"]
        dump = str([x.detail for x in steps])
        assert held["access_key"] not in dump and "89160003333" not in dump


def test_reschedule_keeps_booking_and_frees_old_slot(mcp: Mcp) -> None:
    held = mcp.tool("hold_slot", service_id=1, start="2026-12-20T12:00", name="Е", phone="89160008800")[
        "structuredContent"
    ]
    ref = {"booking_id": held["booking_id"], "access_key": held["access_key"]}
    moved = mcp.tool("reschedule_booking", **ref, start="2026-12-20T16:00")
    assert not moved["isError"], moved
    data = moved["structuredContent"]
    assert data["booking_id"] == held["booking_id"] and data["start"] == "2026-12-20T16:00"
    assert data["prepay"] == held["prepay"]
    other = mcp.tool("hold_slot", service_id=1, start="2026-12-20T12:00", name="Ж", phone="89160008801")
    assert not other["isError"]
    wrong = mcp.tool(
        "reschedule_booking", booking_id=held["booking_id"], access_key="x", start="2026-12-20T18:00"
    )
    assert wrong["isError"]


def test_waitlist_gets_freed_slot(mcp: Mcp) -> None:
    first = mcp.tool("hold_slot", service_id=1, start="2026-12-20T12:00", name="А", phone="89160007700")[
        "structuredContent"
    ]
    queued = mcp.tool(
        "join_waitlist",
        service_id=1,
        date="2026-12-20",
        time_from="11:00",
        time_to="14:00",
        name="Б",
        phone="89160007701",
    )
    assert not queued["isError"] and queued["structuredContent"]["status"] == "waiting", queued
    again = mcp.tool("join_waitlist", service_id=1, date="2026-12-20", name="Б", phone="89160007701")
    assert again["isError"] and again["structuredContent"]["code"] == "waitlist_exists"
    assert "waitlist_key" not in again["structuredContent"]  # знание телефона не дает ключ
    with mcp.app.state.services.factory() as s:
        from bron.core.waitlist import WaitlistEntry

        assert s.query(WaitlistEntry).count() == 1
    mcp.tool("cancel_booking", booking_id=first["booking_id"], access_key=first["access_key"])
    with mcp.app.state.services.factory() as s:
        holds = s.scalars(select(Booking).where(Booking.status == BookingStatus.HOLD)).all()
        assert len(holds) == 1 and holds[0].client.phone == "79160007701"

import asyncio
from datetime import datetime

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from bron.config import Settings
from bron.core.booking import Booking, BookingStatus, Channel, hold_slot
from bron.core.journal import OwnerTask, OwnerTaskKind
from bron.core.models import Tenant
from bron.core.payments import PaymentRecord, get_or_create_link, poll_payments
from bron.core.refunds import request_cancel
from bron.core.slots import to_utc
from bron.core.timeutil import utcnow
from bron.main import create_app
from bron.seed import seed_yulia
from bron.yookassa.models import Payment
from tests.conftest import add_client
from tests.core.test_refunds import RefundGateway


@pytest.fixture
def owner(tmp_path):
    app = create_app(Settings(database_path=str(tmp_path / "own.db"), yookassa_mcp_token="t"), workers=False)
    services = app.state.services
    with services.factory() as s:
        t = seed_yulia(s)
        s.commit()
        key, tid = t.owner_secret, t.id
    gw = RefundGateway()
    services._gateways[tid] = gw
    return TestClient(app), services, gw, key


async def _paid_and_cancelled(services, gw) -> int:
    now = utcnow()
    with services.factory() as s:
        t = s.scalars(select(Tenant)).one()
        svc = next(x for x in t.services if x.name == "2D")
        b = None
        for d in range(2, 9):  # ближайший рабочий день мастера
            try:
                b = hold_slot(
                    s,
                    tenant=t,
                    service=svc,
                    client=add_client(s, t),
                    start=to_utc(
                        datetime.fromordinal(now.date().toordinal() + d).replace(hour=14), "Europe/Moscow"
                    ),
                    channel=Channel.CHAT,
                    now=now,
                )
                break
            except Exception:  # noqa: S112 – подбираем рабочий день
                continue
        assert b is not None
        await get_or_create_link(s, gw, b, now)
        gw.pay("pay-0001")
        await poll_payments(s, lambda _t: gw, now)
        s.refresh(b)
        assert b.status is BookingStatus.PAID
        request_cancel(s, b, now)
        s.commit()
        return b.id


def test_owner_page_requires_key(owner) -> None:
    c, _, _, key = owner
    assert c.get("/owner/yulia").status_code == 200  # оболочка без данных
    assert c.get("/api/owner/yulia/state", headers={"X-Owner-Key": key}).status_code == 200
    assert c.get("/owner/nope").status_code == 404
    assert c.get("/api/owner/yulia/state", headers={"X-Owner-Key": "nope"}).status_code == 403


async def test_owner_refund_only_by_button(owner) -> None:
    c, services, gw, key = owner
    booking_id = await _paid_and_cancelled(services, gw)
    h = {"X-Owner-Key": key}
    state = c.get("/api/owner/yulia/state", headers=h).json()
    task = state["tasks"][0]
    assert task["kind"] == "refund_request" and task["refund"]["amount_kop"] == 105_000
    assert state["bookings"][0]["status"] == "cancel_requested"
    r = c.post(f"/api/owner/yulia/tasks/{task['id']}/refund", json={"amount_rub": 2000}, headers=h)
    assert r.status_code == 409  # больше оплаченного нельзя
    r = c.post(f"/api/owner/yulia/tasks/{task['id']}/refund", json={}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["amount"] == "1 050 ₽"
    with services.factory() as s:
        assert s.get(Booking, booking_id) is not None
    assert r.json()["status"] == "succeeded"
    steps = c.get("/api/owner/yulia/state", headers=h).json()["steps"]
    assert any(x["tool"] == "refund → succeeded" and "1 050 ₽" in x["what"] for x in steps)


@pytest.mark.parametrize(
    "kind", [OwnerTaskKind.REFUND_REQUEST, OwnerTaskKind.LATE_PAYMENT, OwnerTaskKind.SUPERSEDED_PAYMENT]
)
async def test_money_task_can_refund_exact_kopecks_only_on_owner_request(owner, kind) -> None:
    c, services, gw, key = owner
    booking_id = await _paid_and_cancelled(services, gw)
    with services.factory() as s:
        task = s.scalars(select(OwnerTask)).one()
        task.kind = kind
        rec = s.get(PaymentRecord, task.payment_id)
        rec.amount_kop = 75
        if kind is OwnerTaskKind.SUPERSEDED_PAYMENT:
            rec.superseded = True
        s.commit()
        task_id, payment_id = task.id, rec.id
    h = {"X-Owner-Key": key}
    [task] = c.get("/api/owner/yulia/state", headers=h).json()["tasks"]
    assert task["refund"] == {"payment_id": payment_id, "amount_kop": 75, "amount": "0,75 ₽"}
    assert not gw.refund_calls
    path = f"/api/owner/yulia/tasks/{task_id}/refund"
    body = {"payment_id": payment_id, "amount_kop": 75, "expected_remaining_kop": 75}
    assert c.post(path, json=body).status_code == 403
    assert c.post(path, json={**body, "payment_id": payment_id + 1}, headers=h).status_code == 409
    assert c.post(path, json={**body, "expected_remaining_kop": 100}, headers=h).status_code == 409
    assert not gw.refund_calls
    assert c.post(path, json=body, headers=h).json()["status"] == "succeeded"
    assert c.post(path, json=body, headers=h).status_code == 404
    assert [r["amount_kop"] for r in gw.refund_calls] == [75]
    if kind is not OwnerTaskKind.REFUND_REQUEST:
        with services.factory() as s:
            assert s.get(Booking, booking_id).status is BookingStatus.CANCEL_REQUESTED


async def test_task_refund_does_not_repeat_while_yookassa_waits(owner) -> None:
    c, services, gw, key = owner
    await _paid_and_cancelled(services, gw)
    gw.resume_create = asyncio.Event()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=c.app), base_url="http://test", headers={"X-Owner-Key": key}
    ) as api:
        [task] = (await api.get("/api/owner/yulia/state")).json()["tasks"]
        refund = task["refund"]
        path = f"/api/owner/yulia/tasks/{task['id']}/refund"
        payload = {
            "payment_id": refund["payment_id"],
            "amount_kop": 55,
            "expected_remaining_kop": refund["amount_kop"],
        }
        first = asyncio.create_task(api.post(path, json=payload))
        try:
            await asyncio.wait_for(gw.create_started.wait(), timeout=3)
            assert (await api.post(path, json=payload)).status_code == 409
        finally:
            gw.resume_create.set()
            outcome = await first
        assert outcome.json()["status"] == "succeeded"
        assert [r["amount_kop"] for r in gw.refund_calls] == [55]


async def test_reconcile_prioritizes_money_issues_and_excludes_unpaid(owner) -> None:
    c, services, gw, key = owner
    await _paid_and_cancelled(services, gw)
    now = utcnow()
    gw.payments["pay-0001"] = Payment("pay-0001", "succeeded", 104_999, created_at=now)
    gw.payments["unlinked"] = Payment("unlinked", "succeeded", 7800, created_at=now)
    for status in ("pending", "canceled", "waiting_for_capture"):
        gw.payments[status] = Payment(status, status, 5600, created_at=now)
    response = c.get("/api/owner/yulia/reconcile", headers={"X-Owner-Key": key})
    assert response.status_code == 200
    data = response.json()
    assert data["issues"] == 2
    assert all(row["flags"] for row in data["rows"][:2])
    assert {row["status"] for row in data["rows"][2:]} == {"pending", "canceled", "waiting_for_capture"}
    assert not any(row["flags"] for row in data["rows"][2:])
    assert data["received"] == "1 127,99 ₽"


def test_dismiss_and_foreign_task(owner) -> None:
    c, services, _, key = owner
    with services.factory() as s:
        t = s.scalars(select(Tenant)).one()
        s.add(
            OwnerTask(
                tenant_id=t.id,
                kind="handoff",
                text="позовите человека",
                created_at=utcnow().replace(tzinfo=None),
            )
        )
        s.commit()
        task_id = s.scalars(select(OwnerTask.id)).one()
    h = {"X-Owner-Key": key}
    assert c.get("/api/owner/yulia/state", headers=h).json()["tasks"][0]["title"] == "Клиент просит человека"
    assert c.post(f"/api/owner/yulia/tasks/{task_id}/dismiss", headers=h).json() == {"status": "dismissed"}
    assert c.get("/api/owner/yulia/state", headers=h).json()["tasks"] == []
    assert c.post("/api/owner/yulia/tasks/999/refund", json={}, headers=h).status_code == 404


def test_every_agent_and_mcp_tool_has_journal_label() -> None:
    # Журнал владельца не должен показывать технические имена инструментов.
    from bron.agents.payment_tools import payment_tools
    from bron.agents.tools import BASE_SCHEMAS
    from bron.mcp.server import TOOLS
    from bron.web.owner import STEP_RU

    _, payment_schemas = payment_tools(lambda _: None)
    names = {s["function"]["name"] for s in [*BASE_SCHEMAS, *payment_schemas]} | {t["name"] for t in TOOLS}
    assert names - STEP_RU.keys() == set()


def test_every_owner_tool_has_journal_label() -> None:
    from bron.agents.owner_actions import PROPOSAL_SCHEMAS
    from bron.agents.owner_tools import SCHEMAS
    from bron.web.owner import OWNER_STEP_RU

    names = {s["function"]["name"] for s in [*SCHEMAS, *PROPOSAL_SCHEMAS]}
    assert names == OWNER_STEP_RU.keys()


def test_yookassa_calls_shown_in_owner_journal(owner) -> None:
    # Вызовы MCP ЮKassa видны владельцу без аргументов, повторы фоновой проверки свернуты.
    c, services, _gw, key = owner
    with services.factory() as s:
        tid = s.scalars(select(Tenant.id)).one()
    for name, detail in [
        ("create_payment", {}),  # Старая строка без связи с платежом.
        ("create_payment", {"payment_id": "32a65d4d", "booking_id": 9}),
        ("get_payment", {"payment_id": "890abcde", "booking_id": 10}),
        ("get_payment", {"payment_id": "32a65d4d", "booking_id": 9}),
        ("get_payment", {"payment_id": "32a65d4d", "booking_id": 9}),
    ]:
        services.write_journal_step(
            {
                "tenant_id": tid,
                "kind": "yookassa",
                "name": name,
                "ok": True,
                "detail": detail,
                "created_at": utcnow(),
            }
        )
    steps = c.get("/api/owner/yulia/state", headers={"X-Owner-Key": key}).json()["steps"]
    assert [(x["who"], x["tool"], x.get("payment_id"), x.get("booking_id"), x["count"]) for x in steps] == [
        ("MCP\u00a0ЮKassa", "get_payment", "32a65d4d", 9, 2),
        ("MCP\u00a0ЮKassa", "get_payment", "890abcde", 10, 1),
        ("MCP\u00a0ЮKassa", "create_payment", "32a65d4d", 9, 1),
        ("MCP\u00a0ЮKassa", "create_payment", None, None, 1),
    ]
    assert steps[2]["what"] == "создал платеж с чеком"


async def test_gateway_journal_records_call_without_arguments(owner) -> None:
    import json

    from bron.core.journal import AgentStep
    from tests.yookassa.test_client import PAYMENT, TOKEN, handshake, receipt, rpc

    _, services, fake, _ = owner
    services.settings.yookassa_mcp_token = SecretStr(TOKEN)
    booking_id = await _paid_and_cancelled(services, fake)
    payment_id = "32a65d4d-1111-2222-3333-444444444444"
    refund_id = "56b82e9f-1111-2222-3333-444444444444"
    with services.factory() as s:
        payment = s.scalars(select(PaymentRecord)).one()
        tid = payment.tenant_id
        payment.yk_payment_id = payment_id
        s.commit()

    def handle(req):
        request = json.loads(req.content)
        if request["method"] != "tools/call":
            return handshake(request)
        name, args = request["params"]["name"], request["params"]["arguments"]
        if name.startswith("create_"):
            assert args["receipt"]["customer"] == {"email": "smoke@example.com"}
        result = {**PAYMENT, "id": payment_id, "description": "smoke@example.com"}
        if name.endswith("refund"):
            result.update(id=refund_id, payment_id=payment_id)
        return rpc(request, {"structuredContent": result})

    services._gateways.pop(tid)
    gw = services.gateway(tid)
    await gw.aclose()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        gw._http = http
        await gw.create_payment(1000, "smoke@example.com", receipt())
        await gw.get_payment(payment_id)
        await gw.create_refund(payment_id, 1000, "smoke@example.com", receipt())
        await gw.get_refund(refund_id)
    names = {"create_payment", "get_payment", "create_refund", "get_refund"}
    steps = []
    for _ in range(50):
        with services.factory() as s:
            steps = list(s.scalars(select(AgentStep).where(AgentStep.name.in_(names))))
        if len(steps) == len(names):
            break
        await asyncio.sleep(0.05)
    assert {step.name for step in steps} == names
    assert all(step.detail == {"payment_id": "32a65d4d", "booking_id": booking_id} for step in steps)


def test_test_mode_marked_for_client_and_owner(owner) -> None:
    # Бизнес на тестовом магазине стенда: и клиент, и владелец видят, что оплата понарошку.
    c, services, _gw, _key = owner
    assert "Тестовая оплата" in c.get("/t/yulia").text
    assert "Тестовый режим" in c.get("/owner/yulia").text
    services.settings.yookassa_test_shop = False
    assert "Тестовая оплата" not in c.get("/t/yulia").text
    assert "Тестовый режим" not in c.get("/owner/yulia").text


def test_owner_replies_to_client_from_handoff_task(owner) -> None:
    from bron.core.journal import Conversation

    c, services, _gw, key = owner
    h = {"X-Owner-Key": key}
    with services.factory() as s:
        t = s.scalars(select(Tenant)).one()
        conv = Conversation(
            tenant_id=t.id,
            channel="chat",
            external_id="s" * 16,
            messages=[],
            created_at=utcnow(),
            updated_at=utcnow(),
        )
        s.add(conv)
        s.flush()
        s.add(
            OwnerTask(
                tenant_id=t.id,
                kind=OwnerTaskKind.HANDOFF,
                conversation_id=conv.id,
                text="Можно опоздать на 15 минут?",
                created_at=utcnow(),
            )
        )
        s.add(OwnerTask(tenant_id=t.id, kind=OwnerTaskKind.HANDOFF, text="Без диалога", created_at=utcnow()))
        s.commit()
        conv_id = conv.id
    tasks = {x["text"]: x for x in c.get("/api/owner/yulia/state", headers=h).json()["tasks"]}
    assert tasks["Можно опоздать на 15 минут?"]["can_reply"] and not tasks["Без диалога"]["can_reply"]
    task_id = tasks["Можно опоздать на 15 минут?"]["id"]
    assert c.post(f"/api/owner/yulia/tasks/{task_id}/reply", json={"text": "Да"}).status_code == 403
    r = c.post(
        f"/api/owner/yulia/tasks/{task_id}/reply", json={"text": "  Да, подождем 15 минут "}, headers=h
    )
    assert r.json() == {"status": "sent"}
    with services.factory() as s:
        assert s.get(Conversation, conv_id).messages[-1] == {
            "role": "assistant",
            "content": "Реснички от Юли: Да, подождем 15 минут",
        }
    assert [x["text"] for x in c.get("/api/owner/yulia/state", headers=h).json()["tasks"]] == ["Без диалога"]
    other = tasks["Без диалога"]["id"]
    assert c.post(f"/api/owner/yulia/tasks/{other}/reply", json={"text": "Да"}, headers=h).status_code == 409


def test_init_db_adds_new_columns_to_old_database(tmp_path) -> None:
    import sqlite3

    from bron.db import init_db, make_engine

    path = tmp_path / "old.db"
    engine = make_engine(str(path))
    init_db(engine)
    engine.dispose()
    con = sqlite3.connect(path)
    con.execute("ALTER TABLE owner_tasks DROP COLUMN conversation_id")
    con.commit()
    con.close()
    engine = make_engine(str(path))
    init_db(engine)
    with engine.connect() as conn:
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(owner_tasks)")}
    assert "conversation_id" in cols


def test_background_status_reads_are_journaled_once_a_minute(tmp_path, monkeypatch) -> None:
    import bron.services as services_mod

    services = create_app(
        Settings(database_path=str(tmp_path / "r.db"), yookassa_mcp_token="t"), workers=False
    ).state.services
    written = []
    monkeypatch.setattr(services, "write_journal_step", written.append)
    monkeypatch.setattr(
        services_mod.threading,
        "Thread",
        lambda target, args, daemon: type("T", (), {"start": lambda self: target(*args)})(),
    )
    clock = iter([100.0, 110.0, 120.0, 130.0, 159.0, 160.0])
    monkeypatch.setattr(services_mod, "monotonic", lambda: next(clock))
    first, second = "32a65d4d-1111", "890abcde-2222"
    for name, payment_id in [
        ("get_payment", first),
        ("get_payment", first),  # Тот же вызов не логируется повторно.
        ("get_payment", second),  # Другой платеж виден в ту же минуту.
        ("get_refund", first),  # Другое имя, тот же платеж.
        ("get_payment", first),
        ("get_payment", first),  # Ровно через минуту вызов снова виден.
    ]:
        services._yookassa_journal(1, name, payment_id, None, 9, 5, True, None)
    services._yookassa_journal(1, "create_payment", first, None, 9, 5, True, None)
    services._yookassa_journal(1, "get_payment", first, None, 9, 5, False, "timeout")
    assert [(x["name"], x["detail"]["payment_id"], x["ok"]) for x in written] == [
        ("get_payment", "32a65d4d", True),
        ("get_payment", "890abcde", True),
        ("get_refund", "32a65d4d", True),
        ("get_payment", "32a65d4d", True),
        ("create_payment", "32a65d4d", True),
        ("get_payment", "32a65d4d", False),
    ]


async def test_succeeded_payment_and_refund_show_in_journal(owner) -> None:
    from bron.core.journal import AgentStep

    c, services, gw, key = owner
    booking_id = await _paid_and_cancelled(services, gw)
    h = {"X-Owner-Key": key}
    state = c.get("/api/owner/yulia/state", headers=h).json()
    task_id = state["tasks"][0]["id"]
    assert c.post(f"/api/owner/yulia/tasks/{task_id}/refund", json={}, headers=h).status_code == 200
    with services.factory() as s:
        events = list(s.scalars(select(AgentStep).where(AgentStep.kind == "yookassa").order_by(AgentStep.id)))
    assert [x.name for x in events] == ["payment_succeeded", "refund_succeeded"]
    assert [x.detail for x in events] == [
        {"booking_id": booking_id, "amount_kop": 105_000, "payment_id": "pay-0001"}
    ] * 2
    refund, paid = c.get("/api/owner/yulia/state", headers=h).json()["steps"]
    assert paid["tool"] == "get_payment → succeeded"
    assert f"запись №{booking_id} подтверждена" in paid["what"]
    assert refund["tool"] == "refund → succeeded"
    assert f"по записи №{booking_id}" in refund["what"]
    for event in (paid, refund):
        assert event["who"] == "MCP\u00a0ЮKassa"
        assert event["payment_id"] == "pay-0001" and event["booking_id"] == booking_id

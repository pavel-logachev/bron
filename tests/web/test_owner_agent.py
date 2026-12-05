import asyncio
import json
from datetime import datetime, time, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from bron.config import Settings
from bron.core.booking import Booking, BookingStatus, Channel, available_slots
from bron.core.journal import AgentStep, Conversation, OwnerProposal, OwnerTask, OwnerTaskKind
from bron.core.models import Client, Staff, Tenant, TimeOff, WorkingHours
from bron.core.payments import PaymentRecord, PaymentStatus, check_payment, get_or_create_link
from bron.core.refunds import RefundRecord, RefundStatus
from bron.core.slots import to_utc
from bron.core.timeutil import to_db
from bron.main import create_app
from bron.seed import seed_yulia
from bron.yookassa.models import Page, Payment, ReceiptInfo, Refund
from tests.agents.test_client_agent import ScriptedLLM
from tests.core.test_payments import at, book
from tests.core.test_refunds import RefundGateway, paid_booking

NOW = to_utc(datetime(2026, 12, 5, 12), "Europe/Moscow")
AGENT = "/api/owner/yulia/agent"


@pytest.fixture
def owner_agent(tmp_path, monkeypatch):
    import bron.web.owner_agent as web

    monkeypatch.setattr(web, "utcnow", lambda: NOW)
    app = create_app(Settings(database_path=str(tmp_path / "owner.db")), workers=False)
    services = app.state.services
    with services.factory() as s:
        t = seed_yulia(s)
        s.commit()
        tid = t.id
        key = t.owner_secret
    gw = RefundGateway()
    services._gateways[tid] = gw
    return TestClient(app, headers={"X-Owner-Key": key}), services, gw, tid


def add_anya(s, tid, phone="79100001122"):
    client = Client(tenant_id=tid, name="Аня", phone=phone)
    s.add(client)
    s.flush()
    return client


def tool_result(llm, turn=-1):
    return json.loads(next(m["content"] for m in reversed(llm.seen[turn]) if m["role"] == "tool"))


def test_tomorrow_reads_bookings_and_saves_visible_history(owner_agent) -> None:
    api, services, gw, tid = owner_agent
    with services.factory() as s:
        b = book(s, s.get(Tenant, tid), client=add_anya(s, tid))
        booking_id = b.id
    llm = ScriptedLLM(
        [
            [("list_bookings", {"date_from": "2026-12-06", "date_to": "2026-12-06"})],
            "Аня на 2D в 14:00, ждет оплаты.",
        ]
    )
    services.llm = llm
    assert api.get(AGENT).json() == {"messages": [], "proposals": []}
    response = api.post(AGENT, json={"text": "что у меня завтра"})
    assert response.json() == {"reply": "Аня на 2D в 14:00, ждет оплаты.", "proposals": []}
    rows = tool_result(llm)["bookings"]
    assert [(r["booking_id"], r["client"], r["status"], r["payments"]) for r in rows] == [
        (booking_id, "Аня", "hold", [])
    ]
    assert "суббота 5 декабря 2026 12:00" in llm.seen[0][0]["content"]
    assert api.get(AGENT).json() == {
        "messages": [
            {"role": "user", "content": "что у меня завтра"},
            {"role": "assistant", "content": "Аня на 2D в 14:00, ждет оплаты."},
        ],
        "proposals": [],
    }
    with services.factory() as s:
        assert s.scalars(select(Conversation)).one().channel == Channel.OWNER.value
        assert s.scalars(select(Booking)).one().status.value == "hold"
        assert [x.name for x in s.scalars(select(AgentStep).order_by(AgentStep.id))] == [
            "fake",
            "list_bookings",
            "fake",
        ]
    assert gw.created == gw.refund_calls == []


def test_foreign_key_cannot_read_or_write_owner_chat(owner_agent) -> None:
    api, _, _, _ = owner_agent
    headers = {"X-Owner-Key": "чужой".encode()}
    assert api.get(AGENT, headers=headers).status_code == 403
    assert api.post(AGENT, headers=headers, json={"text": "записи"}).status_code == 403


async def test_weekly_money_reads_all_mcp_pages_and_separates_unlinked(owner_agent) -> None:
    api, services, gw, tid = owner_agent
    with services.factory() as s:
        t = s.get(Tenant, tid)
        b, p = await paid_booking(s, t, gw, client=add_anya(s, tid))
        owned_id = p.yk_payment_id
        # Еще один платеж по той же записи: считаем запись один раз.
        s.add(
            PaymentRecord(
                tenant_id=tid,
                booking_id=b.id,
                yk_payment_id="second",
                amount_kop=5000,
                payment_mode=p.payment_mode,
                status=PaymentStatus.SUCCEEDED,
                created_at=to_db(NOW),
            )
        )
        s.commit()
    gw.payments["second"] = Payment("second", "succeeded", 5000)
    gw.payments["unknown"] = Payment("unknown", "succeeded", 10000, description="не передавать модели")
    gw.payments["pending"] = Payment("pending", "pending", 9900)
    gw.refunds["r1"] = Refund("r1", "succeeded", 20000, owned_id)
    gw.refunds["r2"] = Refund("r2", "succeeded", 3000, "unknown")
    gw.refunds["r3"] = Refund("r3", "pending", 4000, owned_id)
    llm = ScriptedLLM(
        [
            [("money_summary", {"date_from": "2026-11-29", "date_to": "2026-12-05"})],
            "Получено 1 100 ₽, возвращено 200 ₽, чистыми 900 ₽. Платежи без записи: 100 ₽.",
        ]
    )
    services.llm = llm
    response = api.post(AGENT, json={"text": "сколько пришло за неделю"})
    assert response.status_code == 200
    r = tool_result(llm)
    assert (r["received"], r["refunded"], r["net"], r["paid_bookings"]) == ("1 100 ₽", "200 ₽", "900 ₽", 1)
    assert r["unlinked"] == {
        "label": "Платежи без записи",
        "payments": 1,
        "received": "100 ₽",
        "refunded": "30 ₽",
    }
    assert "не передавать модели" not in str(r)
    for kind, expected in (("payment", [None, "1", "2", "3"]), ("refund", [None, "1", "2"])):
        calls = [params for name, params in gw.day_queries if name == kind]
        assert [p["cursor"] for p in calls] == expected
        assert all(p["created_at_gte"] == "2026-11-28T21:00:00.000Z" for p in calls)
        assert all(p["created_at_lte"] == "2026-12-05T20:59:59.999Z" for p in calls)
    assert not gw.refund_calls


async def test_receipts_reads_payment_and_refund_pages(owner_agent, monkeypatch) -> None:
    api, services, gw, tid = owner_agent
    with services.factory() as s:
        b, p = await paid_booking(s, s.get(Tenant, tid), gw)
        bid, pid = b.id, p.yk_payment_id
    gw.refunds["rf"] = Refund("rf", "succeeded", 10000, pid)
    calls = []

    async def receipts(payment_id=None, *, refund_id=None, cursor=None):
        calls.append((payment_id, refund_id, cursor))
        kind = "payment" if payment_id else "refund"
        rec = ReceiptInfo(f"{kind}-{cursor or 1}", kind, "succeeded", payment_id, refund_id)
        return Page((rec,), "2" if payment_id and not cursor else None)

    monkeypatch.setattr(gw, "get_receipts", receipts, raising=False)
    services.llm = llm = ScriptedLLM([[("receipts_for", {"booking_id": bid})], "Чеки зарегистрированы."])
    assert api.post(AGENT, json={"text": "где чеки"}).status_code == 200
    assert [r["id"] for r in tool_result(llm)["receipts"]] == ["payment-1", "payment-2", "refund-1"]
    assert calls == [(pid, None, None), (pid, None, "2"), (None, "rf", None)]


PROPOSALS = "/api/owner/yulia/proposals"


def propose_saturday(api, services):
    services.llm = ScriptedLLM(
        [
            [
                (
                    "propose_time_off",
                    {"date": "2026-12-12", "time_from": "12:00", "time_to": "15:00", "reason": "Занята"},
                )
            ],
            "Нажмите «Подтвердить».",
        ]
    )
    return api.post(AGENT, json={"text": "в субботу с 12 до 15 занята"}).json()


def test_saturday_time_off_changes_slots_only_after_confirmation(owner_agent) -> None:
    api, services, _, tid = owner_agent
    with services.factory() as s:
        t = s.get(Tenant, tid)
        affected = book(s, t, start=at(13, day=12), client=add_anya(s, tid)).id
        s.add(
            Staff(tenant_id=tid, name="Елена", hours=[WorkingHours(weekday=5, start=time(10), end=time(20))])
        )
        s.commit()

    def free():
        with services.factory() as s:
            t = s.get(Tenant, tid)
            svc = next(x for x in t.services if x.name == "Коррекция")
            day = at(12, day=12).date()
            return [slot.start for slot in available_slots(s, t, svc, day, day, NOW)]

    before = free()
    response = propose_saturday(api, services)
    [proposal] = response["proposals"]
    assert set(proposal) == {"id", "kind", "summary", "status"}
    assert proposal["kind"] == "time_off" and proposal["status"] == "proposed"
    assert "Аня" in proposal["summary"] and "2D" in proposal["summary"] and "13:00" in proposal["summary"]
    assert "Подтвердить" in response["reply"]
    assert api.get(AGENT).json()["proposals"] == [proposal]
    assert at(12, day=12) in before and free() == before
    with services.factory() as s:
        assert list(s.scalars(select(TimeOff))) == []
        assert list(s.scalars(select(OwnerTask))) == []
    url = f"{PROPOSALS}/{proposal['id']}/confirm"
    assert api.post(url, headers={"X-Owner-Key": "not-owner"}).status_code == 403
    response = api.post(url).json()
    assert response["status"] == "confirmed" and response["result"]
    assert api.post(url).json() == response
    assert api.get(AGENT).json()["proposals"] == []
    assert api.get(AGENT).json()["messages"][-1]["content"] == response["result"]
    with services.factory() as s:
        assert len(list(s.scalars(select(TimeOff)))) == 2
        task = s.scalars(select(OwnerTask)).one()
        assert task.kind.value == "handoff" and task.booking_id == affected
    assert not any(at(12, day=12) <= start < at(15, day=12) for start in free())


def test_close_this_saturday_until_last_master_finishes(owner_agent) -> None:
    api, services, _, tid = owner_agent
    services.llm = ScriptedLLM([])  # дата и конец смены не зависят от догадки модели
    with services.factory() as s:
        s.add(
            Staff(
                tenant_id=tid, name="Елена", hours=[WorkingHours(weekday=5, start=time(10), end=time(21, 30))]
            )
        )
        s.commit()
    response = api.post(AGENT, json={"text": "Закрой мне субботу после 15:00"}).json()
    [proposal] = response["proposals"]
    assert "5 декабря 2026 с 15:00 до 21:30" in proposal["summary"]
    with services.factory() as s:
        assert s.scalars(select(TimeOff)).all() == []
    assert api.post(f"{PROPOSALS}/{proposal['id']}/confirm").json()["status"] == "confirmed"
    with services.factory() as s:
        intervals = s.scalars(select(TimeOff)).all()
        assert len(intervals) == 2
        assert all(x.end_at == to_db(at(21, 30, day=5)) for x in intervals)


def test_close_saturday_after_start_asks_for_date(owner_agent, monkeypatch) -> None:
    import bron.web.owner_agent as web

    api, services, _, _ = owner_agent
    monkeypatch.setattr(web, "utcnow", lambda: at(15, day=5))
    services.llm = ScriptedLLM([])
    response = api.post(AGENT, json={"text": "Закрой субботу после 15:00"}).json()
    assert response["proposals"] == []
    assert "сегодня" in response["reply"] and "12 декабря" in response["reply"]


def test_rejected_proposal_cannot_be_confirmed(owner_agent) -> None:
    api, services, _, _ = owner_agent
    [p] = propose_saturday(api, services)["proposals"]
    response = api.post(f"{PROPOSALS}/{p['id']}/reject").json()
    assert response["status"] == "rejected" and response["result"]
    assert api.post(f"{PROPOSALS}/{p['id']}/confirm").json() == response
    with services.factory() as s:
        assert list(s.scalars(select(TimeOff))) == []


async def test_refund_by_name_is_only_sent_once_even_with_two_clicks(owner_agent) -> None:
    api, services, gw, tid = owner_agent
    with services.factory() as s:
        b, payment = await paid_booking(s, s.get(Tenant, tid), gw, client=add_anya(s, tid))
        bid, pid = b.id, payment.id
    services.llm = ScriptedLLM([[("propose_refund", {"query": "Аня"})], "Нажмите «Подтвердить»."])
    response = api.post(AGENT, json={"text": "верни Ане предоплату"}).json()
    [p] = response["proposals"]
    assert p["kind"] == "refund" and "1 050 ₽" in response["reply"]
    assert gw.refund_calls == []
    with services.factory() as s:
        assert s.get(OwnerProposal, p["id"]).payload == {
            "booking_id": bid,
            "payment_id": pid,
            "amount_kop": 105_000,
        }
        assert s.scalars(select(RefundRecord)).first() is None

    gw.resume_create = asyncio.Event()
    url = f"{PROPOSALS}/{p['id']}/confirm"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api.app), base_url="http://test", headers=api.headers
    ) as client:
        first = asyncio.create_task(client.post(url))
        try:
            await asyncio.wait_for(gw.create_started.wait(), timeout=3)
            pending = (await client.post(url)).json()
            assert pending["status"] == "confirmed" and pending["result"] is None
            assert len(gw.refund_calls) == 1
        finally:
            gw.resume_create.set()
            confirmed = (await first).json()
        assert (await client.post(url)).json() == confirmed
    assert confirmed["status"] == "confirmed" and "1 050 ₽" in confirmed["result"]
    assert len(gw.refund_calls) == 1 and gw.refund_calls[0]["amount_kop"] == 105_000
    with services.factory() as s:
        assert s.scalars(select(RefundRecord)).one().status is RefundStatus.SUCCEEDED
        assert s.get(Booking, bid).status is BookingStatus.REFUNDED


async def test_ambiguous_name_needs_clarification_even_if_model_chooses(owner_agent) -> None:
    api, services, gw, tid = owner_agent
    with services.factory() as s:
        b, _ = await paid_booking(s, s.get(Tenant, tid), gw, client=add_anya(s, tid))
        add_anya(s, tid, "79100003344")
        s.commit()
        bid = b.id
    services.llm = llm = ScriptedLLM(
        [
            [("propose_refund", {"query": "Аня"})],
            [("propose_refund", {"booking_id": bid})],
            "Я выбрала первую Аню.",
        ]
    )
    result = api.post(AGENT, json={"text": "верни Ане предоплату"}).json()
    assert result["proposals"] == []
    assert "Уточните" in result["reply"] and "1122" in result["reply"] and "3344" in result["reply"]
    assert len(tool_result(llm, 1)["candidates"]) == 2
    assert not gw.refund_calls


async def test_refund_cannot_exceed_paid_minus_prior_refunds(owner_agent) -> None:
    api, services, gw, tid = owner_agent
    with services.factory() as s:
        b, p = await paid_booking(s, s.get(Tenant, tid), gw, client=add_anya(s, tid))
        bid = b.id
        s.add(
            RefundRecord(
                tenant_id=tid,
                booking_id=bid,
                payment_id=p.id,
                amount_kop=50_000,
                status=RefundStatus.SUCCEEDED,
                created_at=to_db(NOW),
                reason="Возврат части",
            )
        )
        s.commit()
    services.llm = llm = ScriptedLLM(
        [
            [
                ("propose_refund", {"booking_id": bid, "amount_rub": 1100}),
                ("propose_refund", {"booking_id": bid, "amount_rub": 600}),
            ],
            "Максимум 550 ₽.",
        ]
    )
    assert api.post(AGENT, json={"text": "верни 1100 рублей"}).json()["proposals"] == []
    errors = [json.loads(m["content"])["error"] for m in llm.seen[-1] if m["role"] == "tool"]
    assert len(errors) == 2 and all("550 ₽" in e for e in errors)
    assert not gw.refund_calls


async def test_cancel_proposal_rechecks_payment_before_releasing(owner_agent) -> None:
    api, services, gw, tid = owner_agent
    with services.factory() as s:
        b = book(s, s.get(Tenant, tid))
        bid = b.id
    services.llm = ScriptedLLM([[("propose_cancel_booking", {"booking_id": bid})], "Нажмите кнопку."])
    [p] = api.post(AGENT, json={"text": "отмени неоплаченную запись"}).json()["proposals"]
    with services.factory() as s:
        b = s.get(Booking, bid)
        assert b.status is BookingStatus.HOLD
        await get_or_create_link(s, gw, b, NOW)
        payment = s.scalars(select(PaymentRecord)).one()
        gw.pay(payment.yk_payment_id)
        await check_payment(s, gw, payment, NOW)
    r = api.post(f"{PROPOSALS}/{p['id']}/confirm").json()
    assert r["status"] == "failed" and "неоплаченную" in r["result"]
    with services.factory() as s:
        assert s.get(Booking, bid).status is BookingStatus.PAID
    assert not gw.refund_calls


def test_cancel_proposal_releases_unpaid_booking_after_confirmation(owner_agent) -> None:
    api, services, _, tid = owner_agent
    with services.factory() as s:
        bid = book(s, s.get(Tenant, tid)).id
    services.llm = ScriptedLLM([[("propose_cancel_booking", {"booking_id": bid})], "Нажмите кнопку."])
    [p] = api.post(AGENT, json={"text": "отмени неоплаченную запись"}).json()["proposals"]
    assert api.post(f"{PROPOSALS}/{p['id']}/confirm").json()["status"] == "confirmed"
    with services.factory() as s:
        assert s.get(Booking, bid).status is BookingStatus.CANCELLED


def test_expired_proposal_and_foreign_tenant_do_not_execute(owner_agent, monkeypatch) -> None:
    import bron.web.owner_agent as web

    api, services, _, _ = owner_agent
    [p] = propose_saturday(api, services)["proposals"]
    with services.factory() as s:
        s.add(Tenant(slug="foreign", name="Другой бизнес", owner_secret="foreign-key"))
        s.commit()
    other = api.post(
        f"/api/owner/foreign/proposals/{p['id']}/confirm", headers={"X-Owner-Key": "foreign-key"}
    )
    assert other.status_code == 404
    monkeypatch.setattr(web, "utcnow", lambda: NOW + timedelta(minutes=10))
    assert api.get(AGENT).json()["proposals"] == []
    assert api.post(f"{PROPOSALS}/{p['id']}/confirm").json()["status"] == "failed"
    with services.factory() as s:
        assert list(s.scalars(select(TimeOff))) == []


def test_find_client_by_phone_and_list_only_open_tasks(owner_agent) -> None:
    api, services, _, tid = owner_agent
    with services.factory() as s:
        b = book(s, s.get(Tenant, tid), client=add_anya(s, tid))
        s.add_all(
            [
                OwnerTask(
                    tenant_id=tid,
                    kind=OwnerTaskKind.HANDOFF,
                    booking_id=b.id,
                    text="Перенести",
                    created_at=to_db(NOW),
                ),
                OwnerTask(
                    tenant_id=tid,
                    kind=OwnerTaskKind.HANDOFF,
                    status="done",
                    text="Старая",
                    created_at=to_db(NOW),
                ),
            ]
        )
        s.commit()
        bid = b.id
    services.llm = llm = ScriptedLLM(
        [
            [("find_client", {"query": "00-11-22"}), ("list_tasks", {})],
            "У Ани запись и одна открытая задача.",
        ]
    )
    assert api.post(AGENT, json={"text": "проверь клиента 001122 и открытые задачи"}).status_code == 200
    results = [json.loads(m["content"]) for m in llm.seen[-1] if m["role"] == "tool"]
    assert results[0]["clients"][0]["bookings"][0]["booking_id"] == bid
    assert [task["text"] for task in results[1]["tasks"]] == ["Перенести"]


async def test_list_payments_refreshes_status_and_totals(owner_agent) -> None:
    api, services, gw, tid = owner_agent
    with services.factory() as s:
        t = s.get(Tenant, tid)
        anya = book(s, t, client=add_anya(s, tid))
        other = book(s, t, client=add_anya(s, tid, phone="79100003344"), start=at(17))
        await get_or_create_link(s, gw, anya, NOW)
        await get_or_create_link(s, gw, other, NOW)
        paid_id = (
            s.scalars(select(PaymentRecord).where(PaymentRecord.booking_id == anya.id)).one().yk_payment_id
        )
        anya_id = anya.id
    gw.pay(paid_id)  # Оплата прошла в ЮKassa, а у нас статус еще старый.
    llm = ScriptedLLM(
        [[("list_payments", {"date_from": "2026-12-06", "date_to": "2026-12-06"})], "Аня оплатила."]
    )
    services.llm = llm
    api.post(AGENT, json={"text": "кто оплатил на завтра?"})
    result = tool_result(llm)
    assert result["totals"]["paid"] == 1 and result["totals"]["unpaid"] == 1
    paid_row = next(r for r in result["payments"] if r["booking_id"] == anya_id)
    assert paid_row["status_text"] == "оплачен" and paid_row["status_checked_now"]
    assert paid_row["booking_status"] == "оплачена"
    with services.factory() as s:
        assert s.get(Booking, anya_id).status is BookingStatus.PAID


async def test_unpaid_only_counts_current_links_for_live_bookings(owner_agent) -> None:
    api, services, gw, tid = owner_agent
    with services.factory() as s:
        t = s.get(Tenant, tid)
        keep = book(s, t, name="Коррекция", start=at(12))
        canceled = book(s, t, name="Коррекция", start=at(14))
        expired = book(s, t, start=at(17))
        for b in (keep, canceled, expired):
            await get_or_create_link(s, gw, b, NOW)
        old = s.scalars(select(PaymentRecord).where(PaymentRecord.booking_id == keep.id)).one()
        old.superseded = True
        canceled.status = BookingStatus.CANCELLED
        expired.status = BookingStatus.EXPIRED
        s.commit()
        await get_or_create_link(s, gw, keep, NOW)
        keep_id = keep.id
    llm = ScriptedLLM(
        [
            [("list_payments", {"date_from": "2026-12-06", "date_to": "2026-12-06"})],
            "Один платеж ждет оплаты.",
        ]
    )
    services.llm = llm
    api.post(AGENT, json={"text": "Кто не оплатил?"})
    result = tool_result(llm)
    assert result["totals"]["unpaid"] == 1
    assert [(p["booking_id"], p["old_link"]) for p in result["payments"]] == [(keep_id, False)]


def test_bookings_totals_separate_statuses(owner_agent) -> None:
    api, services, _, tid = owner_agent
    with services.factory() as s:
        t = s.get(Tenant, tid)
        book(s, t, client=add_anya(s, tid))
        cancelled = book(s, t, name="Коррекция", start=at(17))
        expired = book(s, t, name="Коррекция", start=at(18, 30))
        cancelled.status = BookingStatus.CANCELLED
        expired.status = BookingStatus.EXPIRED
        s.commit()
    llm = ScriptedLLM(
        [[("list_bookings", {"date_from": "2026-12-06", "date_to": "2026-12-06"})], "Одна запись."]
    )
    services.llm = llm
    api.post(AGENT, json={"text": "загрузка на завтра"})
    totals = tool_result(llm)["totals"]
    assert totals["bookings"] == 1 and totals["waiting_payment"] == 1 and totals["paid_bookings"] == 0
    assert totals["by_status"] == {"ждет оплаты": 1}
    assert totals["inactive_by_status"] == {"отменена": 1, "снята без оплаты": 1}
    assert [b["status"] for b in tool_result(llm)["bookings"]] == ["hold"]


def test_owner_may_repeat_amount_from_previous_answer(owner_agent) -> None:
    api, services, _, _ = owner_agent
    services.llm = ScriptedLLM(["Повторяю: 900 ₽."])
    with services.factory() as s:
        conv = s.scalars(select(Conversation).where(Conversation.channel == Channel.OWNER.value)).first()
        assert conv is None
    api.post(AGENT, json={"text": "напомни, там было 900 ₽?"})
    assert api.get(AGENT).json()["messages"][-1]["content"] == "Повторяю: 900 ₽."


async def test_unpaid_for_tomorrow_counts_links_created_today(owner_agent) -> None:
    # Ссылка создана сегодня, визит завтра: «кто не оплатил на завтра» должен ее видеть.
    api, services, gw, tid = owner_agent
    with services.factory() as s:
        t = s.get(Tenant, tid)
        await get_or_create_link(s, gw, book(s, t, client=add_anya(s, tid)), NOW)
    llm = ScriptedLLM([[("list_payments", {"date_from": "2026-12-06", "date_to": "2026-12-06"})], "Аня."])
    services.llm = llm
    api.post(AGENT, json={"text": "кто не оплатил на завтра?"})
    result = tool_result(llm)
    assert result["totals"]["unpaid"] == 1 and result["period_by"] == "дата визита"
    llm = ScriptedLLM([[("list_payments", {"date_from": "2026-12-05", "date_to": "2026-12-05"})], "Никто."])
    services.llm = llm
    api.post(AGENT, json={"text": "кто не оплатил на сегодня?"})
    assert tool_result(llm)["totals"]["unpaid"] == 0

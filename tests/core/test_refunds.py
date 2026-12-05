import asyncio
from dataclasses import dataclass, field, replace
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from bron.core.booking import BookingStatus
from bron.core.journal import Conversation, OwnerTask, OwnerTaskKind
from bron.core.payments import PaymentRecord, check_payment, get_or_create_link
from bron.core.timeutil import to_db
from bron.seed import seed_yulia
from bron.yookassa.errors import Transport
from bron.yookassa.models import Page, Refund
from tests.core.test_payments import NOW, FakeGateway, book


@pytest.fixture
def studio(s):
    tenant = seed_yulia(s)
    s.commit()
    return tenant


@dataclass
class RefundGateway(FakeGateway):
    refunds: dict[str, Refund] = field(default_factory=dict)
    refund_calls: list[dict] = field(default_factory=list)
    refund_status: str = "succeeded"
    lose_refund_answer: bool = False
    resume_create: asyncio.Event | None = None
    create_started: asyncio.Event = field(default_factory=asyncio.Event)

    async def create_refund(self, *, payment_id, amount_kop, description, receipt):
        self.refund_calls.append(dict(payment_id=payment_id, amount_kop=amount_kop, receipt=receipt))
        self.create_started.set()
        if self.resume_create is not None:
            await self.resume_create.wait()
        refund = Refund(
            f"refund-{len(self.refund_calls)}", self.refund_status, amount_kop, payment_id, description
        )
        self.refunds[refund.id] = refund
        if self.lose_refund_answer:
            raise Transport("timeout", "нет ответа")
        return refund

    async def get_refund(self, id):
        return self.refunds[id]

    @staticmethod
    def _page(items, cursor):
        i = int(cursor or 0)
        return Page(tuple(items[i : i + 1]), str(i + 1) if i + 1 < len(items) else None)

    async def list_refunds(self, *, payment_id=None, cursor=None, **filters):
        if payment_id is not None:
            return self._page([r for r in self.refunds.values() if r.payment_id == payment_id], cursor)
        self.day_queries.append(("refund", dict(cursor=cursor, **filters)))
        return self._page(list(self.refunds.values()), cursor)

    async def list_payments(self, *, cursor=None, **filters):
        self.day_queries.append(("payment", dict(cursor=cursor, **filters)))
        return self._page(list(self.payments.values()), cursor)

    day_queries: list[tuple[str, dict]] = field(default_factory=list)


async def paid_booking(s, studio, gw, **kwargs):
    booking = book(s, studio, **kwargs)
    await get_or_create_link(s, gw, booking, NOW)
    payment = s.scalars(select(PaymentRecord).where(PaymentRecord.booking_id == booking.id)).one()
    gw.pay(payment.yk_payment_id)
    await check_payment(s, gw, payment, NOW)
    return booking, payment


def test_cancel_hold_frees_slot_without_owner_task(s, studio):
    from bron.core.refunds import request_cancel

    booking = book(s, studio)
    request_cancel(s, booking, NOW)
    assert booking.status is BookingStatus.CANCELLED
    assert s.scalars(select(OwnerTask)).all() == []
    assert book(s, studio).start_at == booking.start_at


async def test_cancel_paid_opens_task_for_specific_payment(s, studio):
    from bron.core.refunds import request_cancel

    gw = RefundGateway()
    booking, payment = await paid_booking(s, studio, gw)
    request_cancel(s, booking, NOW + timedelta(minutes=1))
    request_cancel(s, booking, NOW + timedelta(minutes=1))
    task = s.scalars(select(OwnerTask)).one()
    assert booking.status is BookingStatus.CANCEL_REQUESTED
    assert task.kind is OwnerTaskKind.REFUND_REQUEST
    assert task.payment_id == payment.id and task.status == "open"
    assert "1\u00a0050\u00a0₽" in task.text


async def test_payment_of_cancelled_hold_goes_to_owner_without_reviving_booking(s, studio):
    from bron.core.refunds import request_cancel

    gw = RefundGateway()
    booking = book(s, studio)
    await get_or_create_link(s, gw, booking, NOW)
    payment = s.scalars(select(PaymentRecord)).one()
    request_cancel(s, booking, NOW)
    gw.pay(payment.yk_payment_id)
    assert await check_payment(s, gw, payment, NOW) == "late_payment"
    assert booking.status is BookingStatus.CANCELLED
    assert s.scalars(select(OwnerTask)).one().kind is OwnerTaskKind.LATE_PAYMENT


async def test_refund_limit_includes_partial_and_can_return_remaining(s, studio):
    from bron.core.refunds import RefundError, RefundStatus, refund_payment

    gw = RefundGateway()
    booking, payment = await paid_booking(s, studio, gw)
    first = await refund_payment(s, gw, payment, 10_025, NOW, "Частично")
    assert first.status is RefundStatus.SUCCEEDED
    assert booking.status is BookingStatus.PAID
    with pytest.raises(RefundError, match="остаток"):
        await refund_payment(s, gw, payment, 95_000, NOW, "Превышение")
    last = await refund_payment(s, gw, payment, None, NOW, "Остаток")
    assert last.amount_kop == 94_975
    assert booking.status is BookingStatus.REFUNDED
    with pytest.raises(RefundError, match="остаток"):
        await refund_payment(s, gw, payment, 1, NOW, "Лишняя попытка")
    assert len(gw.refund_calls) == 2


async def test_poll_closes_task_refunded_in_yookassa_cabinet(s, studio):
    from bron.core.refunds import poll_refunds, request_cancel

    gw = RefundGateway()
    booking, payment = await paid_booking(s, studio, gw)
    request_cancel(s, booking, NOW + timedelta(minutes=1))
    for i, amount in enumerate((10_000, 95_000)):
        r = Refund(f"outside-{i}", "succeeded", amount, payment.yk_payment_id, "Возврат из кабинета")
        gw.refunds[r.id] = r
    counts = await poll_refunds(s, lambda _: gw, NOW + timedelta(minutes=2))
    assert counts == {"external": 1}
    assert s.scalars(select(OwnerTask)).one().status == "done"
    assert booking.status is BookingStatus.REFUNDED
    assert await poll_refunds(s, lambda _: gw, NOW + timedelta(minutes=3)) == {}
    assert gw.refund_calls == []


async def test_refund_made_in_yookassa_cabinet_reduces_remaining(s, studio):
    from bron.core.refunds import RefundStatus, refund_payment

    gw = RefundGateway()
    booking, payment = await paid_booking(s, studio, gw)
    outside = Refund("outside-1", "succeeded", 10_000, payment.yk_payment_id, "Возврат из кабинета")
    gw.refunds[outside.id] = outside
    rest = await refund_payment(s, gw, payment, None, NOW, "Отмена")
    assert rest.amount_kop == 95_000 and rest.status is RefundStatus.SUCCEEDED
    assert gw.refund_calls[0]["amount_kop"] == 95_000
    assert booking.status is BookingStatus.REFUNDED


@pytest.mark.parametrize("service", ["2D", "Уголки"])
async def test_refund_receipt_keeps_original_fiscal_details(s, studio, service):
    from bron.core.refunds import refund_payment
    from bron.yookassa.money import rub_amount

    gw = RefundGateway()
    booking, payment = await paid_booking(s, studio, gw, name=service)
    original = gw.created[0]["receipt"]
    booking.client.phone = "79990000000"
    booking.service.name = "Новое название"
    s.commit()
    await refund_payment(s, gw, payment, 10_025, NOW, "Частично")
    sent = gw.refund_calls[0]["receipt"]
    assert sent == {**original, "items": [{**original["items"][0], "amount": rub_amount(10_025)}]}
    assert sent["items"][0]["payment_mode"] == payment.payment_mode


async def test_unknown_refund_is_found_in_pages_without_second_create(s, studio):
    from bron.core.refunds import RefundError, RefundStatus, poll_refunds, refund_payment

    gw = RefundGateway(lose_refund_answer=True)
    booking, payment = await paid_booking(s, studio, gw)
    gw.refunds["other"] = Refund("other", "succeeded", 10_000, payment.yk_payment_id)
    record = await refund_payment(s, gw, payment, 10_000, NOW, "Частично")
    assert record.yk_refund_id is None and record.status is RefundStatus.PENDING
    with pytest.raises(RefundError, match="неизвестен"):
        await refund_payment(s, gw, payment, 10_000, NOW, "Повтор")
    assert await poll_refunds(s, lambda tid: gw, NOW + timedelta(minutes=1)) == {"succeeded": 1}
    assert record.yk_refund_id == "refund-1" and record.status is RefundStatus.SUCCEEDED
    assert booking.status is BookingStatus.PAID
    assert len(gw.refund_calls) == 1


async def test_pending_refund_reserves_amount_and_cancelled_refund_releases_it(s, studio):
    from bron.core.refunds import RefundError, RefundStatus, check_refund, refund_payment

    gw = RefundGateway(refund_status="pending")
    _, payment = await paid_booking(s, studio, gw)
    record = await refund_payment(s, gw, payment, None, NOW, "Полный возврат")
    assert record.status is RefundStatus.PENDING
    with pytest.raises(RefundError, match="остаток"):
        await refund_payment(s, gw, payment, 1, NOW, "Лишняя попытка")
    gw.refunds[record.yk_refund_id] = replace(gw.refunds[record.yk_refund_id], status="canceled")
    assert await check_refund(s, gw, record, NOW) == RefundStatus.CANCELED
    assert (
        await refund_payment(s, gw, payment, None, NOW, "По решению владельца")
    ).amount_kop == payment.amount_kop


async def test_worker_closes_task_and_notifies_once_on_full_success(s, studio, factory, monkeypatch):
    from types import SimpleNamespace

    from bron import workers
    from bron.core.refunds import check_refund, refund_payment, request_cancel

    gw = RefundGateway(refund_status="pending")
    booking, payment = await paid_booking(s, studio, gw)
    conv = Conversation(
        tenant_id=studio.id,
        channel="chat",
        external_id="web-1",
        booking_id=booking.id,
        created_at=to_db(NOW),
        updated_at=to_db(NOW),
    )
    s.add(conv)
    request_cancel(s, booking, NOW)
    task = s.scalars(select(OwnerTask)).one()
    record = await refund_payment(s, gw, payment, None, NOW, "Клиент отменил")
    assert task.status == "open" and booking.status is BookingStatus.CANCEL_REQUESTED
    assert conv.messages == []
    gw.refunds[record.yk_refund_id] = replace(gw.refunds[record.yk_refund_id], status="succeeded")
    later = NOW + timedelta(minutes=1)
    monkeypatch.setattr(workers, "utcnow", lambda: later)
    services = SimpleNamespace(
        factory=factory, gateway=lambda tid: gw, settings=SimpleNamespace(reminder_hours=24)
    )
    assert await workers.tick(services) == {"refund_succeeded": 1}
    await check_refund(s, gw, record, later)
    for obj in (booking, task, conv):
        s.refresh(obj)
    assert task.status == "done" and task.resolved_at == to_db(later)
    assert booking.status is BookingStatus.REFUNDED
    assert [x["content"] for x in conv.messages] == [
        "Возврат 1\u00a0050\u00a0₽ оформлен, чек возврата придет на ваш контакт"
    ]


@pytest.mark.parametrize("kind", [OwnerTaskKind.SUPERSEDED_PAYMENT, OwnerTaskKind.LATE_PAYMENT])
async def test_exception_refund_resolves_only_its_task_without_changing_paid_booking(s, studio, kind):
    from bron.core.refunds import refund_payment

    gw = RefundGateway()
    booking, payment = await paid_booking(s, studio, gw)
    task = OwnerTask(
        tenant_id=studio.id, booking_id=booking.id, payment_id=payment.id, kind=kind, created_at=to_db(NOW)
    )
    other_task = OwnerTask(
        tenant_id=studio.id, booking_id=booking.id, kind=OwnerTaskKind.HANDOFF, created_at=to_db(NOW)
    )
    s.add_all([task, other_task])
    await refund_payment(s, gw, payment, None, NOW, "Исключение")
    assert booking.status is BookingStatus.PAID
    assert task.status == "done" and other_task.status == "open"


async def test_payment_recheck_does_not_reopen_resolved_exception(s, studio):
    from bron.core.refunds import refund_payment

    gw = RefundGateway()
    booking, payment = await paid_booking(s, studio, gw)
    payment.superseded = True
    await check_payment(s, gw, payment, NOW)
    await refund_payment(s, gw, payment, None, NOW, "Старая ссылка")
    await check_payment(s, gw, payment, NOW)
    assert s.scalars(select(OwnerTask)).one().status == "done"
    assert booking.status is BookingStatus.PAID


async def test_concurrent_refund_sees_reservation_before_provider_answers(s, studio, factory):
    from bron.core.refunds import RefundError, refund_payment

    resume = asyncio.Event()
    gw = RefundGateway(resume_create=resume)
    _, payment = await paid_booking(s, studio, gw)
    first = asyncio.create_task(refund_payment(s, gw, payment, None, NOW, "Первая попытка"))
    try:
        await asyncio.wait_for(gw.create_started.wait(), timeout=3)
        with factory() as second_session:
            duplicate = second_session.get(PaymentRecord, payment.id)
            with pytest.raises(RefundError, match="неизвестен"):
                await refund_payment(second_session, gw, duplicate, None, NOW, "Вторая попытка")
    finally:
        resume.set()
        await first
    assert len(gw.refund_calls) == 1


async def test_reconcile_lists_all_pages_and_flags_discrepancies(s, studio):
    from bron.core.models import Tenant
    from bron.core.refunds import ReconciliationFlag, reconcile_day
    from bron.yookassa.models import Payment
    from tests.core.test_payments import at

    gw = RefundGateway()
    booking, payment = await paid_booking(s, studio, gw)
    no_payment = book(s, studio, start=at(17))
    no_payment.status = BookingStatus.PAID
    pending = book(s, studio, start=at(10))
    await get_or_create_link(s, gw, pending, NOW)
    gw.pay("pay-0002")
    gw.payments[payment.yk_payment_id] = replace(gw.payments[payment.yk_payment_id], amount_kop=104_999)
    gw.payments["outside"] = Payment("outside", "succeeded", 5_000)
    gw.payments["unmatched"] = Payment("unmatched", "succeeded", 5_000)
    foreign = Tenant(slug="other", name="Другое дело")
    s.add(foreign)
    s.flush()
    s.add(
        PaymentRecord(
            tenant_id=foreign.id,
            booking_id=booking.id,
            yk_payment_id="outside",
            amount_kop=5_000,
            payment_mode="prepayment",
            created_at=to_db(NOW),
        )
    )
    gw.refunds["ok"] = Refund("ok", "succeeded", 10_000, payment.yk_payment_id)
    gw.refunds["pending"] = Refund("pending", "pending", 10_000, payment.yk_payment_id)
    gw.refunds["outside"] = Refund("outside", "succeeded", 2_000, "outside")
    day = date(2026, 12, 6)
    result = await reconcile_day(s, gw, studio, day, "Europe/Moscow")
    queries = [kw for _, kw in gw.day_queries]
    assert all(kw["created_at_gte"] == "2026-12-05T21:00:00.000Z" for kw in queries)
    assert all(kw["created_at_lte"] == "2026-12-06T20:59:59.999Z" for kw in queries)
    assert [(kind, kw["cursor"]) for kind, kw in gw.day_queries] == [
        ("payment", None),
        ("payment", "1"),
        ("payment", "2"),
        ("payment", "3"),
        ("refund", None),
        ("refund", "1"),
        ("refund", "2"),
    ]
    payments = {row.yk_payment_id: row for row in result.rows if row.kind == "payment"}
    assert set(payments) == {payment.yk_payment_id, "pay-0002", "unmatched"}
    assert payments[payment.yk_payment_id].flags == (ReconciliationFlag.AMOUNT_MISMATCH,)
    assert payments["pay-0002"].flags == (ReconciliationFlag.BOOKING_NOT_PAID,)
    assert payments["unmatched"].flags == (ReconciliationFlag.MISSING_BOOKING,)
    assert [(row.booking_id, row.flags) for row in result.rows if row.kind == "booking"] == [
        (no_payment.id, (ReconciliationFlag.MISSING_SUCCEEDED_PAYMENT,)),
    ]
    refunds = {row.yk_refund_id: row for row in result.rows if row.kind == "refund"}
    assert set(refunds) == {"ok", "pending"}
    assert all(row.booking_id == booking.id for row in refunds.values())
    assert (result.received_kop, result.refunded_kop, result.net_kop) == (214_999, 10_000, 204_999)

from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import inspect, select

from bron.core.booking import BookingStatus, Channel
from bron.core.journal import Conversation
from bron.core.payments import (
    PaymentPurpose,
    PaymentRecord,
    active_payment,
    get_or_create_balance_link,
    get_or_create_link,
    poll_payments,
)
from bron.core.timeutil import to_db
from bron.db import init_db
from bron.workers import tick
from tests.core.test_payments import NOW, FakeGateway, at, book


def dialog(s, b):
    c = Conversation(
        tenant_id=b.tenant_id,
        client_id=b.client_id,
        booking_id=b.id,
        channel=Channel.CHAT.value,
        external_id=f"web-{b.id}",
        messages=[],
        created_at=to_db(NOW),
        updated_at=to_db(NOW),
    )
    s.add(c)
    s.commit()
    return c


async def prepay(s, gw, b):
    await get_or_create_link(s, gw, b, NOW)
    gw.pay("pay-0001")
    await poll_payments(s, lambda _: gw, NOW)


async def test_balance_has_own_link_and_receipt_and_notifies_on_success(s, studio):
    gw = FakeGateway()
    b = book(s, studio)
    c = dialog(s, b)
    await prepay(s, gw, b)
    first = await get_or_create_balance_link(s, gw, b, NOW)
    again = await get_or_create_balance_link(s, gw, b, NOW + timedelta(minutes=1))
    assert first.url == again.url and again.reused and len(gw.created) == 2
    assert gw.created[1]["amount_kop"] == b.price_kop - b.prepay_kop == 245_000
    item = gw.created[1]["receipt"]["items"][0]
    assert item["payment_mode"] == "full_payment" and item["amount"]["value"] == "2450.00"
    assert active_payment(s, b.id) is None
    assert active_payment(s, b.id, PaymentPurpose.BALANCE).yk_payment_id == "pay-0002"
    assert (await get_or_create_link(s, gw, b, NOW)).amount_kop == 105_000
    gw.pay("pay-0002")
    await poll_payments(s, lambda _: gw, NOW)
    assert b.status is BookingStatus.PAID
    assert "Остаток" in c.messages[-1]["content"] and "получен" in c.messages[-1]["content"]
    assert (await get_or_create_balance_link(s, gw, b, NOW)).status == "paid"
    assert len(gw.created) == 2
    assert [r.purpose for r in s.scalars(select(PaymentRecord).order_by(PaymentRecord.id))] == [
        PaymentPurpose.PREPAY,
        PaymentPurpose.BALANCE,
    ]


@pytest.mark.parametrize("full", [False, True])
async def test_tick_reminds_once_after_you_enter_demo_window(factory, s, studio, full):
    gw = FakeGateway()
    studio.address = "Тестовая улица, 15"
    b = book(s, studio, "Уголки" if full else "2D")
    c = dialog(s, b)
    await prepay(s, gw, b)
    settings = SimpleNamespace(reminder_hours=1)
    services = SimpleNamespace(factory=factory, gateway=lambda _: gw, settings=settings)
    assert await tick(services, now=at(12, 59)) == {}
    assert await tick(services, now=at(13)) == {"reminded": 1}
    assert await tick(services, now=at(13, 1)) == {}
    s.refresh(c)
    (reminder,) = [m["content"] for m in c.messages if m.get("event") == "reminder"]
    assert "06.12 в 14:00" in reminder and studio.address in reminder and b.service.name in reminder
    assert ("оплатить заранее" in reminder) is not full
    assert len(gw.created) == 1


def test_init_db_adds_reminders_to_existing_database(factory, s, studio):
    from bron.core import reminders

    b = book(s, studio)
    bind = factory.kw["bind"]
    reminders.BookingReminder.__table__.drop(bind)
    assert not inspect(bind).has_table("booking_reminders")
    init_db(bind)
    assert inspect(bind).has_table("booking_reminders")
    s.refresh(b)
    assert b.status is BookingStatus.HOLD

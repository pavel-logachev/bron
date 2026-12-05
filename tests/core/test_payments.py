import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from bron.core.booking import BookingStatus, Channel, expire_holds, hold_slot
from bron.core.journal import OwnerTask, OwnerTaskKind
from bron.core.payments import (
    LINK_TTL,
    UNKNOWN_TTL,
    PaymentRecord,
    PaymentStatus,
    check_payment,
    get_or_create_link,
    poll_payments,
)
from bron.core.slots import to_utc
from bron.seed import seed_yulia
from bron.yookassa.errors import InvalidRequest, Transport
from bron.yookassa.models import Page, Payment
from tests.conftest import add_client

NOW = to_utc(datetime(2026, 12, 5, 12, 0), "Europe/Moscow")


def at(h: int, m: int = 0, day: int = 6) -> datetime:
    return to_utc(datetime(2026, 12, day, h, m), "Europe/Moscow")


@dataclass
class FakeGateway:
    """Подменная ЮKassa: хранит платежи, умеет сбой на создании."""

    payments: dict[str, Payment] = field(default_factory=dict)
    created: list[dict] = field(default_factory=list)
    fail_create: Exception | None = None
    create_but_lose_answer: bool = False

    async def create_payment(
        self,
        amount_kop,
        description,
        receipt,
        save_payment_method=None,
        payment_method_id=None,
        *,
        booking_id=None,
    ):
        n = len(self.payments) + 1
        p = Payment(
            id=f"pay-{n:04d}",
            status="pending",
            amount_kop=amount_kop,
            description=description,
            confirmation_url=f"https://yoomoney.ru/checkout/{n}",
        )
        if self.fail_create:
            raise self.fail_create
        self.created.append(
            {
                "amount_kop": amount_kop,
                "description": description,
                "receipt": receipt,
                "save_payment_method": save_payment_method,
                "payment_method_id": payment_method_id,
            }
        )
        self.payments[p.id] = p
        if self.create_but_lose_answer:
            raise Transport("timeout", "нет ответа")
        return p

    async def get_payment(self, id):
        return self.payments[id]

    async def list_payments(self, *, created_at_gte=None, limit=None):
        # Как настоящий MCP ЮKassa: дата с миллисекундами, иначе ошибка JSON-RPC.
        assert created_at_gte is None or re.fullmatch(
            r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", created_at_gte
        )
        return Page(items=tuple(self.payments.values()))

    async def list_refunds(self, *, payment_id=None, cursor=None, **filters):
        return Page(items=())

    def pay(self, id: str, method_id: str | None = None, saved: bool | None = None) -> None:
        self.payments[id] = replace(
            self.payments[id], status="succeeded", payment_method_id=method_id, payment_method_saved=saved
        )


@pytest.fixture
def studio(s):
    t = seed_yulia(s)
    s.commit()
    return t


def book(s, t, name="2D", start=None, now=NOW, client=None):
    svc = next(x for x in t.services if x.name == name)
    return hold_slot(
        s,
        tenant=t,
        service=svc,
        client=client or add_client(s, t),
        start=start or at(14),
        channel=Channel.CHAT,
        now=now,
    )


async def test_first_link_has_prepay_receipt(s, studio) -> None:
    gw = FakeGateway()
    b = book(s, studio)
    r = await get_or_create_link(s, gw, b, NOW)
    assert r.status == "link" and r.url and r.amount_kop == 105_000
    sent = gw.created[0]
    assert sent["amount_kop"] == 105_000
    assert sent["description"].startswith(f"Бронь №{b.id}: 2D")
    item = sent["receipt"]["items"][0]
    assert item["payment_mode"] == "prepayment" and item["amount"]["value"] == "1050.00"
    assert sent["receipt"]["customer"]["phone"] == b.client.phone


async def test_full_price_service_uses_full_prepayment(s, studio) -> None:
    gw = FakeGateway()
    b = book(s, studio, "Уголки")
    await get_or_create_link(s, gw, b, NOW)
    item = gw.created[0]["receipt"]["items"][0]
    assert item["payment_mode"] == "full_prepayment" and item["description"] == "Уголки"


async def test_same_link_while_alive_no_second_payment(s, studio) -> None:
    gw = FakeGateway()
    b = book(s, studio)
    first = await get_or_create_link(s, gw, b, NOW)
    again = await get_or_create_link(s, gw, b, NOW + timedelta(minutes=5))
    assert again.url == first.url and again.reused
    assert len(gw.created) == 1


async def test_consent_to_save_card_replaces_alive_link(s, studio) -> None:
    gw = FakeGateway()
    b = book(s, studio)
    first = await get_or_create_link(s, gw, b, NOW)
    saved = await get_or_create_link(s, gw, b, NOW + timedelta(minutes=1), save_card=True)
    assert saved.url != first.url and not saved.reused
    assert gw.created[-1]["save_payment_method"] == "optional"
    again = await get_or_create_link(s, gw, b, NOW + timedelta(minutes=2), save_card=True)
    assert again.url == saved.url and len(gw.created) == 2


async def test_expired_link_superseded_and_old_payment_goes_to_owner(s, studio) -> None:
    gw = FakeGateway()
    b = book(s, studio)
    first = await get_or_create_link(s, gw, b, NOW)
    second = await get_or_create_link(s, gw, b, NOW + LINK_TTL + timedelta(seconds=1))
    assert second.url != first.url and len(gw.created) == 2
    old = s.scalars(select(PaymentRecord).where(PaymentRecord.yk_payment_id == "pay-0001")).one()
    assert old.superseded
    gw.pay("pay-0001")
    assert await check_payment(s, gw, old, NOW + timedelta(minutes=12)) == "superseded_paid"
    assert s.scalars(select(OwnerTask)).one().kind is OwnerTaskKind.SUPERSEDED_PAYMENT
    assert b.status is BookingStatus.HOLD


async def test_paid_only_by_yookassa_status(s, studio) -> None:
    gw = FakeGateway()
    b = book(s, studio)
    await get_or_create_link(s, gw, b, NOW)
    rec = s.scalars(select(PaymentRecord)).one()
    assert await check_payment(s, gw, rec, NOW) == "pending"  # клиент пишет «я оплатил», а оплаты нет
    assert b.status is BookingStatus.HOLD
    gw.pay(rec.yk_payment_id)
    assert await check_payment(s, gw, rec, NOW + timedelta(minutes=1)) == "paid"
    assert b.status is BookingStatus.PAID
    assert (await get_or_create_link(s, gw, b, NOW)).status == "paid"
    assert len(gw.created) == 1


async def test_unknown_outcome_found_by_description(s, studio) -> None:
    gw = FakeGateway(create_but_lose_answer=True)
    b = book(s, studio)
    r = await get_or_create_link(s, gw, b, NOW)
    assert r.status == "unknown"
    gw.create_but_lose_answer = False
    gw.pay("pay-0001")
    counts = await poll_payments(s, lambda _tid: gw, NOW + timedelta(seconds=30))
    assert counts == {"paid": 1}
    assert b.status is BookingStatus.PAID
    assert len(gw.created) == 1  # второй платеж не создавали


async def test_unknown_outcome_not_created_allows_new_link(s, studio) -> None:
    gw = FakeGateway(fail_create=Transport("timeout", "нет ответа"))
    b = book(s, studio)
    assert (await get_or_create_link(s, gw, b, NOW)).status == "unknown"
    gw.fail_create = None
    assert (await get_or_create_link(s, gw, b, NOW + timedelta(minutes=1))).status == "unknown"
    r = await get_or_create_link(s, gw, b, NOW + UNKNOWN_TTL + timedelta(seconds=1))
    assert r.status == "link" and len(gw.created) == 1


async def test_late_payment_when_slot_taken_goes_to_owner(s, studio) -> None:
    gw = FakeGateway()
    a = book(s, studio)
    await get_or_create_link(s, gw, a, NOW)
    expire_holds(s, NOW + timedelta(minutes=16))
    book(s, studio, now=NOW + timedelta(minutes=17))  # окно взяли другие
    gw.pay("pay-0001")
    rec = s.scalars(select(PaymentRecord)).one()
    assert await check_payment(s, gw, rec, NOW + timedelta(minutes=18)) == "late_payment"
    assert a.status is BookingStatus.EXPIRED
    assert s.scalars(select(OwnerTask)).one().kind is OwnerTaskKind.LATE_PAYMENT


@pytest.mark.parametrize("saved", [None, True, False])
async def test_save_card_stores_consent_unless_gateway_declined(s, studio, saved) -> None:
    gw = FakeGateway()
    b = book(s, studio)
    await get_or_create_link(s, gw, b, NOW, save_card=True)
    assert gw.created[0]["save_payment_method"] == "optional"
    gw.pay("pay-0001", method_id="pm-777", saved=saved)
    rec = s.scalars(select(PaymentRecord)).one()
    await check_payment(s, gw, rec, NOW + timedelta(minutes=1))
    assert b.client.payment_method_id == (None if saved is False else "pm-777")
    assert b.client.saved_card_consent_at == (None if saved is False else rec.created_at)


async def test_rejected_payment_is_reported(s, studio) -> None:
    gw = FakeGateway(fail_create=InvalidRequest("invalid_request", "receipt is required"))
    b = book(s, studio)
    with pytest.raises(Exception, match="ЮKassa отклонила"):
        await get_or_create_link(s, gw, b, NOW)
    assert s.scalars(select(PaymentRecord)).all() == []


def test_status_enum_matches_yookassa() -> None:
    assert {x.value for x in PaymentStatus} == {"pending", "waiting_for_capture", "succeeded", "canceled"}


async def test_paid_message_goes_to_client_dialog(s, studio) -> None:
    from bron.core.booking import Channel as Ch
    from bron.core.journal import Conversation

    gw = FakeGateway()
    b = book(s, studio)
    s.add(
        Conversation(
            tenant_id=studio.id,
            channel=Ch.CHAT.value,
            external_id="web-1",
            booking_id=b.id,
            messages=[],
            created_at=NOW.replace(tzinfo=None),
            updated_at=NOW.replace(tzinfo=None),
        )
    )
    s.commit()
    await get_or_create_link(s, gw, b, NOW)
    gw.pay("pay-0001")
    await poll_payments(s, lambda _tid: gw, NOW + timedelta(minutes=1))
    conv = s.scalars(select(Conversation)).one()
    assert conv.messages[-1]["content"].startswith(
        "Оплата 1\u00a0050\u00a0₽ получена, вы записаны: 2D, 06.12 в 14:00"
    )

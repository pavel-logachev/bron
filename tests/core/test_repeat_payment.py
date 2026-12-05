import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select

from bron.core.booking import Booking, BookingStatus
from bron.core.payments import PaymentError, PaymentRecord, get_or_create_link, pay_with_saved_card
from bron.core.timeutil import to_db
from tests.core.test_payments import LINK_TTL, NOW, FakeGateway, book


class InstantGateway(FakeGateway):
    async def create_payment(self, *args, **kwargs):
        await asyncio.sleep(0)
        payment = await super().create_payment(*args, **kwargs)
        if kwargs.get("payment_method_id"):
            payment = replace(payment, status="succeeded", confirmation_url=None)
            self.payments[payment.id] = payment
        return payment


def allow_card(b):
    b.client.payment_method_id = "pm-777"
    b.client.saved_card_consent_at = to_db(NOW)


@pytest.mark.parametrize(("consent", "confirmed"), [(False, True), (True, False)])
async def test_repeat_refuses_without_both_consents(s, studio, consent, confirmed):

    gw = FakeGateway()
    b = book(s, studio)
    allow_card(b)
    if not consent:
        b.client.saved_card_consent_at = None
    with pytest.raises(PaymentError):
        await pay_with_saved_card(s, gw, b, NOW, confirmed)
    assert not gw.created


async def test_repeat_uses_booking_price_and_applies_immediate_success(s, studio):

    gw = InstantGateway()
    b = book(s, studio)
    allow_card(b)
    result = await pay_with_saved_card(s, gw, b, NOW, True)
    assert result.status == "paid" and result.url is None
    assert gw.created[0]["payment_method_id"] == "pm-777"
    assert gw.created[0]["amount_kop"] == b.prepay_kop == 105_000
    assert gw.created[0]["receipt"]["items"][0]["payment_mode"] == "prepayment"
    assert b.status is BookingStatus.PAID
    assert s.scalars(select(PaymentRecord)).one().purpose.value == "repeat"


@pytest.mark.parametrize("lose_answer", [False, True])
async def test_repeat_prevents_second_payment_or_link(s, studio, lose_answer):

    gw = FakeGateway(create_but_lose_answer=lose_answer)
    b = book(s, studio)
    allow_card(b)
    charge = pay_with_saved_card
    result = await charge(s, gw, b, NOW, True)
    rec = s.scalars(select(PaymentRecord)).one()
    assert (rec.yk_payment_id is None) == lose_answer
    assert result.status == ("unknown" if lose_answer else "pending")
    for result in (
        await get_or_create_link(s, gw, b, NOW + LINK_TTL + timedelta(seconds=1)),
        await charge(s, gw, b, NOW, True),
    ):
        assert result.status == "pending" and not result.url
    assert len(gw.created) == 1


async def test_repeat_and_link_cannot_create_two_payments(factory, s, studio):

    gw = InstantGateway()
    b = book(s, studio)
    allow_card(b)
    s.commit()
    with factory() as other:
        results = await asyncio.gather(
            pay_with_saved_card(s, gw, b, NOW, True),
            get_or_create_link(other, gw, other.get(Booking, b.id), NOW),
        )
    assert [r.status for r in results] == ["paid", "paid"]
    assert len(gw.created) == 1

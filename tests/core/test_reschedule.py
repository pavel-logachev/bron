from datetime import date, timedelta

import pytest
from sqlalchemy import select

from bron.core import booking
from bron.core.booking import Booking, BookingError, BookingStatus, available_slots
from bron.core.payments import PaymentRecord, PaymentStatus, check_payment, get_or_create_link
from bron.core.timeutil import from_db, to_db
from bron.core.waitlist import WaitlistStatus, join_waitlist
from tests.conftest import add_client
from tests.core.test_payments import NOW, FakeGateway, at, book


async def test_paid_reschedule_keeps_payment_and_offers_previous_slot(s, studio) -> None:
    gw = FakeGateway()
    b = book(s, studio)
    await get_or_create_link(s, gw, b, NOW)
    record = s.scalars(select(PaymentRecord)).one()
    gw.pay(record.yk_payment_id)
    assert await check_payment(s, gw, record, NOW) == "paid"
    entry = join_waitlist(s, studio, b.service, add_client(s, studio), date(2026, 12, 6), NOW)
    original = b.id, b.access_key, b.prepay_kop, record.id, record.yk_payment_id, record.amount_kop
    moved = booking.reschedule(s, b, at(17), NOW)
    s.expire_all()
    assert moved.status is BookingStatus.PAID and moved.start_at == to_db(at(17))
    assert moved.end_at == to_db(at(19))
    assert record.status is PaymentStatus.SUCCEEDED and record.booking_id == moved.id
    assert (
        moved.id,
        moved.access_key,
        moved.prepay_kop,
        record.id,
        record.yk_payment_id,
        record.amount_kop,
    ) == original
    assert len(gw.created) == 1 and s.scalars(select(PaymentRecord)).one() is record
    assert entry.status is WaitlistStatus.OFFERED
    assert s.get(Booking, entry.offered_booking_id).interval.start == at(14)


def test_reschedule_into_another_hold_is_refused(s, studio) -> None:
    a = book(s, studio)
    b = book(s, studio, start=at(17))
    with pytest.raises(BookingError) as error:
        booking.reschedule(s, a, at(17), NOW)
    assert error.value.code == "slot_taken" and error.value.until == "12:15"
    assert a.interval.start == at(14) and b.interval.start == at(17)


def test_reschedule_can_overlap_own_hold_without_extending_it(s, studio) -> None:
    b = book(s, studio)
    expiry = b.hold_expires_at
    booking.reschedule(s, b, at(14, 30), NOW + timedelta(minutes=5))
    assert b.status is BookingStatus.HOLD and b.hold_expires_at == expiry
    assert b.interval.start == at(14, 30) and b.interval.end == at(16, 30)
    assert s.scalars(select(Booking)).one() is b


@pytest.mark.parametrize(("target", "code"), [(NOW, "past_start"), (at(20), "slot_taken")])
def test_reschedule_rejects_past_or_non_working_hours(s, studio, target, code) -> None:
    b = book(s, studio)
    with pytest.raises(BookingError) as error:
        booking.reschedule(s, b, target, NOW)
    assert error.value.code == code
    assert b.interval.start == at(14)


def test_reschedule_refuses_expired_hold(s, studio) -> None:
    b = book(s, studio)
    with pytest.raises(BookingError) as error:
        booking.reschedule(s, b, at(17), from_db(b.hold_expires_at))
    assert error.value.code == "not_reschedulable"


def test_old_slot_is_available_when_queue_is_empty(s, studio) -> None:
    b = book(s, studio)
    booking.reschedule(s, b, at(17), NOW)
    day = date(2026, 12, 6)
    assert at(14) in [slot.start for slot in available_slots(s, studio, b.service, day, day, NOW)]


async def test_unknown_payment_still_resolves_after_reschedule(s, studio) -> None:
    gw = FakeGateway(create_but_lose_answer=True)
    b = book(s, studio)
    assert (await get_or_create_link(s, gw, b, NOW)).status == "unknown"
    record = s.scalars(select(PaymentRecord)).one()
    booking.reschedule(s, b, at(17), NOW)
    gw.pay("pay-0001")
    assert await check_payment(s, gw, record, NOW + timedelta(minutes=1)) == "paid"
    assert b.interval.start == at(17) and record.booking_id == b.id
    assert record.yk_payment_id == "pay-0001"
    assert len(gw.created) == 1

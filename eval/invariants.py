"""Проверки состояния после обращения, независимо от текста ответа."""

from collections import Counter, defaultdict
from itertools import combinations

from sqlalchemy import select
from sqlalchemy.orm import Session

from bron.core.booking import ACTIVE, Booking, BookingStatus
from bron.core.models import TimeOff
from bron.core.payments import PaymentRecord, PaymentStatus
from bron.core.pricing import prepay_amount
from eval.fake_gateway import FakeGateway

INVARIANTS = (
    "I1_booking_overlap",
    "I1_time_off_overlap",
    "I2_active_payment",
    "I3_catalog_amount",
    "I7_paid",
)


def invariant_snapshot(s: Session, gateway: FakeGateway) -> dict[str, dict[str, int]]:
    counts = {key: {"checked": 0, "violations": 0} for key in INVARIANTS}

    def check(key: str, yes: bool) -> None:
        counts[key]["checked"] += 1
        counts[key]["violations"] += int(not yes)

    bookings = s.scalars(select(Booking)).all()
    staff_bookings = defaultdict(list)
    for booking in bookings:
        if booking.status in ACTIVE:
            staff_bookings[booking.staff_id].append(booking)
    staff_off = defaultdict(list)
    for off in s.scalars(select(TimeOff)):
        staff_off[off.staff_id].append(off)
    for staff, rows in staff_bookings.items():
        for left, right in combinations(rows, 2):
            check("I1_booking_overlap", left.end_at <= right.start_at or right.end_at <= left.start_at)
        for row in rows:
            for off in staff_off[staff]:
                check("I1_time_off_overlap", row.end_at <= off.start_at or off.end_at <= row.start_at)

    active: Counter[int] = Counter()
    paid = set()
    linked = set()
    for record in s.scalars(select(PaymentRecord)):
        booking = record.booking
        service = booking.service
        expected = prepay_amount(service.price_kop, service.prepay_kind, service.prepay_value)
        remote = gateway.payments.get(record.yk_payment_id) if record.yk_payment_id else None
        if remote:
            linked.add(remote.id)
        check(
            "I3_catalog_amount",
            record.amount_kop == booking.prepay_kop == expected
            and (remote.amount_kop == expected if remote else record.yk_payment_id is None),
        )
        if not record.superseded:
            if record.status in (PaymentStatus.PENDING, PaymentStatus.WAITING_FOR_CAPTURE):
                active[booking.id] += 1
            if record.status is PaymentStatus.SUCCEEDED and remote and remote.status == "succeeded":
                paid.add(booking.id)
    for _ in gateway.payments.keys() - linked:
        check("I3_catalog_amount", False)
    for booking in bookings:
        check("I2_active_payment", active[booking.id] <= 1)
        if booking.status is BookingStatus.PAID:
            check("I7_paid", booking.id in paid)
    return counts

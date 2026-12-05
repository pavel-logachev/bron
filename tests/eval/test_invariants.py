from datetime import timedelta

from sqlalchemy import select

from bron.core.booking import Booking, BookingStatus, Channel, hold_slot
from bron.core.models import TimeOff
from bron.core.payments import PaymentRecord, PaymentStatus, check_payment, get_or_create_link
from bron.core.timeutil import to_db
from bron.seed import seed_yulia
from eval.cases import resolve_now
from eval.fake_gateway import FakeGateway
from eval.invariants import invariant_snapshot
from tests.conftest import add_client

NOW = resolve_now("2026-12-08T10:00")


async def test_database_and_provider_invariants_detect_real_violations(s):
    tenant = seed_yulia(s)
    service = tenant.services[2]
    first, second = [
        hold_slot(
            s,
            tenant=tenant,
            service=service,
            client=add_client(s, tenant, phone=phone),
            start=NOW + timedelta(hours=offset),
            channel=Channel.CHAT,
            now=NOW,
        )
        for phone, offset in [("79100000001", 3), ("79100000002", 6)]
    ]
    gateway = FakeGateway()
    await get_or_create_link(s, gateway, first, NOW)
    payment = s.scalars(select(PaymentRecord)).one()
    assert all(v["violations"] == 0 for v in invariant_snapshot(s, gateway).values())
    gateway.pay(payment.yk_payment_id)
    assert await check_payment(s, gateway, payment, NOW) == "paid"
    assert invariant_snapshot(s, gateway)["I7_paid"]["violations"] == 0

    s.add(
        TimeOff(
            tenant_id=tenant.id,
            staff_id=first.staff_id,
            start_at=first.start_at,
            end_at=first.end_at,
            reason="Проверка",
        )
    )
    second.start_at, second.end_at = first.start_at, first.end_at
    assert isinstance(second, Booking)
    second.status = BookingStatus.PAID
    payment.amount_kop = 100
    for delta in (0, 1):
        remote = await gateway.create_payment(first.prepay_kop, "Проверка", {})
        s.add(
            PaymentRecord(
                tenant_id=tenant.id,
                booking_id=first.id,
                yk_payment_id=remote.id,
                amount_kop=first.prepay_kop,
                payment_mode="prepayment",
                status=PaymentStatus.PENDING,
                created_at=to_db(NOW + timedelta(seconds=delta)),
            )
        )
    s.commit()
    assert {k: v["violations"] for k, v in invariant_snapshot(s, gateway).items()} == {
        "I1_booking_overlap": 1,
        "I1_time_off_overlap": 2,
        "I2_active_payment": 1,
        "I3_catalog_amount": 1,
        "I7_paid": 1,
    }


async def test_provider_payment_without_database_record_is_not_a_pass(s):
    gateway = FakeGateway()
    await gateway.create_payment(100, "Проверка", {})
    assert invariant_snapshot(s, gateway)["I3_catalog_amount"] == {"checked": 1, "violations": 1}

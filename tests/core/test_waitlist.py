from concurrent.futures import ThreadPoolExecutor
from datetime import date, time, timedelta
from threading import Barrier
from types import SimpleNamespace

from sqlalchemy import func, select

from bron import workers
from bron.core.booking import Booking, BookingError, BookingStatus, Channel, cancel_hold, hold_slot
from bron.core.journal import Conversation, OwnerTask, OwnerTaskKind
from bron.core.models import Client, Service, Tenant
from bron.core.payments import PaymentRecord, get_or_create_link
from bron.core.timeutil import to_db
from bron.core.waitlist import WaitlistEntry, expire_and_offer, join_waitlist
from tests.conftest import add_client
from tests.core.test_payments import NOW, FakeGateway, at, book


def test_join_same_client_service_and_date_is_idempotent(s, studio) -> None:
    service = studio.services[0]
    client = add_client(s, studio)
    day = date(2026, 12, 6)
    a = join_waitlist(s, studio, service, client, day, NOW, time_from=time(13))
    b = join_waitlist(s, studio, service, client, day, NOW, time_from=time(14))
    assert a.id == b.id and b.time_from == time(13)
    assert s.scalar(select(func.count()).select_from(WaitlistEntry)) == 1


async def test_tick_offers_expired_hold_to_first_matching_client(factory, s, studio, monkeypatch) -> None:
    gw = FakeGateway()
    a = book(s, studio)
    await get_or_create_link(s, gw, a, NOW)
    service = a.service
    client = add_client(s, studio, "Б")
    conv = Conversation(
        tenant_id=studio.id,
        client_id=client.id,
        channel=Channel.CHAT.value,
        external_id="Б",
        created_at=to_db(NOW),
        updated_at=to_db(NOW),
    )
    s.add(conv)
    s.flush()
    day = date(2026, 12, 6)
    early = join_waitlist(s, studio, service, add_client(s, studio), day, NOW, time_to=time(15))
    entry = join_waitlist(s, studio, service, client, day, NOW, conversation_id=conv.id)
    last = join_waitlist(s, studio, service, add_client(s, studio), day, NOW)
    now = NOW + timedelta(minutes=15)
    monkeypatch.setattr(workers, "utcnow", lambda: now)
    gw.pay("pay-0001")
    services = SimpleNamespace(
        factory=factory, gateway=lambda _: gw, settings=SimpleNamespace(reminder_hours=24)
    )
    assert await workers.tick(services) == {
        "expired": 1,
        "late_payment": 1,
    }
    with factory() as check:
        assert check.get(Booking, a.id).status is BookingStatus.EXPIRED
        assert check.get(WaitlistEntry, early.id).status.value == "waiting"
        assert check.get(WaitlistEntry, last.id).status.value == "waiting"
        offered = check.get(WaitlistEntry, entry.id)
        assert offered.status.value == "offered"
        b = check.get(Booking, offered.offered_booking_id)
        assert b.client_id == client.id and b.start_at == a.start_at
        assert offered.offered_until == b.hold_expires_at == to_db(now + timedelta(minutes=15))
        c = check.get(Conversation, conv.id)
        assert c.booking_id == b.id
        assert "Освободилось окно" in c.messages[-1]["content"] and "12:30" in c.messages[-1]["content"]
        assert check.scalars(select(PaymentRecord)).one().booking_id == a.id
        assert check.scalars(select(OwnerTask)).one().kind is OwnerTaskKind.LATE_PAYMENT
        assert (
            check.scalars(
                select(Booking).where(
                    Booking.status.in_((BookingStatus.HOLD, BookingStatus.PAID)),
                    Booking.start_at < a.end_at,
                    Booking.end_at > a.start_at,
                )
            )
            .one()
            .id
            == b.id
        )
        await get_or_create_link(check, gw, b, now)
        gw.pay("pay-0002")
    services = SimpleNamespace(
        factory=factory, gateway=lambda _: gw, settings=SimpleNamespace(reminder_hours=24)
    )
    assert await workers.tick(services) == {"paid": 1}
    with factory() as check:
        assert check.get(WaitlistEntry, entry.id).status.value == "booked"


def test_cancel_offers_to_next_client_and_expires_previous_offer(s, studio) -> None:
    a = book(s, studio)
    client = add_client(s, studio)
    entry = join_waitlist(s, studio, a.service, client, date(2026, 12, 6), NOW)
    last = join_waitlist(s, studio, a.service, add_client(s, studio), date(2026, 12, 6), NOW)
    cancel_hold(s, a, NOW)
    assert entry.status.value == "offered"
    b = s.get(Booking, entry.offered_booking_id)
    assert b.client_id == client.id and b.start_at == to_db(at(14))
    cancel_hold(s, b, NOW)
    assert entry.status.value == "expired" and last.status.value == "offered"


def test_expiry_and_racing_hold_leave_only_queue_booking(factory, s, studio) -> None:
    a = book(s, studio)
    entry = join_waitlist(s, studio, a.service, add_client(s, studio), date(2026, 12, 6), NOW)
    outsider = add_client(s, studio)
    s.commit()
    now = NOW + timedelta(minutes=15)
    tenant_id, service_id, outsider_id = studio.id, a.service_id, outsider.id
    start, end = a.start_at, a.end_at
    barrier = Barrier(2, timeout=5)

    def expire():
        with factory() as worker:
            barrier.wait()
            expire_and_offer(worker, now)

    def race():
        with factory() as worker:
            barrier.wait()
            try:
                hold_slot(
                    worker,
                    tenant=worker.get(Tenant, tenant_id),
                    service=worker.get(Service, service_id),
                    client=worker.get(Client, outsider_id),
                    start=at(14),
                    channel=Channel.AGENT,
                    now=now,
                )
            except BookingError as e:
                return e.code
            return "ok"

    with ThreadPoolExecutor(2) as pool:
        releasing = pool.submit(expire)
        racing = pool.submit(race)
        assert racing.result(timeout=10) == "slot_taken"
        releasing.result(timeout=10)
    with factory() as check:
        offered = check.get(WaitlistEntry, entry.id)
        active = check.scalars(
            select(Booking).where(
                Booking.staff_id == a.staff_id,
                Booking.status.in_((BookingStatus.HOLD, BookingStatus.PAID)),
                Booking.start_at < end,
                Booking.end_at > start,
            )
        ).one()
        assert active.id == offered.offered_booking_id


def test_interval_shorter_than_service_is_rejected(s, studio) -> None:
    # Двухчасовой визит не поместится в 30 минут: такая заявка никогда бы не сработала.
    service = s.scalars(select(Service).where(Service.duration_min >= 90)).first()
    client = add_client(s, studio)
    day = NOW.date() + timedelta(days=2)
    try:
        join_waitlist(s, studio, service, client, day, NOW, time_from=time(13), time_to=time(13, 30))
    except BookingError as e:
        assert e.code == "invalid_time_range" and str(service.duration_min) in e.message
    else:
        raise AssertionError("интервал короче услуги принят")
    entry = join_waitlist(s, studio, service, client, day, NOW, time_from=time(13), time_to=time(18))
    assert entry.time_to == time(18)

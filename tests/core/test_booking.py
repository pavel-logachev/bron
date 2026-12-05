import threading
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from bron.core.booking import (
    Booking,
    BookingError,
    BookingStatus,
    Channel,
    available_slots,
    cancel_hold,
    expire_holds,
    hold_slot,
    mark_paid,
)
from bron.core.models import Client, Service, Tenant, TimeOff
from bron.core.slots import to_utc
from bron.core.timeutil import to_db
from tests.conftest import add_client

TZ = "Europe/Moscow"
NOW = to_utc(datetime(2026, 12, 5, 12, 0), TZ)  # суббота


def at(h: int, m: int = 0, day: int = 6) -> datetime:
    return to_utc(datetime(2026, 12, day, h, m), TZ)


def svc(t: Tenant, name: str) -> Service:
    return next(x for x in t.services if x.name == name)


def test_hold_sets_prepay_from_catalog_and_expiry(s, studio) -> None:
    b = hold_slot(
        s,
        tenant=studio,
        service=svc(studio, "2D"),
        client=add_client(s, studio),
        start=at(14),
        channel=Channel.CHAT,
        now=NOW,
    )
    assert b.status is BookingStatus.HOLD
    assert b.prepay_kop == 105_000 and b.price_kop == 350_000
    assert b.hold_expires_at == to_db(NOW + timedelta(minutes=15))
    assert len(b.access_key) >= 24


def test_second_hold_on_same_slot_is_refused_with_alternatives(s, studio) -> None:
    hold_slot(
        s,
        tenant=studio,
        service=svc(studio, "2D"),
        client=add_client(s, studio),
        start=at(14),
        channel=Channel.CHAT,
        now=NOW,
    )
    with pytest.raises(BookingError) as e:
        hold_slot(
            s,
            tenant=studio,
            service=svc(studio, "2D"),
            client=add_client(s, studio, "Б", "79000000002"),
            start=at(14),
            channel=Channel.AGENT,
            now=NOW,
        )
    assert e.value.code == "slot_taken"
    assert e.value.until == "12:15" and e.value.message == "Это окно занято до 12:15"
    assert e.value.alternatives == [at(11, 30), at(16, 30), at(11)]


def test_overlap_of_different_length_is_refused(s, studio) -> None:
    hold_slot(
        s,
        tenant=studio,
        service=svc(studio, "Уголки"),
        client=add_client(s, studio),
        start=at(15),
        channel=Channel.CHAT,
        now=NOW,
    )
    with pytest.raises(BookingError):  # 2D 13:30–15:30 пересекает уголки 15:00–16:00
        hold_slot(
            s,
            tenant=studio,
            service=svc(studio, "2D"),
            client=add_client(s, studio, "Б", "79000000002"),
            start=at(13, 30),
            channel=Channel.CHAT,
            now=NOW,
        )


def test_hold_over_time_off_is_refused(s, studio) -> None:
    s.add(
        TimeOff(
            tenant_id=studio.id,
            staff_id=studio.staff[0].id,
            start_at=to_db(at(12)),
            end_at=to_db(at(15)),
            reason="занята",
        )
    )
    s.flush()
    with pytest.raises(BookingError):
        hold_slot(
            s,
            tenant=studio,
            service=svc(studio, "Классика"),
            client=add_client(s, studio),
            start=at(13),
            channel=Channel.CHAT,
            now=NOW,
        )


def test_slot_shown_earlier_but_taken_now_is_refused(s, studio) -> None:
    shown = available_slots(s, studio, svc(studio, "2D"), at(0).date(), at(0).date() + timedelta(days=1), NOW)
    first = shown[0].start
    hold_slot(
        s,
        tenant=studio,
        service=svc(studio, "2D"),
        client=add_client(s, studio),
        start=first,
        channel=Channel.AGENT,
        now=NOW,
    )
    with pytest.raises(BookingError):
        hold_slot(
            s,
            tenant=studio,
            service=svc(studio, "2D"),
            client=add_client(s, studio, "Б", "79000000002"),
            start=first,
            channel=Channel.CHAT,
            now=NOW,
        )


def test_off_grid_and_outside_hours_are_refused(s, studio) -> None:
    for start in (at(14, 10), at(19), at(9)):
        with pytest.raises(BookingError):
            hold_slot(
                s,
                tenant=studio,
                service=svc(studio, "2D"),
                client=add_client(s, studio),
                start=start,
                channel=Channel.CHAT,
                now=NOW,
            )


def test_contact_required_for_receipt(s, studio) -> None:
    with pytest.raises(BookingError) as e:
        hold_slot(
            s,
            tenant=studio,
            service=svc(studio, "2D"),
            client=add_client(s, studio, phone=None),
            start=at(14),
            channel=Channel.CHAT,
            now=NOW,
        )
    assert e.value.code == "contact_required"


def test_expire_frees_slot(s, studio) -> None:
    b = hold_slot(
        s,
        tenant=studio,
        service=svc(studio, "2D"),
        client=add_client(s, studio),
        start=at(14),
        channel=Channel.CHAT,
        now=NOW,
    )
    assert expire_holds(s, NOW + timedelta(minutes=14)) == []
    assert expire_holds(s, NOW + timedelta(minutes=15)) == [b]
    assert b.status is BookingStatus.EXPIRED
    again = hold_slot(
        s,
        tenant=studio,
        service=svc(studio, "2D"),
        client=add_client(s, studio, "Б", "79000000002"),
        start=at(14),
        channel=Channel.AGENT,
        now=NOW + timedelta(minutes=16),
    )
    assert again.status is BookingStatus.HOLD


def test_late_payment_restores_only_if_slot_free(s, studio) -> None:
    a = hold_slot(
        s,
        tenant=studio,
        service=svc(studio, "2D"),
        client=add_client(s, studio),
        start=at(14),
        channel=Channel.CHAT,
        now=NOW,
    )
    expire_holds(s, NOW + timedelta(minutes=20))
    assert mark_paid(s, a, NOW + timedelta(minutes=21)) is True
    assert a.status is BookingStatus.PAID

    c = hold_slot(
        s,
        tenant=studio,
        service=svc(studio, "2D"),
        client=add_client(s, studio, "В", "79000000003"),
        start=at(17),
        channel=Channel.CHAT,
        now=NOW,
    )
    expire_holds(s, NOW + timedelta(minutes=20))
    hold_slot(
        s,
        tenant=studio,
        service=svc(studio, "2D"),
        client=add_client(s, studio, "Г", "79000000004"),
        start=at(17),
        channel=Channel.AGENT,
        now=NOW + timedelta(minutes=21),
    )
    assert mark_paid(s, c, NOW + timedelta(minutes=22)) is False
    assert c.status is BookingStatus.EXPIRED


def test_cancel_hold_and_paid(s, studio) -> None:
    b = hold_slot(
        s,
        tenant=studio,
        service=svc(studio, "2D"),
        client=add_client(s, studio),
        start=at(14),
        channel=Channel.CHAT,
        now=NOW,
    )
    cancel_hold(s, b, NOW)
    assert b.status is BookingStatus.CANCELLED
    p = hold_slot(
        s,
        tenant=studio,
        service=svc(studio, "2D"),
        client=add_client(s, studio, "Б", "79000000002"),
        start=at(14),
        channel=Channel.CHAT,
        now=NOW,
    )
    mark_paid(s, p, NOW)
    cancel_hold(s, p, NOW)
    assert p.status is BookingStatus.CANCEL_REQUESTED
    with pytest.raises(BookingError):
        cancel_hold(s, p, NOW)


def test_parallel_holds_create_exactly_one_booking(factory, studio) -> None:
    with factory() as s0:
        t = s0.get(Tenant, studio.id)
        ids = [add_client(s0, t, f"К{i}", f"7900000010{i}").id for i in range(8)]
        s0.commit()
    results: list[str] = []

    def worker(client_id: int) -> None:
        with factory() as s1:
            t = s1.get(Tenant, studio.id)
            try:
                hold_slot(
                    s1,
                    tenant=t,
                    service=svc(t, "2D"),
                    client=s1.get(Client, client_id),
                    start=at(14),
                    channel=Channel.AGENT,
                    now=NOW,
                )
                s1.commit()
                results.append("ok")
            except BookingError:
                results.append("taken")

    threads = [threading.Thread(target=worker, args=(i,)) for i in ids]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert results.count("ok") == 1
    with factory() as s2:
        assert len(s2.scalars(select(Booking)).all()) == 1

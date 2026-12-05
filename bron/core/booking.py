"""Брони: модель и правила (SPEC §4, I1)."""

from __future__ import annotations

import enum
import secrets
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import CheckConstraint, ForeignKey, String, select
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship

from bron.core.models import Client, Service, Staff, Tenant, TimeOff
from bron.core.pricing import prepay_amount
from bron.core.slots import DayHours, Interval, SlotRules, free_slots, is_free
from bron.core.timeutil import from_db, to_db
from bron.db import Base


class BookingStatus(enum.StrEnum):
    HOLD = "hold"  # окно держится до hold_expires_at, ждем предоплату
    PAID = "paid"  # предоплата подтверждена ЮKassa
    EXPIRED = "expired"  # срок брони вышел без оплаты
    CANCELLED = "cancelled"  # отменена до оплаты
    CANCEL_REQUESTED = "cancel_requested"  # оплаченная бронь, клиент просит отмену
    REFUNDED = "refunded"  # владелец вернул предоплату
    DONE = "done"  # визит состоялся


ACTIVE = (BookingStatus.HOLD, BookingStatus.PAID, BookingStatus.CANCEL_REQUESTED)


class Channel(enum.StrEnum):
    CHAT = "chat"
    TELEGRAM = "telegram"
    AGENT = "agent"
    OWNER = "owner"


class Booking(Base):
    __tablename__ = "bookings"
    __table_args__ = (
        CheckConstraint("start_at < end_at", name="booking_order"),
        CheckConstraint("prepay_kop > 0", name="booking_prepay_positive"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"), index=True)
    service_id: Mapped[int] = mapped_column(ForeignKey("services.id"))
    staff_id: Mapped[int] = mapped_column(ForeignKey("staff.id"), index=True)
    start_at: Mapped[datetime]
    end_at: Mapped[datetime]
    channel: Mapped[Channel]
    price_kop: Mapped[int]
    prepay_kop: Mapped[int]
    status: Mapped[BookingStatus] = mapped_column(default=BookingStatus.HOLD, index=True)
    hold_expires_at: Mapped[datetime | None]
    access_key: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]

    client: Mapped[Client] = relationship()
    service: Mapped[Service] = relationship()
    staff: Mapped[Staff] = relationship()

    @property
    def interval(self) -> Interval:
        return Interval(from_db(self.start_at), from_db(self.end_at))


class BookingError(Exception):
    """Отказ по правилам. Текст понятен человеку, модель пересказывает его клиенту."""

    def __init__(
        self, code: str, message: str, alternatives: list[datetime] | None = None, *, until: str | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.alternatives = alternatives or []
        self.until = until


# Приложение работает одним процессом. Блокировка держится от проверки окна до
# фиксации транзакции, поэтому две брони на одно время не появятся (I1).
# Функции, которые занимают время мастера, сами делают commit внутри блокировки.
_booking_lock = threading.RLock()


def rules_of(tenant: Tenant) -> SlotRules:
    return SlotRules(
        timezone=tenant.timezone,
        buffer_minutes=tenant.buffer_minutes,
        min_lead_minutes=tenant.min_lead_minutes,
        horizon_days=tenant.horizon_days,
        step_minutes=tenant.slot_step_minutes,
    )


def busy_intervals(
    s: Session,
    staff_id: int,
    start: datetime,
    end: datetime,
    exclude_booking: int | None = None,
    *,
    ignore_holds: bool = False,
) -> list[Interval]:
    """Занятое время мастера: активные брони и TimeOff, пересекающие [start, end)."""
    q = select(Booking).where(
        Booking.staff_id == staff_id,
        Booking.status.in_(ACTIVE[1:] if ignore_holds else ACTIVE),
        Booking.start_at < to_db(end),
        Booking.end_at > to_db(start),
    )
    if exclude_booking is not None:
        q = q.where(Booking.id != exclude_booking)
    result = [b.interval for b in s.scalars(q)]
    offs = s.scalars(
        select(TimeOff).where(
            TimeOff.staff_id == staff_id, TimeOff.start_at < to_db(end), TimeOff.end_at > to_db(start)
        )
    )
    result += [Interval(from_db(t.start_at), from_db(t.end_at)) for t in offs]
    return result


def staff_for(tenant: Tenant, service: Service) -> list[Staff]:
    return [m for m in tenant.staff if m.active and m.does(service.id)]


@dataclass(frozen=True)
class Slot:
    start: datetime  # UTC
    staff_id: int
    staff_name: str


def available_slots(
    s: Session,
    tenant: Tenant,
    service: Service,
    date_from: date,
    date_to: date,
    now: datetime,
    *,
    exclude_booking: int | None = None,
    duration_min: int | None = None,
    ignore_holds: bool = False,
) -> list[Slot]:
    """Свободные окна на услугу по всем мастерам, по возрастанию времени."""
    tz = ZoneInfo(tenant.timezone)
    window_start = datetime.combine(date_from, datetime.min.time(), tzinfo=tz) - timedelta(days=1)
    window_end = datetime.combine(date_to, datetime.max.time(), tzinfo=tz) + timedelta(days=1)
    out: list[Slot] = []
    for master in staff_for(tenant, service):
        hours = [DayHours(h.weekday, h.start, h.end) for h in master.hours]
        busy = busy_intervals(
            s, master.id, window_start, window_end, exclude_booking, ignore_holds=ignore_holds
        )
        for start in free_slots(
            hours=hours,
            busy=busy,
            duration_minutes=duration_min if duration_min is not None else service.duration_min,
            rules=rules_of(tenant),
            now=now,
            date_from=date_from,
            date_to=date_to,
        ):
            out.append(Slot(start, master.id, master.name))
    out.sort(key=lambda x: (x.start, x.staff_id))
    return out


def slot_busy_info(
    s: Session,
    tenant: Tenant,
    service: Service,
    start: datetime,
    now: datetime,
    *,
    staff_id: int | None = None,
    exclude_booking: int | None = None,
    duration_min: int | None = None,
) -> BookingError:
    """Детали отказа: срок в местном HH:MM, до трех ближайших начал в UTC."""
    tz = ZoneInfo(tenant.timezone)
    day = start.astimezone(tz).date()
    start = from_db(to_db(start))
    today = now.astimezone(tz).date()
    horizon = (now + timedelta(days=tenant.horizon_days)).astimezone(tz).date()
    window_first = max(today.toordinal(), day.toordinal() - 7)
    window_last = min(horizon.toordinal(), day.toordinal() + 7)
    options = set()
    if window_first <= window_last:
        options = {
            slot.start
            for slot in available_slots(
                s,
                tenant,
                service,
                date.fromordinal(window_first),
                date.fromordinal(window_last),
                now,
                exclude_booking=exclude_booking,
                duration_min=duration_min,
            )
            if (staff_id is None or slot.staff_id == staff_id) and slot.start != start
        }
    alternatives = sorted(options, key=lambda dt: (abs(dt - start), dt))[:3]
    deadlines = []
    if today <= day <= horizon:
        buffer = timedelta(minutes=tenant.buffer_minutes)
        duration = timedelta(minutes=duration_min if duration_min is not None else service.duration_min)
        for slot in available_slots(
            s,
            tenant,
            service,
            day,
            day,
            now,
            exclude_booking=exclude_booking,
            duration_min=duration_min,
            ignore_holds=True,
        ):
            if slot.start != start or (staff_id is not None and slot.staff_id != staff_id):
                continue
            q = select(Booking.hold_expires_at).where(
                Booking.staff_id == slot.staff_id,
                Booking.status == BookingStatus.HOLD,
                Booking.start_at < to_db(start + duration + buffer),
                Booking.end_at > to_db(start - buffer),
            )
            if exclude_booking is not None:
                q = q.where(Booking.id != exclude_booking)
            holds = list(s.scalars(q))
            if holds and all(deadline and deadline > to_db(now) for deadline in holds):
                deadlines.append(max(holds))
    until = from_db(min(deadlines)).astimezone(tz).strftime("%H:%M") if deadlines else None
    message = f"Это окно занято до {until}" if until else "Это окно уже занято или недоступно"
    return BookingError("slot_taken", message, alternatives, until=until)


def _create_hold(
    s: Session,
    tenant: Tenant,
    service: Service,
    client: Client,
    start: datetime,
    channel: Channel,
    now: datetime,
    *,
    staff_id: int,
) -> Booking:
    """Общее создание hold после проверки окна под блокировкой."""
    booking = Booking(
        tenant_id=tenant.id,
        client_id=client.id,
        service_id=service.id,
        staff_id=staff_id,
        start_at=to_db(start),
        end_at=to_db(start + timedelta(minutes=service.duration_min)),
        channel=channel,
        price_kop=service.price_kop,
        prepay_kop=prepay_amount(service.price_kop, service.prepay_kind, service.prepay_value),
        status=BookingStatus.HOLD,
        hold_expires_at=to_db(now + timedelta(minutes=tenant.hold_minutes)),
        access_key=secrets.token_urlsafe(24),
        created_at=to_db(now),
        updated_at=to_db(now),
    )
    s.add(booking)
    return booking


def hold_slot(
    s: Session,
    *,
    tenant: Tenant,
    service: Service,
    client: Client,
    start: datetime,
    channel: Channel,
    now: datetime,
    staff_id: int | None = None,
    commit: bool = True,
) -> Booking:
    """Ставит временную бронь после повторной проверки окна (I1).

    При commit=False вызывающий код держит _booking_lock до фиксации транзакции.
    """
    if service.tenant_id != tenant.id or client.tenant_id != tenant.id:
        raise BookingError("wrong_tenant", "Услуга или клиент относятся к другому бизнесу")
    if not service.active:
        raise BookingError("service_inactive", "Эта услуга сейчас не записывается")
    if not (client.phone or client.email):
        raise BookingError("contact_required", "Для чека нужен телефон или email клиента")
    day = start.astimezone(ZoneInfo(tenant.timezone)).date()
    with _booking_lock:
        slots = available_slots(s, tenant, service, day, day, now)
        for slot in slots:
            if slot.start == start and (staff_id is None or slot.staff_id == staff_id):
                booking = _create_hold(
                    s, tenant, service, client, start, channel, now, staff_id=slot.staff_id
                )
                if commit:
                    s.commit()
                else:
                    s.flush()
                return booking
        raise slot_busy_info(s, tenant, service, start, now, staff_id=staff_id)


def _set(b: Booking, status: BookingStatus, now: datetime) -> None:
    b.status = status
    b.updated_at = to_db(now)


def expire_holds(s: Session, now: datetime) -> list[Booking]:
    """Снимает брони, срок которых вышел без оплаты. Возвращает снятые брони."""
    from bron.core.waitlist import WaitlistStatus, _finish_offer

    expired = list(
        s.scalars(
            select(Booking)
            .where(Booking.status == BookingStatus.HOLD, Booking.hold_expires_at <= to_db(now))
            .execution_options(populate_existing=True)
            .order_by(Booking.hold_expires_at, Booking.id)
        )
    )
    for b in expired:
        _set(b, BookingStatus.EXPIRED, now)
        _finish_offer(s, b.id, WaitlistStatus.EXPIRED)
    s.flush()
    return expired


def cancel_hold(
    s: Session, booking: Booking, now: datetime, *, unpaid_only: bool = False, commit: bool = True
) -> Booking:
    """Атомарно снимает hold и передает окно очереди.

    При commit=False вызывающий код обязан держать _booking_lock до фиксации транзакции.
    unpaid_only запрещает перевод оплаченной брони в запрос на отмену.
    """
    from bron.core.waitlist import WaitlistStatus, _finish_offer, _offer_after_release

    with _booking_lock:
        s.refresh(booking)
        if booking.status is BookingStatus.HOLD:
            _set(booking, BookingStatus.CANCELLED, now)
            _finish_offer(s, booking.id, WaitlistStatus.EXPIRED)
            _offer_after_release(s, booking, now)
            if commit:
                s.commit()
        elif booking.status is BookingStatus.PAID and not unpaid_only:
            _set(booking, BookingStatus.CANCEL_REQUESTED, now)
            s.flush()
        else:
            raise BookingError("not_cancellable", "Эту бронь уже нельзя отменить")
    return booking


def reschedule(s: Session, booking: Booking, new_start: datetime, now: datetime) -> Booking:
    """Переносит бронь на то же обслуживание: номер, платеж и срок hold неизменны."""
    from bron.core.waitlist import _offer_after_release

    with _booking_lock:
        s.refresh(booking)
        if booking.status not in (BookingStatus.HOLD, BookingStatus.PAID) or (
            booking.status is BookingStatus.HOLD
            and (booking.hold_expires_at is None or booking.hold_expires_at <= to_db(now))
        ):
            raise BookingError("not_reschedulable", "Перенести можно только действующую бронь")
        new_start = from_db(to_db(new_start))
        if new_start <= now:
            raise BookingError("past_start", "Нельзя перенести бронь на прошедшее время")
        tenant = s.get(Tenant, booking.tenant_id)
        if tenant is None:
            raise BookingError("wrong_tenant", "Бизнес брони не найден")
        previous = booking.interval
        if new_start == previous.start:
            return booking
        duration = previous.end - previous.start
        duration_min = duration // timedelta(minutes=1)
        day = new_start.astimezone(ZoneInfo(tenant.timezone)).date()
        slots = available_slots(
            s, tenant, booking.service, day, day, now, exclude_booking=booking.id, duration_min=duration_min
        )
        if not any(slot.start == new_start and slot.staff_id == booking.staff_id for slot in slots):
            raise slot_busy_info(
                s,
                tenant,
                booking.service,
                new_start,
                now,
                staff_id=booking.staff_id,
                exclude_booking=booking.id,
                duration_min=duration_min,
            )
        booking.start_at = to_db(new_start)
        booking.end_at = to_db(new_start + duration)
        booking.updated_at = to_db(now)
        _offer_after_release(s, booking, now, previous=previous)
        s.commit()
        return booking


def mark_paid(s: Session, booking: Booking, now: datetime) -> bool:
    """Переводит бронь в paid по подтвержденной оплате (I7).

    Истекшая бронь восстанавливается, только если окно все еще свободно. Возвращает
    False, если окно уже занято – тогда решение за владельцем.
    """
    from bron.core.waitlist import WaitlistStatus, _finish_offer

    with _booking_lock:
        s.refresh(booking)
        if booking.status in (BookingStatus.PAID, BookingStatus.CANCEL_REQUESTED, BookingStatus.DONE):
            return True
        if booking.status is not BookingStatus.HOLD:
            tenant = s.get(Tenant, booking.tenant_id)
            if tenant is None:
                raise BookingError("wrong_tenant", "Бизнес брони не найден")
            buffer = timedelta(minutes=tenant.buffer_minutes)
            interval = booking.interval
            busy = busy_intervals(
                s,
                booking.staff_id,
                interval.start - buffer,
                interval.end + buffer,
                exclude_booking=booking.id,
            )
            if not is_free(interval, busy, buffer):
                return False
        _set(booking, BookingStatus.PAID, now)
        booking.hold_expires_at = None
        _finish_offer(s, booking.id, WaitlistStatus.BOOKED)
        s.commit()
        return True

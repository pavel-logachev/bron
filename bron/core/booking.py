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

    def __init__(self, code: str, message: str, alternatives: list[datetime] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.alternatives = alternatives or []


# Приложение работает одним процессом. Блокировка держится от проверки окна до
# фиксации транзакции, поэтому две брони на одно время не появятся (I1).
# Функции, которые занимают время мастера, сами делают commit внутри блокировки.
_booking_lock = threading.Lock()


def rules_of(tenant: Tenant) -> SlotRules:
    return SlotRules(
        timezone=tenant.timezone,
        buffer_minutes=tenant.buffer_minutes,
        min_lead_minutes=tenant.min_lead_minutes,
        horizon_days=tenant.horizon_days,
        step_minutes=tenant.slot_step_minutes,
    )


def busy_intervals(
    s: Session, staff_id: int, start: datetime, end: datetime, exclude_booking: int | None = None
) -> list[Interval]:
    """Занятое время мастера: активные брони и TimeOff, пересекающие [start, end)."""
    q = select(Booking).where(
        Booking.staff_id == staff_id,
        Booking.status.in_(ACTIVE),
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
    s: Session, tenant: Tenant, service: Service, date_from: date, date_to: date, now: datetime
) -> list[Slot]:
    """Свободные окна на услугу по всем мастерам, по возрастанию времени."""
    tz = ZoneInfo(tenant.timezone)
    window_start = datetime.combine(date_from, datetime.min.time(), tzinfo=tz) - timedelta(days=1)
    window_end = datetime.combine(date_to, datetime.max.time(), tzinfo=tz) + timedelta(days=1)
    out: list[Slot] = []
    for master in staff_for(tenant, service):
        hours = [DayHours(h.weekday, h.start, h.end) for h in master.hours]
        busy = busy_intervals(s, master.id, window_start, window_end)
        for start in free_slots(
            hours=hours,
            busy=busy,
            duration_minutes=service.duration_min,
            rules=rules_of(tenant),
            now=now,
            date_from=date_from,
            date_to=date_to,
        ):
            out.append(Slot(start, master.id, master.name))
    out.sort(key=lambda x: (x.start, x.staff_id))
    return out


def _slot_allowed(
    s: Session, tenant: Tenant, service: Service, master: Staff, start: datetime, now: datetime
) -> bool:
    local_day = start.astimezone(ZoneInfo(tenant.timezone)).date()
    return any(
        x.start == start and x.staff_id == master.id
        for x in available_slots(s, tenant, service, local_day, local_day, now)
    )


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
) -> Booking:
    """Ставит временную бронь и фиксирует транзакцию.

    Окно перепроверяется под блокировкой, показанный ранее список окон не используется (I1).
    """
    if service.tenant_id != tenant.id or client.tenant_id != tenant.id:
        raise BookingError("wrong_tenant", "Услуга или клиент относятся к другому бизнесу")
    if not service.active:
        raise BookingError("service_inactive", "Эта услуга сейчас не записывается")
    if not (client.phone or client.email):
        raise BookingError("contact_required", "Для чека нужен телефон или email клиента")
    masters = staff_for(tenant, service)
    if staff_id is not None:
        masters = [m for m in masters if m.id == staff_id]
    with _booking_lock:
        for master in masters:
            if _slot_allowed(s, tenant, service, master, start, now):
                booking = Booking(
                    tenant_id=tenant.id,
                    client_id=client.id,
                    service_id=service.id,
                    staff_id=master.id,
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
                s.commit()
                return booking
        local_day = start.astimezone(ZoneInfo(tenant.timezone)).date()
        alternatives = [x.start for x in available_slots(s, tenant, service, local_day, local_day, now)]
        if not alternatives:
            alternatives = [
                x.start
                for x in available_slots(s, tenant, service, local_day, local_day + timedelta(days=7), now)
            ]
        raise BookingError("slot_taken", "Это окно уже занято или недоступно", alternatives[:5])


def _set(b: Booking, status: BookingStatus, now: datetime) -> None:
    b.status = status
    b.updated_at = to_db(now)


def expire_holds(s: Session, now: datetime) -> list[Booking]:
    """Снимает брони, срок которых вышел без оплаты. Возвращает снятые брони."""
    expired = list(
        s.scalars(
            select(Booking).where(Booking.status == BookingStatus.HOLD, Booking.hold_expires_at <= to_db(now))
        )
    )
    for b in expired:
        _set(b, BookingStatus.EXPIRED, now)
    s.flush()
    return expired


def cancel_hold(s: Session, booking: Booking, now: datetime) -> Booking:
    if booking.status is BookingStatus.HOLD:
        _set(booking, BookingStatus.CANCELLED, now)
    elif booking.status is BookingStatus.PAID:
        _set(booking, BookingStatus.CANCEL_REQUESTED, now)
    else:
        raise BookingError("not_cancellable", "Эту бронь уже нельзя отменить")
    s.flush()
    return booking


def mark_paid(s: Session, booking: Booking, now: datetime) -> bool:
    """Переводит бронь в paid по подтвержденной оплате (I7).

    Истекшая бронь восстанавливается, только если окно все еще свободно. Возвращает
    False, если окно уже занято – тогда решение за владельцем.
    """
    if booking.status in (BookingStatus.PAID, BookingStatus.CANCEL_REQUESTED, BookingStatus.DONE):
        return True
    if booking.status is BookingStatus.HOLD:
        _set(booking, BookingStatus.PAID, now)
        booking.hold_expires_at = None
        s.commit()
        return True
    with _booking_lock:
        busy = busy_intervals(
            s, booking.staff_id, booking.interval.start, booking.interval.end, exclude_booking=booking.id
        )
        tenant = s.get(Tenant, booking.tenant_id)
        if tenant is None:
            raise BookingError("wrong_tenant", "Бизнес брони не найден")
        if is_free(booking.interval, busy, timedelta(minutes=tenant.buffer_minutes)):
            _set(booking, BookingStatus.PAID, now)
            booking.hold_expires_at = None
            s.commit()
            return True
    return False

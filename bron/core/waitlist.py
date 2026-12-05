"""Очередь на окно: заявка, предложение с временной бронью, исход предложения."""

from __future__ import annotations

import enum
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import ForeignKey, Index, UniqueConstraint, select, update
from sqlalchemy.orm import Mapped, Session, mapped_column

from bron.core.booking import (
    Booking,
    BookingError,
    Channel,
    _booking_lock,
    _create_hold,
    available_slots,
    expire_holds,
)
from bron.core.journal import Conversation
from bron.core.models import Client, Service, Tenant
from bron.core.slots import Interval
from bron.core.timeutil import to_db
from bron.db import Base


class WaitlistStatus(enum.StrEnum):
    WAITING = "waiting"
    OFFERED = "offered"
    BOOKED = "booked"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class WaitlistEntry(Base):
    __tablename__ = "waitlist_entries"
    __table_args__ = (
        UniqueConstraint("tenant_id", "service_id", "client_id", "date", name="waitlist_client_day_unique"),
        Index("waitlist_fifo", "tenant_id", "service_id", "date", "status", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    service_id: Mapped[int] = mapped_column(ForeignKey("services.id"))
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"))
    date: Mapped[date]
    time_from: Mapped[time | None]
    time_to: Mapped[time | None]
    status: Mapped[WaitlistStatus] = mapped_column(default=WaitlistStatus.WAITING)
    offered_booking_id: Mapped[int | None] = mapped_column(ForeignKey("bookings.id"), index=True)
    conversation_id: Mapped[int | None] = mapped_column(ForeignKey("conversations.id", ondelete="SET NULL"))
    created_at: Mapped[datetime]
    offered_until: Mapped[datetime | None]


def join_waitlist(
    s: Session,
    tenant: Tenant,
    service: Service,
    client: Client,
    date: date,
    now: datetime,
    *,
    time_from: time | None = None,
    time_to: time | None = None,
    conversation_id: int | None = None,
    require_new: bool = False,
    commit: bool = True,
) -> WaitlistEntry:
    """Сохраняет заявку на местную дату; по умолчанию повтор возвращает ту же запись.

    При commit=False вызывающий код держит _booking_lock до фиксации транзакции.
    """
    if service.tenant_id != tenant.id or client.tenant_id != tenant.id:
        raise BookingError("wrong_tenant", "Услуга или клиент относятся к другому бизнесу")
    if not service.active:
        raise BookingError("service_inactive", "Эта услуга сейчас не записывается")
    if not (client.phone or client.email):
        raise BookingError("contact_required", "Для чека нужен телефон или email клиента")
    if date < now.astimezone(ZoneInfo(tenant.timezone)).date():
        raise BookingError("past_date", "Нельзя записаться в очередь на прошедшую дату")
    if (time_from and time_from.tzinfo) or (time_to and time_to.tzinfo):
        raise BookingError("invalid_time_range", "Укажите местное время без часового пояса")
    if time_from and time_to and time_from >= time_to:
        raise BookingError("invalid_time_range", "Конец интервала должен быть позже начала")
    if (
        time_from
        and time_to
        and datetime.combine(date, time_to) - datetime.combine(date, time_from)
        < timedelta(minutes=service.duration_min)
    ):
        # Визит должен целиком поместиться в интервал, иначе заявка никогда не сработает.
        raise BookingError(
            "invalid_time_range",
            f"Интервал короче услуги ({service.duration_min} мин): визит должен поместиться в него целиком",
        )
    with _booking_lock:
        if conversation_id is not None:
            conv = s.get(Conversation, conversation_id)
            if conv is None or conv.tenant_id != tenant.id or conv.client_id != client.id:
                raise BookingError("wrong_conversation", "Диалог не принадлежит клиенту этого бизнеса")
        entry = s.scalars(
            select(WaitlistEntry).where(
                WaitlistEntry.tenant_id == tenant.id,
                WaitlistEntry.service_id == service.id,
                WaitlistEntry.client_id == client.id,
                WaitlistEntry.date == date,
            )
        ).first()
        if entry is None:
            entry = WaitlistEntry(
                tenant_id=tenant.id,
                service_id=service.id,
                client_id=client.id,
                date=date,
                time_from=time_from,
                time_to=time_to,
                conversation_id=conversation_id,
                created_at=to_db(now),
            )
            s.add(entry)
        elif require_new:
            raise BookingError(
                "waitlist_exists", "Заявка уже есть. Используйте сохраненные waitlist_id и waitlist_key."
            )
        if commit:
            s.commit()
        else:
            s.flush()
        return entry


def _notify_offer(conv: Conversation, booking: Booking, text: str, now: datetime) -> None:
    conv.booking_id = booking.id
    conv.messages = [*(conv.messages or []), {"role": "assistant", "content": text, "event": "waitlist"}]
    conv.updated_at = to_db(now)


def _offer_freed_slot(
    s: Session,
    tenant: Tenant,
    service: Service,
    start: datetime,
    now: datetime,
    *,
    staff_id: int | None = None,
    freed_until: datetime | None = None,
) -> WaitlistEntry | None:
    if service.tenant_id != tenant.id or not service.active:
        return None
    tz = ZoneInfo(tenant.timezone)
    day = start.astimezone(tz).date()
    duration = timedelta(minutes=service.duration_min)
    end = freed_until or start + duration
    slots = [
        slot
        for slot in available_slots(s, tenant, service, day, day, now)
        if start <= slot.start
        and slot.start + duration <= end
        and (staff_id is None or slot.staff_id == staff_id)
    ]
    if not slots:
        return None
    entries = s.scalars(
        select(WaitlistEntry)
        .where(
            WaitlistEntry.tenant_id == tenant.id,
            WaitlistEntry.service_id == service.id,
            WaitlistEntry.date == day,
            WaitlistEntry.status == WaitlistStatus.WAITING,
        )
        .order_by(WaitlistEntry.created_at, WaitlistEntry.id)
    )
    for entry in entries:
        client = s.get(Client, entry.client_id)
        if client is None or not (client.phone or client.email):
            continue
        conv = s.get(Conversation, entry.conversation_id) if entry.conversation_id else None
        if conv is not None and (conv.client_id != client.id or conv.tenant_id != tenant.id):
            conv = None
        for slot in slots:
            local = slot.start.astimezone(tz)
            if entry.time_from and local.time() < entry.time_from:
                continue
            if entry.time_to and (slot.start + duration).astimezone(tz) > datetime.combine(
                day, entry.time_to, tz
            ):
                continue
            booking = _create_hold(
                s,
                tenant,
                service,
                client,
                slot.start,
                Channel(conv.channel) if conv else Channel.AGENT,
                now,
                staff_id=slot.staff_id,
            )
            s.flush()
            entry.status = WaitlistStatus.OFFERED
            entry.offered_booking_id = booking.id
            entry.offered_until = booking.hold_expires_at
            if conv is not None:
                until = (now + timedelta(minutes=tenant.hold_minutes)).astimezone(tz)
                _notify_offer(
                    conv,
                    booking,
                    f"Освободилось окно: {service.name}, {local:%d.%m в %H:%M}. Держим до {until:%H:%M}. "
                    "Попросите ссылку на оплату в чате.",
                    now,
                )
            return entry
    return None


def offer_freed_slot(
    s: Session,
    tenant: Tenant,
    service: Service,
    start: datetime,
    now: datetime,
    *,
    staff_id: int | None = None,
    freed_until: datetime | None = None,
) -> WaitlistEntry | None:
    """Перепроверяет окно и фиксирует предложение вместе с бронью и сообщением."""
    with _booking_lock:
        entry = _offer_freed_slot(s, tenant, service, start, now, staff_id=staff_id, freed_until=freed_until)
        if entry is not None:
            s.commit()
        return entry


def _offer_after_release(
    s: Session, booking: Booking, now: datetime, *, previous: Interval | None = None
) -> None:
    tenant = s.get(Tenant, booking.tenant_id)
    if tenant is not None:
        interval = previous or booking.interval
        _offer_freed_slot(
            s,
            tenant,
            booking.service,
            interval.start,
            now,
            staff_id=booking.staff_id,
            freed_until=interval.end,
        )


def _finish_offer(s: Session, booking_id: int, status: WaitlistStatus) -> None:
    previous = (
        (WaitlistStatus.OFFERED, WaitlistStatus.EXPIRED)
        if status is WaitlistStatus.BOOKED
        else (WaitlistStatus.OFFERED,)
    )
    s.execute(
        update(WaitlistEntry)
        .where(WaitlistEntry.offered_booking_id == booking_id, WaitlistEntry.status.in_(previous))
        .values(status=status)
    )


def expire_and_offer(s: Session, now: datetime) -> list[Booking]:
    """Снимает истекшие брони и передает освободившиеся окна в одной транзакции."""
    with _booking_lock:
        expired = expire_holds(s, now)
        for booking in expired:
            _offer_after_release(s, booking, now)
        for tenant in s.scalars(select(Tenant)):
            today = now.astimezone(ZoneInfo(tenant.timezone)).date()
            s.execute(
                update(WaitlistEntry)
                .where(
                    WaitlistEntry.tenant_id == tenant.id,
                    WaitlistEntry.status == WaitlistStatus.WAITING,
                    WaitlistEntry.date < today,
                )
                .values(status=WaitlistStatus.EXPIRED)
            )
        s.commit()
        return expired

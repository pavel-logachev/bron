"""Однократные напоминания об оплаченном визите (S10)."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import ForeignKey, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from bron.core.booking import Booking, BookingStatus, _booking_lock
from bron.core.models import Tenant
from bron.core.payments import balance_due, notify_client, rub_text
from bron.core.timeutil import from_db, to_db
from bron.db import Base


class BookingReminder(Base):
    __tablename__ = "booking_reminders"

    booking_id: Mapped[int] = mapped_column(ForeignKey("bookings.id", ondelete="CASCADE"), primary_key=True)
    reminded_at: Mapped[datetime]


def send_due_reminders(s: Session, now: datetime, reminder_hours: float = 24) -> int:
    """Кладет напоминание в диалог и фиксирует отметку в той же транзакции."""
    if reminder_hours <= 0:
        return 0
    count = 0
    with _booking_lock:
        due = s.execute(
            select(Booking, Tenant)
            .join(Tenant, Tenant.id == Booking.tenant_id)
            .outerjoin(BookingReminder, BookingReminder.booking_id == Booking.id)
            .where(
                Booking.status == BookingStatus.PAID,
                Booking.start_at > to_db(now),
                Booking.start_at <= to_db(now + timedelta(hours=reminder_hours)),
                BookingReminder.booking_id.is_(None),
            )
            .execution_options(populate_existing=True)
        ).all()
        for b, t in due:
            claimed = s.execute(
                insert(BookingReminder)
                .values(booking_id=b.id, reminded_at=to_db(now))
                .on_conflict_do_nothing(index_elements=[BookingReminder.booking_id])
            )
            if not claimed.rowcount:
                continue
            local = from_db(b.start_at).astimezone(ZoneInfo(t.timezone))
            address = t.address or "уточните у администратора"
            text = f"Напоминаем о записи: {b.service.name}, {local:%d.%m в %H:%M}. Адрес: {address}."
            amount = balance_due(s, b)
            if amount > 0:
                text += f" Остаток к оплате: {rub_text(amount)}. Хотите оплатить заранее? Попросите ссылку в чате."
            else:
                text += " Доплачивать не нужно."
            if notify_client(s, b, text, now, event="reminder"):
                count += 1
            else:
                # Нет диалога – не отмечаем отправку, чтобы не потерять напоминание.
                s.delete(s.get(BookingReminder, b.id))
        s.commit()
    return count

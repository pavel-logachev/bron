"""Предоплата брони через MCP ЮKassa (SPEC §5, §6: I2, I7, I8).

Правила:
- у брони не больше одного действующего платежа; повторная просьба о ссылке получает ту же
  ссылку, пока она жива;
- новый платеж – только если старый отменен или его ссылка просрочена, старый помечается
  `superseded`, оплата по нему уходит владельцу на возврат;
- бронь становится `paid` только по статусу `succeeded` от ЮKassa;
- если ЮKassa не ответила на создание платежа, исход неизвестен: новый платеж не создаем,
  а ищем созданный по описанию брони в списке платежей.
"""

from __future__ import annotations

import enum
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from sqlalchemy import JSON, ForeignKey, String, select
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship

from bron.core.booking import Booking, BookingStatus, _booking_lock, mark_paid
from bron.core.journal import Conversation, OwnerTask, OwnerTaskKind
from bron.core.models import Client, Tenant
from bron.core.pricing import receipt_payment_mode
from bron.core.timeutil import from_db, to_db
from bron.db import Base
from bron.yookassa.errors import Transport, YooKassaError
from bron.yookassa.models import Page
from bron.yookassa.models import Payment as YkPayment
from bron.yookassa.receipt import PaymentMode, ReceiptItem, build_receipt

# Ссылка на форму ЮKassa живет около 10 минут (замер на тестовом магазине 29.11).
LINK_TTL = timedelta(minutes=10)
# Сколько ждем, пока платеж с неизвестным исходом появится в списке ЮKassa.
UNKNOWN_TTL = timedelta(minutes=3)


class PaymentPurpose(enum.StrEnum):
    PREPAY = "prepay"
    BALANCE = "balance"
    REPEAT = "repeat"


class PaymentStatus(enum.StrEnum):
    PENDING = "pending"
    WAITING_FOR_CAPTURE = "waiting_for_capture"
    SUCCEEDED = "succeeded"
    CANCELED = "canceled"


class PaymentRecord(Base):
    __tablename__ = "payments"

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    booking_id: Mapped[int] = mapped_column(ForeignKey("bookings.id"), index=True)
    # None – ЮKassa не ответила на создание, исход неизвестен, ищем платеж по описанию.
    yk_payment_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    purpose: Mapped[PaymentPurpose] = mapped_column(default=PaymentPurpose.PREPAY)
    amount_kop: Mapped[int]
    payment_mode: Mapped[str] = mapped_column(String(32))
    status: Mapped[PaymentStatus] = mapped_column(default=PaymentStatus.PENDING, index=True)
    confirmation_url: Mapped[str | None] = mapped_column(default=None)
    superseded: Mapped[bool] = mapped_column(default=False)
    save_card: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime]
    checked_at: Mapped[datetime | None] = mapped_column(default=None)

    booking: Mapped[Booking] = relationship()


class PaymentReceiptSnapshot(Base):
    """Чек при создании платежа. Отдельная таблица не меняет схему существующих платежей."""

    __tablename__ = "payment_receipt_snapshots"

    payment_id: Mapped[int] = mapped_column(ForeignKey("payments.id", ondelete="CASCADE"), primary_key=True)
    receipt: Mapped[dict] = mapped_column(JSON)


class Gateway(Protocol):
    async def create_payment(
        self,
        amount_kop: int,
        description: str,
        receipt: dict,
        save_payment_method: str | None = None,
        payment_method_id: str | None = None,
    ) -> YkPayment: ...

    async def get_payment(self, id: str) -> YkPayment: ...

    async def list_payments(
        self, *, created_at_gte: str | None = None, limit: int | None = None
    ) -> Page[YkPayment]: ...


class PaymentError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class LinkResult:
    status: str  # link | paid | unknown
    url: str | None = None
    amount_kop: int = 0
    reused: bool = False
    message: str = ""


def booking_description(b: Booking, tz: str) -> str:
    """Описание платежа: видит клиент на форме и владелец в кабинете ЮKassa. По нему же ищем платеж."""
    loc = from_db(b.start_at).astimezone(ZoneInfo(tz))
    return f"Бронь №{b.id}: {b.service.name}, {loc:%d.%m %H:%M}"[:128]


def _contact(c: Client) -> str:
    if c.phone:
        return c.phone
    if c.email:
        return c.email
    raise PaymentError("contact_required", "Для чека нужен телефон или email клиента")


def prepay_receipt(t: Tenant, b: Booking) -> tuple[dict, PaymentMode]:
    mode: PaymentMode = receipt_payment_mode(b.prepay_kop, b.price_kop)  # type: ignore[assignment]
    vat = b.service.vat_code or t.vat_code
    item = ReceiptItem(
        description=f"Предоплата: {b.service.name}"[:128], amount_kop=b.prepay_kop, vat_code=vat
    )
    if mode == "full_prepayment":
        item = ReceiptItem(description=b.service.name[:128], amount_kop=b.prepay_kop, vat_code=vat)
    return build_receipt(_contact(b.client), [item], t.tax_system_code, mode, amount_kop=b.prepay_kop), mode


def active_payment(s: Session, booking_id: int) -> PaymentRecord | None:
    return s.scalars(
        select(PaymentRecord)
        .where(
            PaymentRecord.booking_id == booking_id,
            PaymentRecord.superseded.is_(False),
            PaymentRecord.status.in_((PaymentStatus.PENDING, PaymentStatus.WAITING_FOR_CAPTURE)),
        )
        .order_by(PaymentRecord.id.desc())
    ).first()


def _record(
    s: Session, b: Booking, yk: YkPayment, mode: str, now: datetime, save_card: bool
) -> PaymentRecord:
    rec = PaymentRecord(
        tenant_id=b.tenant_id,
        booking_id=b.id,
        yk_payment_id=yk.id,
        amount_kop=yk.amount_kop,
        payment_mode=mode,
        status=PaymentStatus(yk.status)
        if yk.status in PaymentStatus._value2member_map_
        else PaymentStatus.PENDING,
        confirmation_url=yk.confirmation_url,
        save_card=save_card,
        created_at=to_db(now),
        checked_at=to_db(now),
    )
    s.add(rec)
    s.flush()
    return rec


def rub_text(kop: int) -> str:
    return f"{kop // 100:,}".replace(",", "\u00a0") + "\u00a0₽"


def notify_client(s: Session, b: Booking, text: str, now: datetime) -> None:
    """Сообщение клиенту в его диалог: веб-чат покажет его, Telegram отправит (задача #12)."""
    conv = s.scalars(
        select(Conversation).where(Conversation.booking_id == b.id).order_by(Conversation.id.desc())
    ).first()
    if conv is None:
        return
    conv.messages = [*(conv.messages or []), {"role": "assistant", "content": text, "event": "payment"}]
    conv.updated_at = to_db(now)


async def apply_status(s: Session, rec: PaymentRecord, yk: YkPayment, now: datetime) -> str:
    """Применяет статус ЮKassa к платежу и брони. Возвращает итог для агента."""
    with _booking_lock:
        return _apply_status(s, rec, yk, now)


def _apply_status(s: Session, rec: PaymentRecord, yk: YkPayment, now: datetime) -> str:
    was_paid = rec.status is PaymentStatus.SUCCEEDED
    rec.status = PaymentStatus(yk.status) if yk.status in PaymentStatus._value2member_map_ else rec.status
    rec.checked_at = to_db(now)
    b = rec.booking
    t = s.get(Tenant, rec.tenant_id)
    if rec.status is not PaymentStatus.SUCCEEDED:
        s.commit()
        return rec.status.value
    # Читаем актуальный статус после сетевого запроса проверки платежа.
    with s.no_autoflush:
        s.refresh(b)
        known_exception = s.scalar(
            select(OwnerTask.kind)
            .where(
                OwnerTask.tenant_id == rec.tenant_id,
                OwnerTask.booking_id == b.id,
                OwnerTask.payment_id == rec.id,
                OwnerTask.kind.in_((OwnerTaskKind.SUPERSEDED_PAYMENT, OwnerTaskKind.LATE_PAYMENT)),
            )
            .limit(1)
        )
    if known_exception is not None:
        s.commit()
        return "superseded_paid" if known_exception is OwnerTaskKind.SUPERSEDED_PAYMENT else "late_payment"
    if b.status is BookingStatus.REFUNDED and was_paid:
        s.commit()
        return "paid"
    if yk.payment_method_id and rec.save_card:
        b.client.payment_method_id = yk.payment_method_id
    if rec.superseded:
        s.add(
            OwnerTask(
                tenant_id=rec.tenant_id,
                kind=OwnerTaskKind.SUPERSEDED_PAYMENT,
                booking_id=b.id,
                payment_id=rec.id,
                text=f"Оплачена старая ссылка брони №{b.id}, по брони есть другой платеж. Нужно вернуть {rec.amount_kop // 100} ₽.",
                created_at=to_db(now),
            )
        )
        s.commit()
        return "superseded_paid"
    if b.status in (BookingStatus.PAID, BookingStatus.CANCEL_REQUESTED, BookingStatus.DONE):
        s.commit()
        return "paid"
    if b.status not in (BookingStatus.CANCELLED, BookingStatus.REFUNDED) and mark_paid(s, b, now):
        tz = t.timezone if t else "Europe/Moscow"
        loc = from_db(b.start_at).astimezone(ZoneInfo(tz))
        notify_client(
            s,
            b,
            f"Оплата {rub_text(rec.amount_kop)} получена, вы записаны: {b.service.name}, {loc:%d.%m в %H:%M}. Чек ЮKassa придет на ваш контакт.",
            now,
        )
        s.commit()
        return "paid"
    tz = t.timezone if t else "Europe/Moscow"
    s.add(
        OwnerTask(
            tenant_id=rec.tenant_id,
            kind=OwnerTaskKind.LATE_PAYMENT,
            booking_id=b.id,
            payment_id=rec.id,
            text=f"Оплата пришла после снятия брони №{b.id} ({booking_description(b, tz)}), окно уже занято. Вернуть предоплату или предложить другое время.",
            created_at=to_db(now),
        )
    )
    s.commit()
    return "late_payment"


async def check_payment(s: Session, gw: Gateway, rec: PaymentRecord, now: datetime) -> str:
    if rec.yk_payment_id is None:
        return await resolve_unknown(s, gw, rec, now)
    yk = await gw.get_payment(rec.yk_payment_id)
    return await apply_status(s, rec, yk, now)


async def resolve_unknown(s: Session, gw: Gateway, rec: PaymentRecord, now: datetime) -> str:
    """Платеж с неизвестным исходом: ищем его по описанию брони, иначе через UNKNOWN_TTL считаем несозданным."""
    # Время в описании могло измениться при переносе. Номер брони и сумма неизменны.
    prefix = f"Бронь №{rec.booking_id}: "
    since = (from_db(rec.created_at) - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    page = await gw.list_payments(created_at_gte=since, limit=50)
    known = set(
        s.scalars(select(PaymentRecord.yk_payment_id).where(PaymentRecord.yk_payment_id.is_not(None)))
    )
    for yk in page:
        if (
            (yk.description or "").startswith(prefix)
            and yk.amount_kop == rec.amount_kop
            and yk.id not in known
        ):
            rec.yk_payment_id = yk.id
            rec.confirmation_url = yk.confirmation_url
            rec.amount_kop = yk.amount_kop
            return await apply_status(s, rec, yk, now)
    if now >= from_db(rec.created_at) + UNKNOWN_TTL:
        rec.status = PaymentStatus.CANCELED
        rec.checked_at = to_db(now)
        s.commit()
        return "not_created"
    s.commit()
    return "unknown"


async def get_or_create_link(
    s: Session, gw: Gateway, booking: Booking, now: datetime, *, save_card: bool = False
) -> LinkResult:
    """Ссылка на предоплату по правилу I2."""
    t = s.get(Tenant, booking.tenant_id)
    if t is None:
        raise PaymentError("no_tenant", "Бизнес не найден")
    if booking.status is BookingStatus.PAID:
        return LinkResult("paid", amount_kop=booking.prepay_kop, message="Предоплата уже получена")
    if booking.status is not BookingStatus.HOLD:
        raise PaymentError("not_on_hold", "Бронь снята или отменена, нужна новая бронь")
    rec = active_payment(s, booking.id)
    if rec is not None:
        result = await check_payment(s, gw, rec, now)
        if result == "paid":
            return LinkResult("paid", amount_kop=rec.amount_kop, message="Предоплата уже получена")
        if result == "unknown":
            return LinkResult("unknown", amount_kop=booking.prepay_kop, message=UNKNOWN_MESSAGE)
        if rec.status is PaymentStatus.PENDING and now < from_db(rec.created_at) + LINK_TTL:
            return LinkResult("link", url=rec.confirmation_url, amount_kop=rec.amount_kop, reused=True)
        if rec.status is PaymentStatus.PENDING:
            rec.superseded = True
            s.flush()
    receipt, mode = prepay_receipt(t, booking)
    try:
        yk = await gw.create_payment(
            booking.prepay_kop,
            booking_description(booking, t.timezone),
            receipt,
            save_payment_method="optional" if save_card else None,
        )
    except Transport:
        rec = PaymentRecord(
            tenant_id=booking.tenant_id,
            booking_id=booking.id,
            yk_payment_id=None,
            amount_kop=booking.prepay_kop,
            payment_mode=mode,
            save_card=save_card,
            created_at=to_db(now),
        )
        s.add(rec)
        s.flush()
        s.add(PaymentReceiptSnapshot(payment_id=rec.id, receipt=receipt))
        s.commit()
        return LinkResult("unknown", amount_kop=booking.prepay_kop, message=UNKNOWN_MESSAGE)
    except YooKassaError as e:
        s.rollback()
        raise PaymentError(e.code, "ЮKassa отклонила платеж: " + e.description) from e
    rec = _record(s, booking, yk, mode, now, save_card)
    s.add(PaymentReceiptSnapshot(payment_id=rec.id, receipt=receipt))
    s.commit()
    return LinkResult("link", url=yk.confirmation_url, amount_kop=yk.amount_kop)


UNKNOWN_MESSAGE = "ЮKassa не ответила вовремя. Проверяем, создан ли платеж, ссылка будет через минуту."


async def poll_payments(
    s: Session, gw_for: Callable[[int], Gateway], now: datetime, max_age: timedelta = timedelta(hours=2)
) -> dict[str, int]:
    """Фоновая проверка: статусы действующих платежей и поиск платежей с неизвестным исходом."""
    counts: dict[str, int] = {}
    recs = list(
        s.scalars(
            select(PaymentRecord).where(
                PaymentRecord.status.in_((PaymentStatus.PENDING, PaymentStatus.WAITING_FOR_CAPTURE)),
                PaymentRecord.created_at >= to_db(now - max_age),
            )
        )
    )
    for rec in recs:
        try:
            result = await check_payment(s, gw_for(rec.tenant_id), rec, now)
        except YooKassaError:
            result = "error"
        counts[result] = counts.get(result, 0) + 1
    return counts

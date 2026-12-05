"""Платежи по брони через MCP ЮKassa (SPEC §5, §6: I2, I7, I8).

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

import asyncio
import enum
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol
from weakref import WeakValueDictionary
from zoneinfo import ZoneInfo

from sqlalchemy import JSON, ForeignKey, String, select
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship

from bron.core.booking import Booking, BookingStatus, _booking_lock, mark_paid
from bron.core.journal import AgentStep, Conversation, OwnerTask, OwnerTaskKind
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

# Один процесс FastAPI: два запроса одной брони не создают платеж параллельно.
_payment_locks: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, int], asyncio.Lock] = (
    WeakValueDictionary()
)


def _payment_lock(booking_id: int) -> asyncio.Lock:
    return _payment_locks.setdefault((asyncio.get_running_loop(), booking_id), asyncio.Lock())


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


class SavedCardGrant(Base):
    """Сохранение привязано к диалогу, в котором оплатили первую бронь.

    Номер телефона из нового диалога сам по себе не подтверждает личность.
    """

    __tablename__ = "saved_card_grants"

    payment_id: Mapped[int] = mapped_column(ForeignKey("payments.id", ondelete="CASCADE"), primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True
    )
    saved: Mapped[bool] = mapped_column(default=False)


def can_use_saved_card(s: Session, b: Booking, conversation_id: int) -> bool:
    consent_at = b.client.saved_card_consent_at
    if not b.client.payment_method_id or consent_at is None:
        return False
    return (
        s.scalar(
            select(SavedCardGrant.payment_id)
            .join(PaymentRecord, PaymentRecord.id == SavedCardGrant.payment_id)
            .join(Booking, Booking.id == PaymentRecord.booking_id)
            .where(
                SavedCardGrant.conversation_id == conversation_id,
                SavedCardGrant.saved.is_(True),
                PaymentRecord.created_at == consent_at,
                Booking.client_id == b.client_id,
                Booking.tenant_id == b.tenant_id,
            )
            .limit(1)
        )
        is not None
    )


class Gateway(Protocol):
    async def create_payment(
        self,
        amount_kop: int,
        description: str,
        receipt: dict,
        save_payment_method: str | None = None,
        payment_method_id: str | None = None,
        *,
        booking_id: int | None = None,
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
    status: str  # link | paid | pending | canceled | unknown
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


def active_payment(
    s: Session, booking_id: int, purpose: PaymentPurpose = PaymentPurpose.PREPAY
) -> PaymentRecord | None:
    # Повторное списание заменяет оплату на форме, а не существует рядом с ней.
    purposes = (
        (purpose,) if purpose is PaymentPurpose.BALANCE else (PaymentPurpose.PREPAY, PaymentPurpose.REPEAT)
    )
    return s.scalars(
        select(PaymentRecord)
        .where(
            PaymentRecord.booking_id == booking_id,
            PaymentRecord.purpose.in_(purposes),
            PaymentRecord.superseded.is_(False),
            PaymentRecord.status.in_((PaymentStatus.PENDING, PaymentStatus.WAITING_FOR_CAPTURE)),
        )
        .order_by(PaymentRecord.id.desc())
    ).first()


def balance_due(s: Session, b: Booking) -> int:
    """Неоплаченный остаток по зафиксированной цене брони."""
    paid = s.scalar(
        select(PaymentRecord.id)
        .where(
            PaymentRecord.booking_id == b.id,
            PaymentRecord.purpose == PaymentPurpose.BALANCE,
            PaymentRecord.superseded.is_(False),
            PaymentRecord.status == PaymentStatus.SUCCEEDED,
        )
        .limit(1)
    )
    return 0 if paid else max(0, b.price_kop - b.prepay_kop)


def rub_text(kop: int) -> str:
    rubles, kopecks = divmod(kop, 100)
    whole = f"{rubles:,}".replace(",", "\u00a0")
    fraction = f".{kopecks:02d}" if kopecks else ""
    return f"{whole}{fraction}\u00a0₽"


def notify_client(s: Session, b: Booking, text: str, now: datetime, *, event: str = "payment") -> bool:
    """Сообщение клиенту в его диалог: веб-чат покажет его, Telegram отправит (задача #12)."""
    conv = s.scalars(
        select(Conversation).where(Conversation.booking_id == b.id).order_by(Conversation.id.desc())
    ).first()
    if conv is None:
        return False
    conv.messages = [*(conv.messages or []), {"role": "assistant", "content": text, "event": event}]
    conv.updated_at = to_db(now)
    return True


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
    if not was_paid:
        # Момент, ради которого все: ЮKassa ответила succeeded. В журнале владельца – отдельной строкой.
        s.add(
            AgentStep(
                tenant_id=rec.tenant_id,
                kind="yookassa",
                name="payment_succeeded",
                detail={"booking_id": b.id, "amount_kop": rec.amount_kop, "payment_id": yk.id[:8]},
                created_at=to_db(now),
            )
        )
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
    if yk.payment_method_id and rec.save_card and yk.payment_method_saved is not False:
        consent_at = b.client.saved_card_consent_at
        if consent_at is None or consent_at <= rec.created_at:
            b.client.payment_method_id = yk.payment_method_id
            b.client.saved_card_consent_at = rec.created_at
            grant = s.get(SavedCardGrant, rec.id)
            if grant is not None:
                grant.saved = True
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
    if rec.purpose is PaymentPurpose.BALANCE:
        if was_paid:
            s.commit()
            return "balance_paid"
        if b.status not in (BookingStatus.PAID, BookingStatus.DONE):
            s.add(
                OwnerTask(
                    tenant_id=rec.tenant_id,
                    kind=OwnerTaskKind.LATE_PAYMENT,
                    booking_id=b.id,
                    payment_id=rec.id,
                    text=f"Остаток по брони №{b.id} получен после запроса отмены или снятия брони. Проверьте возврат.",
                    created_at=to_db(now),
                )
            )
        notify_client(
            s, b, f"Остаток {rub_text(rec.amount_kop)} получен. Чек ЮKassa придет на ваш контакт.", now
        )
        s.commit()
        return "balance_paid"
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
    async with _payment_lock(rec.booking_id):
        s.flush()
        s.refresh(rec)
        return await _check_payment(s, gw, rec, now)


async def _check_payment(s: Session, gw: Gateway, rec: PaymentRecord, now: datetime) -> str:
    if rec.yk_payment_id is None:
        return await resolve_unknown(s, gw, rec, now)
    yk = await gw.get_payment(rec.yk_payment_id)
    return await apply_status(s, rec, yk, now)


async def resolve_unknown(s: Session, gw: Gateway, rec: PaymentRecord, now: datetime) -> str:
    """Платеж с неизвестным исходом: ищем его по описанию брони, иначе через UNKNOWN_TTL считаем несозданным."""
    # Время в описании могло измениться при переносе. Номер брони и сумма неизменны.
    suffix = "" if rec.purpose is PaymentPurpose.PREPAY else f"/{rec.purpose.value}"
    prefix = f"Бронь №{rec.booking_id}{suffix}: "
    # MCP ЮKassa отвечает ошибкой JSON-RPC на микросекунды в дате, только миллисекунды.
    since = (from_db(rec.created_at) - timedelta(minutes=1)).isoformat(timespec="milliseconds")
    since = since.replace("+00:00", "Z")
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
            rec.confirmation_url = None if rec.purpose is PaymentPurpose.REPEAT else yk.confirmation_url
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
    s: Session,
    gw: Gateway,
    booking: Booking,
    now: datetime,
    *,
    save_card: bool | None = None,
    conversation_id: int | None = None,
) -> LinkResult:
    """Ссылка на предоплату по правилу I2."""
    return await _pay(
        s, gw, booking, now, PaymentPurpose.PREPAY, save_card=save_card, conversation_id=conversation_id
    )


async def pay_with_saved_card(
    s: Session,
    gw: Gateway,
    booking: Booking,
    now: datetime,
    confirmed: bool,
    *,
    conversation_id: int | None = None,
) -> LinkResult:
    """Списывает предоплату без формы только с двумя согласиями клиента (I8)."""
    if confirmed is not True:
        raise PaymentError("confirmation_required", "Сначала подтвердите сумму у клиента")
    return await _pay(s, gw, booking, now, PaymentPurpose.REPEAT, conversation_id=conversation_id)


async def get_or_create_balance_link(s: Session, gw: Gateway, booking: Booking, now: datetime) -> LinkResult:
    """Ссылка на остаток по оплаченной брони с чеком полного расчета (S10)."""
    return await _pay(s, gw, booking, now, PaymentPurpose.BALANCE)


async def _pay(
    s: Session,
    gw: Gateway,
    booking: Booking,
    now: datetime,
    purpose: PaymentPurpose,
    *,
    save_card: bool | None = None,
    conversation_id: int | None = None,
) -> LinkResult:
    # Обновляем бронь после ожидания параллельного запроса. Списание нельзя переносить на другое окно.
    original_start = booking.start_at
    async with _payment_lock(booking.id):
        s.flush()
        s.refresh(booking)
        if purpose is PaymentPurpose.REPEAT and booking.start_at != original_start:
            raise PaymentError("confirmation_required", "Сначала подтвердите сумму у клиента")
        return await _pay_locked(s, gw, booking, now, purpose, save_card, conversation_id)


async def _pay_locked(
    s: Session,
    gw: Gateway,
    b: Booking,
    now: datetime,
    purpose: PaymentPurpose,
    save_card: bool | None,
    conversation_id: int | None,
) -> LinkResult:
    # save_card: True – клиент отметил «Запомнить карту», False – снял галочку, None – оставить как было.
    t = s.get(Tenant, b.tenant_id)
    if t is None:
        raise PaymentError("no_tenant", "Бизнес не найден")
    amount = b.prepay_kop
    method_id = None
    if purpose is PaymentPurpose.REPEAT:
        method_id = b.client.payment_method_id
        if (
            not method_id
            or b.client.saved_card_consent_at is None
            or (conversation_id is not None and not can_use_saved_card(s, b, conversation_id))
        ):
            raise PaymentError("no_saved_card", "В этом диалоге нет сохраненной карты с согласием клиента")
    paid_message = "Предоплата уже получена"
    if purpose is PaymentPurpose.BALANCE:
        if b.status is not BookingStatus.PAID:
            raise PaymentError("not_paid", "Остаток можно оплатить только по оплаченной брони")
        amount = b.price_kop - b.prepay_kop
        if amount <= 0:
            return LinkResult("no_balance", message="Остатка к оплате нет")
        paid_message = "Остаток уже получен"
        if not balance_due(s, b):
            return LinkResult("paid", amount_kop=amount, message=paid_message)
    elif b.status is BookingStatus.PAID:
        return LinkResult("paid", amount_kop=amount, message=paid_message)
    elif b.status is not BookingStatus.HOLD or (
        purpose is PaymentPurpose.REPEAT and (not b.hold_expires_at or b.hold_expires_at <= to_db(now))
    ):
        raise PaymentError("not_on_hold", "Бронь снята или отменена, нужна новая бронь")
    old = active_payment(s, b.id, purpose)
    if old is not None:
        result = await _check_payment(s, gw, old, now)
        if result in ("paid", "balance_paid"):
            return LinkResult("paid", amount_kop=amount, message=paid_message)
        if result == "unknown":
            return _unknown(amount)
        if old.status is PaymentStatus.WAITING_FOR_CAPTURE or (
            old.status is PaymentStatus.PENDING
            and (old.purpose is PaymentPurpose.REPEAT or not old.confirmation_url)
        ):
            return LinkResult(
                "pending", amount_kop=amount, message="Платеж обрабатывается, повторно не платите"
            )
        # Клиент поставил или снял галочку после первой ссылки: нужна новая ссылка с другим режимом карты.
        changed = save_card is not None and save_card != old.save_card
        if old.status is PaymentStatus.PENDING and now < from_db(old.created_at) + LINK_TTL and not changed:
            return LinkResult("link", url=old.confirmation_url, amount_kop=amount, reused=True)
        if old.status is PaymentStatus.SUCCEEDED:
            return LinkResult(result, amount_kop=amount)
    if save_card is None:
        save_card = bool(old and old.save_card)
    if purpose is PaymentPurpose.REPEAT:
        # За время запроса статуса бронирование могло измениться.
        start = b.start_at
        s.refresh(b)
        if b.start_at != start or b.status is not BookingStatus.HOLD:
            raise PaymentError("confirmation_required", "Сначала подтвердите сумму у клиента")
    if purpose is PaymentPurpose.BALANCE:
        s.refresh(b)
        if b.status is not BookingStatus.PAID:
            raise PaymentError("not_paid", "Остаток можно оплатить только по оплаченной брони")
        mode: PaymentMode = "full_payment"  # SPEC §5: в том числе при оплате до визита.
        item = ReceiptItem(
            description=b.service.name[:128], amount_kop=amount, vat_code=b.service.vat_code or t.vat_code
        )
        receipt = build_receipt(_contact(b.client), [item], t.tax_system_code, mode, amount_kop=amount)
    else:
        receipt, mode = prepay_receipt(t, b)
    args = (
        {"payment_method_id": method_id}
        if method_id
        else {"save_payment_method": "optional" if save_card else None}
    )
    try:
        yk = await gw.create_payment(
            amount, _payment_description(b, t.timezone, purpose), receipt, booking_id=b.id, **args
        )
    except Transport:
        yk = None
    except YooKassaError as e:
        raise PaymentError(e.code, "ЮKassa отклонила платеж: " + e.description) from e
    if old is not None and old.status is PaymentStatus.PENDING and (yk is None or yk.status != "canceled"):
        old.superseded = True
    rec = PaymentRecord(
        tenant_id=b.tenant_id,
        booking_id=b.id,
        yk_payment_id=yk.id if yk else None,
        purpose=purpose,
        amount_kop=amount,
        payment_mode=mode,
        confirmation_url=yk.confirmation_url if yk and not method_id else None,
        save_card=save_card,
        created_at=to_db(now),
    )
    s.add(rec)
    s.flush()
    s.add(PaymentReceiptSnapshot(payment_id=rec.id, receipt=receipt))
    if save_card and conversation_id is not None:
        s.add(SavedCardGrant(payment_id=rec.id, conversation_id=conversation_id))
    if yk is None:
        s.commit()
        result = _unknown(amount)
    else:
        status = await apply_status(s, rec, yk, now)
        result = (
            LinkResult("link", url=rec.confirmation_url, amount_kop=amount)
            if rec.status is PaymentStatus.PENDING and rec.confirmation_url
            else LinkResult("paid" if status == "balance_paid" else status, amount_kop=amount)
        )
    return result


def _payment_description(b: Booking, tz: str, purpose: PaymentPurpose) -> str:
    if purpose is PaymentPurpose.PREPAY:
        return booking_description(b, tz)
    description = booking_description(b, tz).partition(": ")[2]
    return f"Бронь №{b.id}/{purpose.value}: {description}"[:128]


def _unknown(amount: int) -> LinkResult:
    return LinkResult("unknown", amount_kop=amount, message=UNKNOWN_MESSAGE)


UNKNOWN_MESSAGE = "ЮKassa не ответила вовремя. Проверяем, создан ли платеж. Пока не платите повторно."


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

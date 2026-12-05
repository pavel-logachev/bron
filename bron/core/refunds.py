"""Отмена, возвраты и сверка смены (SPEC §5, I4, S6 и S7)."""

from __future__ import annotations

import contextlib
import enum
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Literal, Protocol, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import CheckConstraint, ForeignKey, String, func, or_, select, update
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship

from bron.core.booking import Booking, BookingStatus, _set, cancel_hold
from bron.core.journal import AgentStep, OwnerTask, OwnerTaskKind
from bron.core.models import Tenant
from bron.core.payments import PaymentReceiptSnapshot, PaymentRecord, PaymentStatus, _contact, notify_client
from bron.core.timeutil import from_db, to_db
from bron.db import Base
from bron.yookassa.errors import Transport, YooKassaError
from bron.yookassa.models import Page, Payment, Refund
from bron.yookassa.money import rub_amount
from bron.yookassa.receipt import PaymentMode, ReceiptItem, build_receipt, validate_receipt_amount


class RefundStatus(enum.StrEnum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    CANCELED = "canceled"


class RefundRecord(Base):
    __tablename__ = "refunds"
    __table_args__ = (CheckConstraint("amount_kop > 0", name="refund_amount_positive"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    booking_id: Mapped[int] = mapped_column(ForeignKey("bookings.id"), index=True)
    payment_id: Mapped[int] = mapped_column(ForeignKey("payments.id"), index=True)
    yk_refund_id: Mapped[str | None] = mapped_column(String(64), unique=True, default=None)
    amount_kop: Mapped[int]
    status: Mapped[RefundStatus] = mapped_column(default=RefundStatus.PENDING, index=True)
    reason: Mapped[str]
    request_key: Mapped[str] = mapped_column(String(32), unique=True, default=lambda: uuid4().hex)
    created_at: Mapped[datetime]
    checked_at: Mapped[datetime | None] = mapped_column(default=None)

    payment: Mapped[PaymentRecord] = relationship()

    @property
    def description(self) -> str:
        return f"Возврат по брони №{self.booking_id} ({self.request_key})"


def _utc_iso(value: datetime) -> str:
    return from_db(value).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def refund_remaining(s: Session, payment: PaymentRecord, *, succeeded_only: bool = False) -> int:
    """Остаток платежа с учетом возвратов, в том числе еще не завершенных."""
    status = (
        RefundRecord.status == RefundStatus.SUCCEEDED
        if succeeded_only
        else RefundRecord.status != RefundStatus.CANCELED
    )
    total = s.scalar(
        select(func.sum(RefundRecord.amount_kop)).where(RefundRecord.payment_id == payment.id, status)
    )
    return payment.amount_kop - (total or 0)


def _rub(kop: int) -> str:
    rubles, cents = divmod(kop, 100)
    whole = f"{rubles:,}".replace(",", "\u00a0")
    return (f"{whole},{cents:02d}" if cents else whole) + "\u00a0₽"


_EXCEPTION_TASKS = (OwnerTaskKind.SUPERSEDED_PAYMENT, OwnerTaskKind.LATE_PAYMENT)


def _booking_payments(s: Session, booking: Booking) -> list[PaymentRecord]:
    """Оплаты записи без старых ссылок и поздних платежей, вынесенных в отдельные задачи."""
    exception_task = (
        select(OwnerTask.id)
        .where(
            OwnerTask.tenant_id == booking.tenant_id,
            OwnerTask.booking_id == booking.id,
            OwnerTask.kind.in_(_EXCEPTION_TASKS),
            OwnerTask.payment_id == PaymentRecord.id,
        )
        .exists()
    )
    return list(
        s.scalars(
            select(PaymentRecord)
            .where(
                PaymentRecord.tenant_id == booking.tenant_id,
                PaymentRecord.booking_id == booking.id,
                PaymentRecord.status == PaymentStatus.SUCCEEDED,
                PaymentRecord.superseded.is_(False),
                ~exception_task,
            )
            .order_by(PaymentRecord.id)
        )
    )


def request_cancel(s: Session, booking: Booking, now: datetime) -> Booking:
    """Отменяет hold или ставит задачу владельцу. Не вызывает ЮKassa."""
    # Блокировка записи SQLite до конца транзакции защищает от повторной задачи.
    s.execute(update(Booking).where(Booking.id == booking.id).values(id=Booking.id))
    s.refresh(booking)
    if booking.status in (BookingStatus.CANCELLED, BookingStatus.CANCEL_REQUESTED):
        return booking
    cancel_hold(s, booking, now)
    if booking.status is BookingStatus.CANCEL_REQUESTED:
        payments = _booking_payments(s, booking)
        for payment in payments or [None]:
            amount = refund_remaining(s, payment, succeeded_only=True) if payment else booking.prepay_kop
            if amount > 0:
                s.add(
                    OwnerTask(
                        tenant_id=booking.tenant_id,
                        booking_id=booking.id,
                        payment_id=payment.id if payment else None,
                        kind=OwnerTaskKind.REFUND_REQUEST,
                        text=f"Клиент отменил оплаченную бронь №{booking.id}, вернуть {_rub(amount)}?",
                        created_at=to_db(now),
                    )
                )
    s.flush()
    return booking


class RefundGateway(Protocol):
    async def create_refund(
        self, *, payment_id: str, amount_kop: int, description: str, receipt: dict
    ) -> Refund: ...

    async def get_refund(self, id: str) -> Refund: ...

    async def list_refunds(self, *, payment_id: str, cursor: str | None = None) -> Page[Refund]: ...


class RefundError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _refund_receipt(s: Session, payment: PaymentRecord, amount_kop: int) -> dict:
    snapshot = s.get(PaymentReceiptSnapshot, payment.id)
    if snapshot is not None:
        original = snapshot.receipt
        item = {
            **original["items"][0],
            "amount": rub_amount(amount_kop),
            "payment_mode": payment.payment_mode,
        }
        receipt = {**original, "items": [item]}
        validate_receipt_amount(receipt, amount_kop)
        return receipt
    # У платежей до появления снимков доступны только текущие данные брони.
    booking = payment.booking
    tenant = s.get_one(Tenant, payment.tenant_id)
    name = booking.service.name
    description = f"Предоплата: {name}" if payment.payment_mode == "prepayment" else name
    return build_receipt(
        _contact(booking.client),
        [ReceiptItem(description[:128], amount_kop, booking.service.vat_code or tenant.vat_code)],
        tenant.tax_system_code,
        cast(PaymentMode, payment.payment_mode),
        amount_kop=amount_kop,
    )


def _lock_payment(s: Session, payment_id: int) -> None:
    # SQLite блокирует запись до commit. Сеть вызывается уже после фиксации резерва.
    s.execute(update(PaymentRecord).where(PaymentRecord.id == payment_id).values(id=PaymentRecord.id))


def _reserve(
    s: Session,
    payment: PaymentRecord,
    amount_kop: int | None,
    now: datetime,
    reason: str,
    *,
    expected_remaining_kop: int | None = None,
) -> tuple[RefundRecord, dict, str]:
    try:
        _lock_payment(s, payment.id)
        s.refresh(payment)
        if payment.status is not PaymentStatus.SUCCEEDED or not payment.yk_payment_id:
            raise RefundError("not_paid", "Вернуть можно только подтвержденный платеж ЮKassa")
        unknown = s.scalar(
            select(RefundRecord.id)
            .where(
                RefundRecord.payment_id == payment.id,
                RefundRecord.status == RefundStatus.PENDING,
                RefundRecord.yk_refund_id.is_(None),
            )
            .limit(1)
        )
        if unknown is not None:
            raise RefundError("unknown", "Исход предыдущего возврата неизвестен, дождитесь сверки с ЮKassa")
        remaining = refund_remaining(s, payment)
        if expected_remaining_kop is not None and remaining != expected_remaining_kop:
            raise RefundError(
                "refund_limit", "Сумма к возврату изменилась. Проверьте задачу и подтвердите заново"
            )
        amount = remaining if amount_kop is None else amount_kop
        if type(amount) is not int or not 0 < amount <= remaining:
            raise RefundError(
                "refund_limit",
                f"Сумма возврата должна быть положительной и не превышать остаток ({_rub(remaining)})",
            )
        receipt = _refund_receipt(s, payment, amount)
        record = RefundRecord(
            tenant_id=payment.tenant_id,
            booking_id=payment.booking_id,
            payment_id=payment.id,
            amount_kop=amount,
            reason=reason,
            created_at=to_db(now),
        )
        s.add(record)
        s.commit()
    except Exception:
        s.rollback()
        raise
    return record, receipt, payment.yk_payment_id


def _complete(s: Session, record: RefundRecord, now: datetime) -> None:
    payment = record.payment
    booking = payment.booking
    s.refresh(booking)
    if refund_remaining(s, payment, succeeded_only=True) == 0:
        tasks = s.scalars(
            select(OwnerTask).where(
                OwnerTask.tenant_id == record.tenant_id,
                OwnerTask.booking_id == record.booking_id,
                OwnerTask.payment_id == record.payment_id,
                OwnerTask.kind.in_((*_EXCEPTION_TASKS, OwnerTaskKind.REFUND_REQUEST)),
                OwnerTask.status == "open",
            )
        )
        for task in tasks:
            task.status = "done"
            task.resolved_at = to_db(now)
        if booking.status in (BookingStatus.CANCEL_REQUESTED, BookingStatus.PAID):
            booking_payments = _booking_payments(s, booking)
            if any(p.id == payment.id for p in booking_payments) and all(
                refund_remaining(s, p, succeeded_only=True) == 0 for p in booking_payments
            ):
                _set(booking, BookingStatus.REFUNDED, now)
    notify_client(
        s, booking, f"Возврат {_rub(record.amount_kop)} оформлен, чек возврата придет на ваш контакт", now
    )


def _apply_refund(
    s: Session, record: RefundRecord, now: datetime, remote: Refund | None = None, *, rejected: bool = False
) -> RefundStatus:
    try:
        _lock_payment(s, record.payment_id)
        s.refresh(record)
        if record.status is RefundStatus.PENDING:
            if remote is not None:
                if (
                    remote.payment_id != record.payment.yk_payment_id
                    or remote.amount_kop != record.amount_kop
                    or (record.yk_refund_id is not None and record.yk_refund_id != remote.id)
                    or remote.status not in RefundStatus._value2member_map_
                ):
                    raise Transport("invalid_response", "Ответ ЮKassa не соответствует записи о возврате")
                record.yk_refund_id = remote.id
                record.status = RefundStatus(remote.status)
                if record.status is RefundStatus.SUCCEEDED:
                    _complete(s, record, now)
                    s.add(
                        AgentStep(
                            tenant_id=record.payment.tenant_id,
                            kind="yookassa",
                            name="refund_succeeded",
                            detail={
                                "booking_id": record.booking_id,
                                "amount_kop": record.amount_kop,
                                "payment_id": remote.payment_id[:8],
                            },
                            created_at=to_db(now),
                        )
                    )
            elif rejected:
                record.status = RefundStatus.CANCELED
            record.checked_at = to_db(now)
        s.commit()
    except Exception:
        s.rollback()
        raise
    return record.status


async def sync_remote_refunds(
    s: Session, gw: RefundGateway, payment: PaymentRecord, now: datetime
) -> list[RefundRecord]:
    """Учитывает возвраты, сделанные мимо «Брони», например в личном кабинете ЮKassa.

    Без этого остаток к возврату завышен, и ЮKassa отклонит возврат на полную сумму.
    """
    if not payment.yk_payment_id:
        return []
    known = set(s.scalars(select(RefundRecord.yk_refund_id).where(RefundRecord.yk_refund_id.is_not(None))))
    ours = set(
        s.scalars(
            select(RefundRecord.request_key).where(
                RefundRecord.payment_id == payment.id, RefundRecord.yk_refund_id.is_(None)
            )
        )
    )
    added: list[RefundRecord] = []
    async for remote in _pages(
        lambda cursor: gw.list_refunds(payment_id=payment.yk_payment_id, cursor=cursor)
    ):
        if (
            remote.id in known
            or remote.payment_id != payment.yk_payment_id
            or remote.status not in (RefundStatus.PENDING, RefundStatus.SUCCEEDED)
            or any(key in (remote.description or "") for key in ours)
        ):
            continue
        record = RefundRecord(
            tenant_id=payment.tenant_id,
            booking_id=payment.booking_id,
            payment_id=payment.id,
            yk_refund_id=remote.id,
            amount_kop=remote.amount_kop,
            status=RefundStatus(remote.status),
            reason="Возврат вне «Брони» (кабинет ЮKassa)",
            created_at=to_db(now),
            checked_at=to_db(now),
        )
        s.add(record)
        added.append(record)
    if added:
        s.flush()
        done = [r for r in added if r.status is RefundStatus.SUCCEEDED]
        if done and refund_remaining(s, payment, succeeded_only=True) == 0:
            _complete(s, done[-1], now)  # задачи владельца закрываются, бронь – «возвращена»
        s.commit()
    return added


async def refund_payment(
    s: Session,
    gw: RefundGateway,
    payment_record: PaymentRecord,
    amount_kop: int | None,
    now: datetime,
    reason: str,
    *,
    expected_remaining_kop: int | None = None,
) -> RefundRecord:
    """Выполняет подтвержденное действие владельца. Не вызывать из инструментов клиента."""
    # Без связи остаток проверит ЮKassa, отказ вернется владельцу понятной ошибкой.
    with contextlib.suppress(Transport):
        await sync_remote_refunds(s, gw, payment_record, now)
    record, receipt, payment_id = _reserve(
        s, payment_record, amount_kop, now, reason, expected_remaining_kop=expected_remaining_kop
    )
    try:
        remote = await gw.create_refund(
            payment_id=payment_id,
            amount_kop=record.amount_kop,
            receipt=receipt,
            description=record.description,
        )
    except Transport:
        return record  # исход неизвестен, фоновая задача найдет возврат без повтора записи
    except YooKassaError as exc:
        _apply_refund(s, record, now, rejected=True)
        raise RefundError(exc.code, "ЮKassa отклонила возврат: " + exc.description) from exc
    _apply_refund(s, record, now, remote)
    return record


async def _pages[T](fetch: Callable[[str | None], Awaitable[Page[T]]]) -> AsyncIterator[T]:
    cursor = None
    seen: set[str] = set()
    while True:
        page = await fetch(cursor)
        for item in page:
            yield item
        cursor = page.next_cursor
        if cursor is None:
            return
        if cursor in seen:
            raise Transport("invalid_response", "ЮKassa вернула повторяющийся курсор")
        seen.add(cursor)


async def check_refund(s: Session, gw: RefundGateway, record: RefundRecord, now: datetime) -> RefundStatus:
    """Читает статус или ищет возврат по уникальному описанию в списке платежа."""
    if record.status is not RefundStatus.PENDING:
        return record.status
    if record.yk_refund_id is not None:
        return _apply_refund(s, record, now, await gw.get_refund(record.yk_refund_id))
    payment_id = record.payment.yk_payment_id
    if payment_id is not None:
        async for remote in _pages(lambda cursor: gw.list_refunds(payment_id=payment_id, cursor=cursor)):
            if remote.payment_id == payment_id and remote.description == record.description:
                return _apply_refund(s, record, now, remote)
    # Отсутствие в списке не доказывает, что возврат не был создан.
    return _apply_refund(s, record, now)


async def poll_refunds(s: Session, gw_for: Callable[[int], RefundGateway], now: datetime) -> dict[str, int]:
    """Проверяет все возвраты без конечного статуса, не создает новых."""
    counts: dict[str, int] = {}
    pending = list(s.scalars(select(RefundRecord).where(RefundRecord.status == RefundStatus.PENDING)))
    for record in pending:
        try:
            result = (await check_refund(s, gw_for(record.tenant_id), record, now)).value
        except YooKassaError:
            result = "error"
        counts[result] = counts.get(result, 0) + 1
    # Возвраты из кабинета ЮKassa по открытым задачам владельца: задача не должна предлагать вернуть уже возвращенное.
    payment_ids = set(
        s.scalars(
            select(OwnerTask.payment_id).where(
                OwnerTask.status == "open",
                OwnerTask.payment_id.is_not(None),
                OwnerTask.kind.in_((*_EXCEPTION_TASKS, OwnerTaskKind.REFUND_REQUEST)),
            )
        )
    )
    for payment in s.scalars(select(PaymentRecord).where(PaymentRecord.id.in_(payment_ids))):
        if payment.status is not PaymentStatus.SUCCEEDED:
            continue
        try:
            if await sync_remote_refunds(s, gw_for(payment.tenant_id), payment, now):
                counts["external"] = counts.get("external", 0) + 1
        except YooKassaError:
            counts["error"] = counts.get("error", 0) + 1
    return counts


class ReconciliationGateway(Protocol):
    async def list_payments(
        self, *, created_at_gte: str, created_at_lte: str, cursor: str | None = None
    ) -> Page[Payment]: ...

    async def list_refunds(
        self, *, created_at_gte: str, created_at_lte: str, cursor: str | None = None
    ) -> Page[Refund]: ...


class ReconciliationFlag(enum.StrEnum):
    MISSING_BOOKING = "missing_booking"
    BOOKING_NOT_PAID = "booking_not_paid"
    AMOUNT_MISMATCH = "amount_mismatch"
    MISSING_SUCCEEDED_PAYMENT = "missing_succeeded_payment"


@dataclass(frozen=True, slots=True)
class ReconciliationRow:
    kind: Literal["payment", "refund", "booking"]
    booking_id: int | None
    booking_status: BookingStatus | None
    payment_id: int | None = None
    yk_payment_id: str | None = None
    refund_id: int | None = None
    yk_refund_id: str | None = None
    status: str | None = None
    amount_kop: int | None = None
    local_amount_kop: int | None = None
    created_at: datetime | None = None
    flags: tuple[ReconciliationFlag, ...] = ()


@dataclass(frozen=True, slots=True)
class DayReconciliation:
    day: date
    rows: list[ReconciliationRow]
    received_kop: int
    refunded_kop: int

    @property
    def net_kop(self) -> int:
        return self.received_kop - self.refunded_kop


# Эти состояния следуют за подтвержденной оплатой, это не расхождения сами по себе.
_PAID_STATES = (
    BookingStatus.PAID,
    BookingStatus.CANCEL_REQUESTED,
    BookingStatus.REFUNDED,
    BookingStatus.DONE,
)


def _unconfirmed_bookings(
    s: Session, tenant_id: int, start: datetime, end: datetime, payments: dict[str, Payment]
) -> list[Booking]:
    local_day_payment = (
        select(PaymentRecord.id)
        .where(
            PaymentRecord.booking_id == Booking.id,
            PaymentRecord.tenant_id == tenant_id,
            PaymentRecord.created_at >= start,
            PaymentRecord.created_at < end,
        )
        .exists()
    )
    bookings = s.scalars(
        select(Booking)
        .where(
            Booking.tenant_id == tenant_id,
            Booking.status == BookingStatus.PAID,
            or_((Booking.start_at >= start) & (Booking.start_at < end), local_day_payment),
        )
        .order_by(Booking.id)
    )
    missing = []
    for booking in bookings:
        for local in _booking_payments(s, booking):
            if not local.yk_payment_id:
                continue
            remote = payments.get(local.yk_payment_id)
            if remote is not None and remote.status == PaymentStatus.SUCCEEDED:
                break
            if remote is None and not (start <= local.created_at < end):
                break  # транзакция подтверждена ранее и не входит в выгрузку смены
        else:
            missing.append(booking)
    return missing


async def reconcile_day(
    s: Session, gw: ReconciliationGateway, tenant: Tenant, day: date, tz: str | tzinfo
) -> DayReconciliation:
    """Сверяет операции за локальные сутки. Итоги включают только succeeded."""
    zone = ZoneInfo(tz) if isinstance(tz, str) else tz
    start = to_db(datetime.combine(day, time.min, zone))
    end = to_db(datetime.combine(day + timedelta(days=1), time.min, zone))
    # MCP принимает время в UTC с точностью до миллисекунд, верхняя граница включительна.
    gte, lte = _utc_iso(start), _utc_iso(end - timedelta(milliseconds=1))
    payments = {
        p.id: p
        async for p in _pages(
            lambda cursor: gw.list_payments(created_at_gte=gte, created_at_lte=lte, cursor=cursor)
        )
    }
    refunds = {
        r.id: r
        async for r in _pages(
            lambda cursor: gw.list_refunds(created_at_gte=gte, created_at_lte=lte, cursor=cursor)
        )
    }
    payment_ids = set(payments) | {r.payment_id for r in refunds.values()}
    local_payments = {
        p.yk_payment_id: p
        for p in s.scalars(select(PaymentRecord).where(PaymentRecord.yk_payment_id.in_(payment_ids)))
    }
    local_refunds = {
        r.yk_refund_id: r
        for r in s.scalars(
            select(RefundRecord).where(
                RefundRecord.tenant_id == tenant.id, RefundRecord.yk_refund_id.in_(refunds)
            )
        )
    }

    rows: list[ReconciliationRow] = []
    received = refunded = 0
    for records in (payments.values(), refunds.values()):
        for remote in records:
            is_refund = isinstance(remote, Refund)
            yk_payment_id = remote.payment_id if is_refund else remote.id
            local = local_payments.get(yk_payment_id)
            if local is not None and local.tenant_id != tenant.id:
                continue  # известные операции другого бизнеса в общем магазине
            booking = local.booking if local is not None else None
            if booking is not None and booking.tenant_id != tenant.id:
                booking = None
            local_refund = local_refunds.get(remote.id) if is_refund else None
            local_record = local_refund if is_refund else local
            local_amount = local_record.amount_kop if local_record is not None else None
            flags = []
            if remote.status == "succeeded":
                if booking is None:
                    flags.append(ReconciliationFlag.MISSING_BOOKING)
                elif not is_refund and booking.status not in _PAID_STATES:
                    flags.append(ReconciliationFlag.BOOKING_NOT_PAID)
                if local_amount is not None and remote.amount_kop != local_amount:
                    flags.append(ReconciliationFlag.AMOUNT_MISMATCH)
                if is_refund:
                    refunded += remote.amount_kop
                else:
                    received += remote.amount_kop
            rows.append(
                ReconciliationRow(
                    kind="refund" if is_refund else "payment",
                    booking_id=booking.id if booking is not None else None,
                    booking_status=booking.status if booking is not None else None,
                    payment_id=local.id if local is not None else None,
                    yk_payment_id=yk_payment_id,
                    refund_id=local_refund.id if local_refund is not None else None,
                    yk_refund_id=remote.id if is_refund else None,
                    status=remote.status,
                    amount_kop=remote.amount_kop,
                    local_amount_kop=local_amount,
                    created_at=remote.created_at,
                    flags=tuple(flags),
                )
            )
    rows.extend(
        ReconciliationRow(
            "booking", booking.id, booking.status, flags=(ReconciliationFlag.MISSING_SUCCEEDED_PAYMENT,)
        )
        for booking in _unconfirmed_bookings(s, tenant.id, start, end, payments)
    )
    return DayReconciliation(day, rows, received, refunded)

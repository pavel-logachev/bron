"""Предоплата MCP: состояния платежа и брони отделены от результата выдачи ссылки."""

from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from bron.agents.tools import ToolContext, booking_info, rub
from bron.core.booking import Booking, BookingStatus
from bron.core.payments import (
    Gateway,
    PaymentError,
    PaymentPurpose,
    PaymentRecord,
    PaymentStatus,
    balance_due,
    get_or_create_link,
)
from bron.core.timeutil import to_db
from bron.yookassa.errors import YooKassaError

BOOKING_STATES = {
    BookingStatus.HOLD.value: "окно временно удерживается",
    BookingStatus.PAID.value: "предоплата подтверждена",
    BookingStatus.EXPIRED.value: "срок удержания истек",
    BookingStatus.CANCELLED.value: "бронь отменена",
    BookingStatus.CANCEL_REQUESTED.value: "запрошена отмена оплаченной брони",
    BookingStatus.REFUNDED.value: "предоплата возвращена",
    BookingStatus.DONE.value: "визит состоялся",
}
PAYMENT_STATES = {
    "no_payment": "Платеж еще не создан.",
    "pending": "Предоплата еще не подтверждена.",
    "waiting_for_capture": "Платеж ожидает подтверждения ЮKassa.",
    "paid": "Предоплата получена.",
    "canceled": "Платеж отменен.",
    "unknown": "Исход создания платежа пока неизвестен. Не платите повторно.",
    "late_payment": "Оплата пришла после снятия брони. Вопрос передан владельцу.",
    "superseded_paid": "Оплачена старая ссылка. Вопрос передан владельцу.",
    "not_required": "Бронь снята, платить не нужно. Если клиент все же оплатит прежнюю ссылку, деньги вернет владелец.",
}
BOOKING_STATUS_DOC = "; ".join(f"{key}: {meaning}" for key, meaning in BOOKING_STATES.items())
PAYMENT_STATUS_DOC = " ".join(f"{key}: {meaning}" for key, meaning in PAYMENT_STATES.items())


def booking_status(ctx: ToolContext, s: Session, booking: Booking, timezone: str) -> dict[str, Any]:
    record = s.scalar(
        select(PaymentRecord)
        .where(
            PaymentRecord.tenant_id == booking.tenant_id,
            PaymentRecord.booking_id == booking.id,
            PaymentRecord.purpose.in_((PaymentPurpose.PREPAY, PaymentPurpose.REPEAT)),
            PaymentRecord.superseded.is_(False),
        )
        .order_by(PaymentRecord.id.desc())
        .limit(1)
    )
    status = booking.status.value
    if booking.status is BookingStatus.HOLD and (
        not booking.hold_expires_at or booking.hold_expires_at <= to_db(ctx.now())
    ):
        status = "expired"
    if booking.status in (
        BookingStatus.PAID,
        BookingStatus.CANCEL_REQUESTED,
        BookingStatus.REFUNDED,
        BookingStatus.DONE,
    ):
        payment = "paid"
    elif record is None:
        payment = "no_payment"
    elif record.status is PaymentStatus.SUCCEEDED:
        payment = "late_payment"
    elif status in ("cancelled", "expired") and record.status is PaymentStatus.PENDING:
        # Незавершенный платеж снятой брони: ждать его не нужно, поздняя оплата уйдет владельцу.
        payment = "not_required"
    elif record.status is PaymentStatus.PENDING and record.yk_payment_id is None:
        payment = "unknown"
    else:
        payment = record.status.value
    info = booking_info(booking, timezone)
    if status == "expired":
        info.pop("hold_until", None)
    return {
        "booking_id": booking.id,
        "booking": {**info, "status": status, "pay_on_site": rub(balance_due(s, booking))},
        "booking_status": status,
        "payment_status": payment,
    }


async def payment_link(
    ctx: ToolContext, s: Session, booking: Booking, timezone: str, gw_for: Callable[[int], Gateway]
) -> dict[str, Any]:
    now = ctx.now()
    if booking.status is BookingStatus.HOLD and (
        not booking.hold_expires_at or booking.hold_expires_at <= to_db(now)
    ):
        raise PaymentError("not_on_hold", "Срок удержания истек. Выберите новое окно через get_slots.")
    try:
        gateway = gw_for(booking.tenant_id)
    except ValueError as e:
        raise PaymentError(
            "payment_unavailable", "Подключение ЮKassa не настроено. Обратитесь к владельцу бизнеса."
        ) from e
    try:
        result = await get_or_create_link(s, gateway, booking, now)
    except YooKassaError as e:
        raise PaymentError(
            "payment_check_failed", "Не удалось проверить предоплату в ЮKassa. Не платите повторно."
        ) from e
    s.refresh(booking)
    data = {
        **booking_info(booking, timezone),
        "status": result.status,
        "booking_status": booking.status.value,
        "payment_status": "pending" if result.status == "link" else result.status,
        "amount": rub(result.amount_kop),
        "pay_on_site": rub(balance_due(s, booking)),
    }
    if result.url:
        data["payment_url"] = result.url
        data["note"] = "Передайте ссылку человеку. Оплата проходит на форме ЮKassa."
    if result.message:
        data["message"] = result.message
    return data

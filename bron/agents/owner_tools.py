"""Инструменты владельца. Чтение ограничено данными его бизнеса."""

import re
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from bron.agents.tools import MONTHS, ToolContext, fn, local_label, normalize_phone, rub
from bron.core.booking import Booking, BookingStatus
from bron.core.journal import OwnerTask
from bron.core.models import Client, Tenant
from bron.core.payments import PaymentPurpose, PaymentRecord, PaymentStatus, check_payment
from bron.core.refunds import _pages, _utc_iso
from bron.core.timeutil import from_db, to_db
from bron.yookassa.client import YooKassaMCP


class ToolInputError(ValueError):
    """Сообщение о проверке ввода, которое можно показать владельцу."""


def day_label(day: date) -> str:
    return f"{day.day} {MONTHS[day.month - 1]} {day.year}"


def date_range(args: dict, tz: str) -> tuple[date, date, datetime, datetime]:
    try:
        raw = [str(args[k]) for k in ("date_from", "date_to")]
        if not all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) for value in raw):
            raise ValueError
        first, last = map(date.fromisoformat, raw)
        if last < first:
            raise ValueError
        zone = ZoneInfo(tz)
        start = datetime.combine(first, time.min, zone)
        end = datetime.combine(last + timedelta(days=1), time.min, zone)
        return first, last, to_db(start), to_db(end)
    except (ValueError, OverflowError, KeyError) as exc:
        raise ToolInputError("Укажите даты YYYY-MM-DD: начало периода не позже конца") from exc


def period_label(first: date, last: date) -> str:
    return day_label(first) if first == last else f"{day_label(first)} – {day_label(last)}"


def booking_query(tenant_id: int):
    return (
        select(Booking)
        .where(Booking.tenant_id == tenant_id)
        .options(joinedload(Booking.client), joinedload(Booking.service))
        .order_by(Booking.start_at, Booking.id)
    )


BOOKING_STATUS_TEXT = {
    BookingStatus.HOLD: "ждет оплаты",
    BookingStatus.PAID: "оплачена",
    BookingStatus.EXPIRED: "снята без оплаты",
    BookingStatus.CANCELLED: "отменена",
    BookingStatus.CANCEL_REQUESTED: "клиент просит отмену",
    BookingStatus.REFUNDED: "деньги возвращены",
    BookingStatus.DONE: "визит состоялся",
}
PAYMENT_STATUS_TEXT = {
    PaymentStatus.PENDING: "не оплачен",
    PaymentStatus.WAITING_FOR_CAPTURE: "ждет подтверждения",
    PaymentStatus.SUCCEEDED: "оплачен",
    PaymentStatus.CANCELED: "отменен",
}


def booking_rows(s: Session, tenant: Tenant, bookings: list[Booking]) -> list[dict]:
    payments: dict[int, list[dict]] = {}
    for p in s.scalars(
        select(PaymentRecord)
        .where(PaymentRecord.tenant_id == tenant.id, PaymentRecord.booking_id.in_([b.id for b in bookings]))
        .order_by(PaymentRecord.id)
    ):
        payments.setdefault(p.booking_id, []).append(
            {
                "purpose": p.purpose.value,
                "status": p.status.value,
                "status_text": PAYMENT_STATUS_TEXT[p.status],
                "amount": rub(p.amount_kop),
                "superseded": p.superseded,
            }
        )
    return [
        {
            "booking_id": b.id,
            "client": b.client.name or "без имени",
            "service": b.service.name,
            "label": local_label(from_db(b.start_at), tenant.timezone),
            "status": b.status.value,
            "status_text": BOOKING_STATUS_TEXT[b.status],
            "prepay": rub(b.prepay_kop),
            "payments": payments.get(b.id, []),
        }
        for b in bookings
    ]


def _current_status(booking: Booking, now_db: datetime) -> BookingStatus:
    if booking.status is BookingStatus.HOLD and booking.hold_expires_at and booking.hold_expires_at <= now_db:
        return BookingStatus.EXPIRED
    return booking.status


def _expects_payment(rec: PaymentRecord, now_db: datetime) -> bool:
    status = _current_status(rec.booking, now_db)
    if rec.superseded:
        return False
    if rec.purpose is PaymentPurpose.BALANCE:
        return status in (BookingStatus.PAID, BookingStatus.DONE)
    return status is BookingStatus.HOLD


async def list_bookings(ctx: ToolContext, args: dict[str, Any]) -> dict:
    with ctx.factory() as s:
        t = s.get(Tenant, ctx.tenant_id)
        first, last, start, end = date_range(args, t.timezone)
        bookings = list(
            s.scalars(booking_query(t.id).where(Booking.start_at >= start, Booking.start_at < end))
        )
        now = to_db(ctx.now())
        active: list[Booking] = []
        completed: list[Booking] = []
        counts: dict[str, int] = {}
        inactive: dict[str, int] = {}
        for b in bookings:
            status = _current_status(b, now)
            if status in (BookingStatus.HOLD, BookingStatus.PAID, BookingStatus.CANCEL_REQUESTED):
                active.append(b)
                group = counts
            elif status is BookingStatus.DONE:
                completed.append(b)
                continue
            else:
                group = inactive
            label = BOOKING_STATUS_TEXT[status]
            group[label] = group.get(label, 0) + 1
        waiting = [b for b in active if b.status is BookingStatus.HOLD]
        return {
            "period": period_label(first, last),
            "totals": {
                "bookings": len(active),
                "by_status": counts,
                "completed": len(completed),
                "inactive_by_status": inactive,
                "paid_bookings": sum(b.status is BookingStatus.PAID for b in active),
                "waiting_payment": len(waiting),
                "waiting_prepay": rub(sum(b.prepay_kop for b in waiting)),
            },
            "bookings": booking_rows(s, t, active),
            "completed_bookings": booking_rows(s, t, completed),
        }


async def list_payments(ctx: ToolContext, args: dict, gateway_for: Callable[[int], YooKassaMCP]) -> dict:
    """Платежи по записям с визитом в периоде, свежий статус неоплаченных – из ЮKassa.

    Период – по дате визита, как у list_bookings: «кто не оплатил на завтра» – это визиты завтра,
    а ссылки на них создавались раньше. Деньги по дате поступления – money_summary.
    """
    with ctx.factory() as s:
        t = s.get(Tenant, ctx.tenant_id)
        first, last, start, end = date_range(args, t.timezone)
        records = list(
            s.scalars(
                select(PaymentRecord)
                .join(Booking, Booking.id == PaymentRecord.booking_id)
                .where(
                    PaymentRecord.tenant_id == t.id,
                    Booking.tenant_id == t.id,
                    Booking.start_at >= start,
                    Booking.start_at < end,
                )
                .order_by(Booking.start_at, PaymentRecord.id)
            )
        )
        now = ctx.now()
        now_db = to_db(now)
        checked: set[int] = set()
        open_statuses = (PaymentStatus.PENDING, PaymentStatus.WAITING_FOR_CAPTURE)
        candidates = [r for r in records if r.status in open_statuses and r.yk_payment_id]
        candidates.sort(key=lambda r: not _expects_payment(r, now_db))
        to_check = candidates[:20]
        if to_check:
            gw = gateway_for(t.id)
            for rec in to_check:
                try:
                    await check_payment(s, gw, rec, now)
                    checked.add(rec.id)
                except Exception:  # Статус останется прежним; он не считается проверенным.
                    s.rollback()
            for rec in records:
                s.refresh(rec)
        rows = []
        totals = {"paid": 0, "paid_sum": 0, "unpaid": 0, "unpaid_sum": 0, "canceled": 0}
        for rec in records:
            b = rec.booking
            if rec.status is PaymentStatus.SUCCEEDED:
                totals["paid"] += 1
                totals["paid_sum"] += rec.amount_kop
            elif rec.status in open_statuses:
                if not _expects_payment(rec, now_db):
                    continue
                totals["unpaid"] += 1
                totals["unpaid_sum"] += rec.amount_kop
            else:
                totals["canceled"] += 1
            rows.append(
                {
                    "booking_id": b.id,
                    "client": b.client.name or "без имени",
                    "phone_last4": b.client.phone[-4:] if b.client.phone else None,
                    "service": b.service.name,
                    "visit": local_label(from_db(b.start_at), t.timezone),
                    "booking_status": BOOKING_STATUS_TEXT[b.status],
                    "purpose": rec.purpose.value,
                    "amount": rub(rec.amount_kop),
                    "status_text": PAYMENT_STATUS_TEXT[rec.status],
                    "status_checked_now": rec.id in checked,
                    "status_unverified": rec.status in open_statuses and rec.id not in checked,
                    "created": local_label(from_db(rec.created_at), t.timezone),
                    "old_link": rec.superseded,
                }
            )
        return {
            "period": period_label(first, last),
            "period_by": "дата визита",
            "totals": {
                "paid": totals["paid"],
                "paid_sum": rub(totals["paid_sum"]),
                "unpaid": totals["unpaid"],
                "unpaid_sum": rub(totals["unpaid_sum"]),
                "canceled": totals["canceled"],
            },
            "payments": rows,
        }


def booking_id(args: dict) -> int:
    value = args.get("booking_id")
    if type(value) is not int or not 0 < value < 2**63:
        raise ToolInputError("Укажите номер записи")
    return value


async def money_summary(ctx: ToolContext, args: dict, gateway_for: Callable[[int], YooKassaMCP]) -> dict:
    with ctx.factory() as s:
        t = s.get(Tenant, ctx.tenant_id)
        first, last, start, end = date_range(args, t.timezone)
    gw = gateway_for(ctx.tenant_id)
    gte, lte = _utc_iso(start), _utc_iso(end - timedelta(milliseconds=1))
    payments = {
        p.id: p
        async for p in _pages(
            lambda cursor: gw.list_payments(cursor=cursor, created_at_gte=gte, created_at_lte=lte)
        )
        if p.status == "succeeded"
    }
    refunds = {
        r.id: r
        async for r in _pages(
            lambda cursor: gw.list_refunds(cursor=cursor, created_at_gte=gte, created_at_lte=lte)
        )
        if r.status == "succeeded"
    }
    with ctx.factory() as s:
        own = dict(
            s.execute(
                select(PaymentRecord.yk_payment_id, Booking.id)
                .join(Booking, Booking.id == PaymentRecord.booking_id)
                .where(
                    PaymentRecord.tenant_id == ctx.tenant_id,
                    Booking.tenant_id == ctx.tenant_id,
                    PaymentRecord.yk_payment_id.is_not(None),
                )
            )
            .tuples()
            .all()
        )
    received = sum(p.amount_kop for p in payments.values() if p.id in own)
    refunded = sum(r.amount_kop for r in refunds.values() if r.payment_id in own)
    without_booking = [p for p in payments.values() if p.id not in own]
    return {
        "period": period_label(first, last),
        "received": rub(received),
        "refunded": rub(refunded),
        "net": rub(received - refunded),
        "paid_bookings": len({own[p.id] for p in payments.values() if p.id in own}),
        "unlinked": {
            "label": "Платежи без записи",
            "payments": len(without_booking),
            "received": rub(sum(p.amount_kop for p in without_booking)),
            "refunded": rub(sum(r.amount_kop for r in refunds.values() if r.payment_id not in own)),
        },
    }


async def receipts_for(ctx: ToolContext, args: dict, gateway_for: Callable[[int], YooKassaMCP]) -> dict:
    bid = booking_id(args)
    with ctx.factory() as s:
        b = s.get(Booking, bid)
        if b is None or b.tenant_id != ctx.tenant_id:
            raise ToolInputError("Запись не найдена")
        tz = b.service.tenant.timezone
        payment_ids = list(
            s.scalars(
                select(PaymentRecord.yk_payment_id)
                .where(
                    PaymentRecord.booking_id == bid,
                    PaymentRecord.tenant_id == ctx.tenant_id,
                    PaymentRecord.yk_payment_id.is_not(None),
                )
                .order_by(PaymentRecord.id)
            )
        )
    if not payment_ids:
        return {"booking_id": bid, "receipts": []}
    gw = gateway_for(ctx.tenant_id)
    receipts = {}
    for pid in payment_ids:
        async for item in _pages(lambda cursor, pid=pid: gw.get_receipts(payment_id=pid, cursor=cursor)):
            if item.payment_id in (None, pid) and not item.refund_id:
                receipts[item.id] = item
        refund_ids = {
            r.id
            async for r in _pages(lambda cursor, pid=pid: gw.list_refunds(payment_id=pid, cursor=cursor))
            if r.payment_id == pid
        }
        for rid in sorted(refund_ids):
            async for item in _pages(lambda cursor, rid=rid: gw.get_receipts(refund_id=rid, cursor=cursor)):
                if item.refund_id in (None, rid) and item.payment_id in (None, pid):
                    receipts[item.id] = item
    return {
        "booking_id": bid,
        "receipts": [
            {
                "id": item.id,
                "type": item.type,
                "status": item.status,
                "fiscal_document_number": item.fiscal_document_number,
                "fiscal_storage_number": item.fiscal_storage_number,
                "fiscal_attribute": item.fiscal_attribute,
                "registered": local_label(from_db(item.registered_at), tz) if item.registered_at else None,
            }
            for item in receipts.values()
        ],
    }


def search_clients(s: Session, tenant_id: int, query: Any) -> list[Client]:
    if not isinstance(query, str) or not (value := query.strip()) or len(value) > 128:
        raise ToolInputError("Укажите имя клиента или часть телефона")
    phone = re.sub(r"\D", "", value) if re.fullmatch(r"[+() .\d-]+", value) else ""
    clients = s.scalars(select(Client).where(Client.tenant_id == tenant_id).order_by(Client.id))
    if phone:
        if len(phone) < 3:
            raise ToolInputError("Укажите не меньше трех цифр телефона")
        phone = normalize_phone(value) or phone
        return [c for c in clients if phone in (c.phone or "")]
    words = value.casefold().replace("\u0451", "е").split()
    if not any(letter.isalpha() for letter in value):
        raise ToolInputError("Укажите имя клиента или часть телефона")
    return [c for c in clients if all(w in c.name.casefold().replace("\u0451", "е") for w in words)]


def client_label(client: Client) -> dict:
    return {
        "client_id": client.id,
        "name": client.name or "без имени",
        "phone_last4": client.phone[-4:] if client.phone else None,
    }


def clarify_clients(candidates: list[dict]) -> str:
    labels = [
        f"{c['name']} (телефон оканчивается на {c['phone_last4']})" if c["phone_last4"] else c["name"]
        for c in candidates[:8]
    ]
    suffix = "; есть и другие совпадения" if len(candidates) > 8 else ""
    return (
        "Нашлось несколько клиентов: " + "; ".join(labels) + suffix + ". Уточните телефон или номер записи."
    )


async def find_client(ctx: ToolContext, args: dict) -> dict:
    with ctx.factory() as s:
        t = s.get(Tenant, ctx.tenant_id)
        clients = search_clients(s, t.id, args.get("query"))
        rows = []
        for c in clients[:8]:
            bookings = list(s.scalars(booking_query(t.id).where(Booking.client_id == c.id)))
            rows.append({**client_label(c), "bookings": booking_rows(s, t, bookings)})
        result = {"clients": rows, "matches": len(clients)}
        if len(clients) > 1:
            result["clarification"] = clarify_clients([client_label(c) for c in clients])
        return result


async def list_tasks(ctx: ToolContext, args: dict) -> dict:
    with ctx.factory() as s:
        t = s.get(Tenant, ctx.tenant_id)
        tasks = s.scalars(
            select(OwnerTask)
            .where(
                OwnerTask.tenant_id == t.id,
                OwnerTask.status == "open",
            )
            .order_by(OwnerTask.created_at.desc(), OwnerTask.id.desc())
        )
        return {
            "tasks": [
                {
                    "id": task.id,
                    "kind": task.kind.value,
                    "booking_id": task.booking_id,
                    "text": task.text,
                    "created": local_label(from_db(task.created_at), t.timezone),
                }
                for task in tasks
            ]
        }


PERIOD = {
    "date_from": {"type": "string", "description": "Первая местная дата, YYYY-MM-DD включительно"},
    "date_to": {"type": "string", "description": "Последняя местная дата, YYYY-MM-DD включительно"},
}

CLIENT_QUERY = {"type": "string", "description": "Имя в именительном падеже или часть телефона"}
BOOKING_ID = {"type": "integer", "description": "Номер записи из результатов инструментов"}
SCHEMAS = [
    fn(
        "list_bookings",
        "Действующие записи по дате визита; состоявшиеся отдельно, снятые и отмененные только в итогах",
        PERIOD,
        list(PERIOD),
    ),
    fn(
        "find_client",
        "Найти клиента и его записи по имени или части телефона",
        {"query": CLIENT_QUERY},
        ["query"],
    ),
    fn(
        "list_payments",
        "Платежи по записям с визитом в этот период: кто оплатил, кто не оплатил, суммы и итоги. Неоплаченные проверяет в ЮKassa заново",
        PERIOD,
        list(PERIOD),
    ),
    fn("list_tasks", "Открытые задачи владельца: поздние оплаты, просьбы о возврате, спорные платежи", {}),
    fn(
        "money_summary",
        "Итоги получено, возвращено, за вычетом возвратов и число оплаченных записей за период из ЮKassa. Отдельно операции без записи в общем магазине",
        PERIOD,
        list(PERIOD),
    ),
    fn(
        "receipts_for",
        "Чеки платежей и возвратов по записи из ЮKassa",
        {"booking_id": BOOKING_ID},
        ["booking_id"],
    ),
]

"""Инструменты агента клиента: схемы для модели и исполнение через ядро.

В схемах нет параметра суммы (I3). Цены, суммы и время в результатах считает код.
Каждый вызов открывает короткую сессию базы, модель не держит транзакции.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from bron.core.booking import (
    Booking,
    BookingError,
    BookingStatus,
    Channel,
    available_slots,
    cancel_hold,
    hold_slot,
    reschedule,
)
from bron.core.journal import Conversation, OwnerTask, OwnerTaskKind
from bron.core.models import Client, Service, Tenant
from bron.core.pricing import prepay_amount
from bron.core.refunds import request_cancel
from bron.core.timeutil import from_db, to_db
from bron.core.waitlist import join_waitlist as enqueue

WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
WEEKDAYS_FULL = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
MONTHS = [
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
]
PHONE_RE = re.compile(r"\D")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def rub(kop: int) -> str:
    r = kop / 100
    return (f"{r:,.0f}" if kop % 100 == 0 else f"{r:,.2f}").replace(",", " ") + " ₽"


def normalize_phone(raw: str) -> str | None:
    digits = PHONE_RE.sub("", raw or "")
    if len(digits) == 11 and digits[0] in "78":
        return "7" + digits[1:]
    if len(digits) == 10 and digits[0] == "9":
        return "7" + digits
    return None


def local_label(dt: datetime, tz: str) -> str:
    """«суббота, 6 декабря, 15:00» – агент повторяет эту подпись дословно."""
    loc = dt.astimezone(ZoneInfo(tz))
    return f"{WEEKDAYS_FULL[loc.weekday()]}, {loc.day} {MONTHS[loc.month - 1]}, {loc:%H:%M}"


def local_iso(dt: datetime, tz: str) -> str:
    return dt.astimezone(ZoneInfo(tz)).strftime("%Y-%m-%dT%H:%M")


@dataclass
class ToolContext:
    factory: sessionmaker[Session]
    tenant_id: int
    conversation_id: int
    channel: Channel
    now: Callable[[], datetime]
    # Дополнительные инструменты оплаты регистрируются снаружи.
    extra: dict[str, Callable[[ToolContext, dict[str, Any]], Awaitable[dict[str, Any]]]] = field(
        default_factory=dict
    )
    user_text: str = ""
    initial_booking_id: int | None = None
    card_attempted: bool = False


def _tenant(s: Session, ctx: ToolContext) -> Tenant:
    t = s.get(Tenant, ctx.tenant_id)
    if t is None:
        raise BookingError("no_tenant", "Бизнес не найден")
    return t


def _conv(s: Session, ctx: ToolContext) -> Conversation:
    c = s.get(Conversation, ctx.conversation_id)
    if c is None or c.tenant_id != ctx.tenant_id:
        raise BookingError("no_conversation", "Диалог не найден")
    return c


def _current_booking(s: Session, conv: Conversation) -> Booking | None:
    b = s.get(Booking, conv.booking_id) if conv.booking_id else None
    if b is None or b.client_id != conv.client_id or b.tenant_id != conv.tenant_id:
        return None
    return b


def service_info(svc: Service) -> dict[str, Any]:
    pre = prepay_amount(svc.price_kop, svc.prepay_kind, svc.prepay_value)
    return {
        "service_id": svc.id,
        "name": svc.name,
        "category": svc.category,
        "description": svc.description,
        "duration_min": svc.duration_min,
        "price": ("от " if svc.price_from else "") + rub(svc.price_kop),
        "prepay": rub(pre),
        "pay_on_site": ("от " if svc.price_from else "") + rub(max(0, svc.price_kop - pre)),
        "prepay_is_full_price": pre >= svc.price_kop,
    }


async def find_services(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query") or "").lower().strip()
    with ctx.factory() as s:
        t = _tenant(s, ctx)
        items = [x for x in t.services if x.active]
        if query:
            words = [w for w in re.split(r"\W+", query) if w]
            hit = [
                x
                for x in items
                if any(w in (x.name + " " + x.category + " " + x.description).lower() for w in words)
            ]
            items = hit or items
        return {"services": [service_info(x) for x in items]}


def _parse_day(value: str | None, today: date) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


async def get_slots(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    with ctx.factory() as s:
        t = _tenant(s, ctx)
        svc = s.get(Service, int(args.get("service_id") or 0))
        if svc is None or svc.tenant_id != t.id:
            return {"error": "Нет такой услуги, сначала вызовите find_services"}
        now = ctx.now()
        today = now.astimezone(ZoneInfo(t.timezone)).date()
        d_from = _parse_day(args.get("date_from"), today) or today
        d_to = _parse_day(args.get("date_to"), today) or d_from
        d_to = min(max(d_to, d_from), d_from + timedelta(days=14))
        after = args.get("after") or "00:00"
        before = args.get("before") or "23:59"
        current = None
        if args.get("for_reschedule"):
            conv = s.get(Conversation, ctx.conversation_id)
            if conv is not None and conv.tenant_id == t.id:
                current = _current_booking(s, conv)
            if (
                current is None
                or current.service_id != svc.id
                or current.status not in (BookingStatus.HOLD, BookingStatus.PAID)
                or (
                    current.status is BookingStatus.HOLD
                    and (current.hold_expires_at is None or current.hold_expires_at <= to_db(now))
                )
            ):
                return {"error": "Для переноса нужна действующая бронь на эту услугу"}
        duration = (current.end_at - current.start_at) // timedelta(minutes=1) if current else None
        slots = available_slots(
            s,
            t,
            svc,
            d_from,
            d_to,
            now,
            exclude_booking=current.id if current else None,
            duration_min=duration,
        )
        out = []
        for x in slots:
            if current and x.staff_id != current.staff_id:
                continue
            hm = x.start.astimezone(ZoneInfo(t.timezone)).strftime("%H:%M")
            if after <= hm <= before:
                out.append(
                    {
                        "start": local_iso(x.start, t.timezone),
                        "label": local_label(x.start, t.timezone),
                        "master": x.staff_name,
                    }
                )
        result: dict[str, Any] = {
            "service": svc.name,
            "date_from": d_from.isoformat(),
            "date_to": d_to.isoformat(),
            "slots": out[:12],
            "more": max(0, len(out) - 12),
        }
        if not out:
            # Пустой ответ без причины модель склонна запрашивать снова. Даем часы работы.
            result["working_hours"] = _working_hours(t, svc.id, d_from, d_to)
            result["hint"] = (
                "Свободных окон в этом интервале нет. Не повторяйте тот же запрос: "
                "скажите клиенту и предложите другое время, день или join_waitlist."
            )
        return result


def _working_hours(t: Tenant, service_id: int, d_from: date, d_to: date) -> list[str]:
    out = []
    day = d_from
    while day <= d_to and len(out) < 7:
        spans = sorted(
            {
                (h.start, h.end)
                for st in t.staff
                if st.active and st.does(service_id)
                for h in st.hours
                if h.weekday == day.weekday()
            }
        )
        hours = ", ".join(f"{a:%H:%M}–{b:%H:%M}" for a, b in spans) or "выходной"
        out.append(f"{WEEKDAYS_FULL[day.weekday()]} {day.day} {MONTHS[day.month - 1]}: {hours}")
        day += timedelta(days=1)
    return out


async def set_contact(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    with ctx.factory() as s:
        result = set_contact_in_session(s, ctx, args)
        if result.get("ok"):
            s.commit()
        return result


def set_contact_in_session(s: Session, ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    """Сохраняет контакт в транзакции вызывающего кода."""
    phone = normalize_phone(str(args.get("phone") or "")) if args.get("phone") else None
    email = str(args.get("email") or "").strip() or None
    if args.get("phone") and not phone:
        return {"error": "Телефон не распознан, нужен российский номер из 11 цифр"}
    if email and not EMAIL_RE.match(email):
        return {"error": "Email не распознан"}
    if not (phone or email):
        return {"error": "Нужен телефон или email – на него придет чек"}
    conv = _conv(s, ctx)
    client = None
    if phone:
        client = s.scalars(
            select(Client).where(Client.tenant_id == ctx.tenant_id, Client.phone == phone)
        ).first()
    if client is None and conv.client_id:
        client = s.get(Client, conv.client_id)
    if client is None:
        client = Client(tenant_id=ctx.tenant_id)
        s.add(client)
    if args.get("name"):
        client.name = str(args["name"])[:100]
    if phone:
        client.phone = phone
    if email:
        client.email = email
    if ctx.channel is Channel.TELEGRAM and conv.external_id.isdigit():
        client.telegram_chat_id = int(conv.external_id)
    s.flush()
    conv.client_id = client.id
    return {"ok": True, "name": client.name, "has_phone": bool(client.phone), "has_email": bool(client.email)}


def booking_info(b: Booking, tz: str) -> dict[str, Any]:
    info = {
        "booking_id": b.id,
        "service": b.service.name,
        "service_id": b.service_id,
        "start": local_iso(from_db(b.start_at), tz),
        "label": local_label(from_db(b.start_at), tz),
        "status": b.status.value,
        "price": rub(b.price_kop),
        "prepay": rub(b.prepay_kop),
        "pay_on_site": rub(b.price_kop - b.prepay_kop),
    }
    if b.status is BookingStatus.HOLD and b.hold_expires_at:
        info["hold_until"] = from_db(b.hold_expires_at).astimezone(ZoneInfo(tz)).strftime("%H:%M")
        paid_in_full = b.prepay_kop >= b.price_kop
        info["hold_message"] = f"Держу для вас время до {info['hold_until']}. " + (
            f"Запись подтвердится после оплаты {info['prepay']} – это полная стоимость, на месте платить не нужно."
            if paid_in_full
            else f"Запись подтвердится после предоплаты {info['prepay']}."
        )
    return info


def _dialog_booking_info(s: Session, b: Booking, t: Tenant, ctx: ToolContext) -> dict[str, Any]:
    from bron.core.payments import balance_due, can_use_saved_card

    info = booking_info(b, t.timezone)
    info["pay_on_site"] = rub(balance_due(s, b))
    if ctx.channel in (Channel.CHAT, Channel.TELEGRAM):
        info["can_pay_with_saved_card"] = can_use_saved_card(s, b, ctx.conversation_id)
    return info


def _booking_error(e: BookingError, tz: str) -> dict[str, Any]:
    return {
        "error": e.message,
        "code": e.code,
        "until": e.until,
        "alternatives": [{"start": local_iso(a, tz), "label": local_label(a, tz)} for a in e.alternatives],
    }


def _parse_start(value: Any, tz: str) -> datetime:
    start = datetime.fromisoformat(str(value))
    if start.tzinfo is not None or "T" not in str(value):
        raise ValueError("Время в формате YYYY-MM-DDTHH:MM, местное")
    return start.replace(tzinfo=ZoneInfo(tz))


async def hold(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    with ctx.factory() as s:
        t = _tenant(s, ctx)
        conv = _conv(s, ctx)
        if not conv.client_id:
            return {"error": "Сначала узнайте телефон или email клиента и вызовите set_contact"}
        client = s.get(Client, conv.client_id)
        svc = s.get(Service, int(args.get("service_id") or 0))
        if svc is None or svc.tenant_id != t.id or client is None:
            return {"error": "Нет такой услуги"}
        try:
            start = _parse_start(args.get("start"), t.timezone)
        except ValueError:
            return {"error": "Время в формате YYYY-MM-DDTHH:MM, местное"}
        now = ctx.now()
        try:
            current = _current_booking(s, conv)
            if current and current.status is BookingStatus.HOLD:
                if (
                    current.service_id == svc.id
                    and current.interval.start == start
                    and (current.hold_expires_at and current.hold_expires_at > to_db(now))
                ):
                    return {"ok": True, **_dialog_booking_info(s, current, t, ctx)}
                cancel_hold(s, current, now)
            b = hold_slot(s, tenant=t, service=svc, client=client, start=start, channel=ctx.channel, now=now)
        except BookingError as e:
            return _booking_error(e, t.timezone)
        conv = _conv(s, ctx)
        conv.booking_id = b.id
        s.commit()
        return {"ok": True, **_dialog_booking_info(s, b, t, ctx)}


async def join_waitlist(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    with ctx.factory() as s:
        t = _tenant(s, ctx)
        conv = _conv(s, ctx)
        client = s.get(Client, conv.client_id) if conv.client_id else None
        if client is None:
            return {"error": "Сначала узнайте телефон или email клиента и вызовите set_contact"}
        svc = s.get(Service, int(args.get("service_id") or 0))
        if svc is None or svc.tenant_id != t.id:
            return {"error": "Нет такой услуги"}
        try:
            day = date.fromisoformat(str(args.get("date")))
            time_from = time.fromisoformat(str(args["time_from"])) if args.get("time_from") else None
            time_to = time.fromisoformat(str(args["time_to"])) if args.get("time_to") else None
        except ValueError:
            return {"error": "Дата в формате YYYY-MM-DD, время в формате HH:MM"}
        try:
            entry = enqueue(
                s,
                t,
                svc,
                client,
                day,
                ctx.now(),
                time_from=time_from,
                time_to=time_to,
                conversation_id=conv.id,
            )
        except BookingError as e:
            return _booking_error(e, t.timezone)
        return {"ok": True, "status": entry.status.value, "service": svc.name, "date": entry.date.isoformat()}


async def reschedule_booking(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    with ctx.factory() as s:
        t = _tenant(s, ctx)
        b = _current_booking(s, _conv(s, ctx))
        if b is None:
            return {"error": "Нет действующей брони для переноса"}
        try:
            start = _parse_start(args.get("start"), t.timezone)
        except ValueError:
            return {"error": "Время в формате YYYY-MM-DDTHH:MM, местное"}
        try:
            b = reschedule(s, b, start, ctx.now())
        except BookingError as e:
            return _booking_error(e, t.timezone)
        note = (
            "Предоплата зачтена, повторно платить не нужно"
            if b.status is BookingStatus.PAID
            else "Запись еще не подтверждена: срок удержания прежний, предоплата та же, оплата кнопкой в карточке записи"
        )
        return {"ok": True, **booking_info(b, t.timezone), "note": note}


async def booking_status(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    with ctx.factory() as s:
        t = _tenant(s, ctx)
        conv = _conv(s, ctx)
        b = _current_booking(s, conv)
        if b is None:
            return {"booking": None}
        return {"booking": _dialog_booking_info(s, b, t, ctx)}


async def cancel(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    with ctx.factory() as s:
        t = _tenant(s, ctx)
        conv = _conv(s, ctx)
        b = _current_booking(s, conv)
        if b is None:
            return {"error": "Активной брони нет"}
        try:
            request_cancel(s, b, ctx.now())
        except BookingError as e:
            return {"error": e.message}
        s.commit()
        return {
            "ok": True,
            **booking_info(b, t.timezone),
            "note": "Оплаченную бронь отменяет владелец, решение по предоплате за ним"
            if b.status is BookingStatus.CANCEL_REQUESTED
            else "",
        }


async def handoff(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    with ctx.factory() as s:
        conv = _conv(s, ctx)
        s.add(
            OwnerTask(
                tenant_id=ctx.tenant_id,
                kind=OwnerTaskKind.HANDOFF,
                booking_id=conv.booking_id,
                conversation_id=conv.id,
                text=str(args.get("reason") or "Клиент просит администратора")[:500],
                created_at=to_db(ctx.now()),
            )
        )
        s.commit()
    return {"ok": True, "note": "Владелец получит вопрос и ответит клиенту здесь, в этом чате"}


def fn(
    name: str, description: str, properties: dict[str, Any], required: list[str] | None = None
) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required or []},
        },
    }


BASE_SCHEMAS = [
    fn(
        "find_services",
        "Услуги бизнеса с ценой, длительностью и предоплатой. Вызывайте, чтобы понять, какую услугу хочет клиент.",
        {
            "query": {
                "type": "string",
                "description": "Слова клиента об услуге, например «2D» или «мокрый эффект»",
            }
        },
    ),
    fn(
        "get_slots",
        "Свободные окна на услугу. Других окон не существует – не придумывайте время.",
        {
            "service_id": {"type": "integer"},
            "date_from": {"type": "string", "description": "YYYY-MM-DD, местная дата"},
            "date_to": {"type": "string", "description": "YYYY-MM-DD, не дальше 14 дней от date_from"},
            "after": {"type": "string", "description": "HH:MM, если клиент просит не раньше"},
            "before": {"type": "string", "description": "HH:MM, если клиент просит не позже"},
            "for_reschedule": {
                "type": "boolean",
                "description": "true при подборе нового времени для текущей брони",
            },
        },
        ["service_id", "date_from"],
    ),
    fn(
        "set_contact",
        "Сохранить имя и телефон или email клиента. Нужен до брони: на контакт придет чек.",
        {"name": {"type": "string"}, "phone": {"type": "string"}, "email": {"type": "string"}},
    ),
    fn(
        "hold_slot",
        "Поставить временную бронь на выбранное клиентом окно. Вызывайте только после явного согласия клиента на услугу и время.",
        {
            "service_id": {"type": "integer"},
            "start": {"type": "string", "description": "YYYY-MM-DDTHH:MM из get_slots"},
        },
        ["service_id", "start"],
    ),
    fn("get_booking_status", "Текущая бронь клиента: услуга, время, статус, предоплата.", {}),
    fn(
        "join_waitlist",
        "Добавить клиента в очередь на день, только с его согласия. Сначала сохраните контакт через set_contact.",
        {
            "service_id": {"type": "integer"},
            "date": {"type": "string", "description": "YYYY-MM-DD, местная дата"},
            "time_from": {"type": "string", "description": "HH:MM, не раньше этого времени"},
            "time_to": {"type": "string", "description": "HH:MM, услуга должна закончиться не позже"},
        },
        ["service_id", "date"],
    ),
    fn(
        "reschedule_booking",
        "Перенести текущую бронь на согласованное время, без новой брони и платежа. Услуга не меняется.",
        {"start": {"type": "string", "description": "YYYY-MM-DDTHH:MM из get_slots с for_reschedule=true"}},
        ["start"],
    ),
    fn("cancel_booking", "Отменить бронь клиента по его просьбе.", {}),
    fn(
        "handoff_to_owner",
        "Передать вопрос владельцу, если клиент просит человека или вопрос не про запись.",
        {"reason": {"type": "string"}},
        ["reason"],
    ),
]

BASE_TOOLS: dict[str, Callable[[ToolContext, dict[str, Any]], Awaitable[dict[str, Any]]]] = {
    "find_services": find_services,
    "get_slots": get_slots,
    "set_contact": set_contact,
    "hold_slot": hold,
    "get_booking_status": booking_status,
    "join_waitlist": join_waitlist,
    "reschedule_booking": reschedule_booking,
    "cancel_booking": cancel,
    "handoff_to_owner": handoff,
}

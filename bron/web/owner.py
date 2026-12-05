"""Кабинет владельца: записи, задачи с подтверждением денег, сверка с ЮKassa, журнал ИИ."""

from __future__ import annotations

import secrets
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from bron.agents.tools import local_label
from bron.agents.tools import rub as agent_rub
from bron.core.booking import Booking, BookingStatus
from bron.core.journal import AgentStep, Conversation, OwnerTask, OwnerTaskKind
from bron.core.models import Tenant
from bron.core.payments import PaymentRecord, PaymentStatus
from bron.core.refunds import (
    ReconciliationFlag,
    RefundError,
    _booking_payments,
    reconcile_day,
    refund_payment,
    refund_remaining,
)
from bron.core.timeutil import from_db, to_db, utcnow
from bron.services import Services
from bron.web.routes import templates
from bron.yookassa.errors import YooKassaError

router = APIRouter()

STATUS_RU = {
    "hold": "ждет оплаты",
    "paid": "оплачена",
    "expired": "снята без оплаты",
    "cancelled": "отменена",
    "cancel_requested": "клиент просит отмену",
    "refunded": "возврат",
    "done": "визит состоялся",
}
MONEY_TASKS = (OwnerTaskKind.REFUND_REQUEST, OwnerTaskKind.LATE_PAYMENT, OwnerTaskKind.SUPERSEDED_PAYMENT)
TASK_RU = {
    "refund_request": "Отмена оплаченной записи",
    "late_payment": "Оплата пришла после снятия брони",
    "superseded_payment": "Оплачена старая ссылка",
    "handoff": "Клиент просит человека",
}
FLAG_RU = {
    "missing_booking": "платеж без записи в «Брони»",
    "booking_not_paid": "в ЮKassa оплачено, запись не оплачена",
    "amount_mismatch": "сумма не совпадает",
    "missing_succeeded_payment": "запись оплачена, а в ЮKassa оплаты нет",
}
STEP_RU = {
    "find_services": "подобрал услугу",
    "get_slots": "проверил свободные окна",
    "set_contact": "записал контакт",
    "hold_slot": "поставил бронь",
    "get_payment_link": "выдал ссылку ЮKassa",
    "check_payment": "проверил оплату в ЮKassa",
    "get_booking_status": "проверил статус брони",
    "cancel_booking": "отменил бронь",
    "reschedule_booking": "перенес запись",
    "join_waitlist": "поставил в очередь",
    "get_waitlist_status": "проверил заявку в очереди",
    "cancel_waitlist": "отменил заявку в очереди",
    "handoff_to_owner": "передал вопрос вам",
    "pay_with_saved_card": "списал предоплату с сохраненной карты",
    "get_balance_link": "выдал ссылку на остаток",
}
# Вызовы MCP ЮKassa, записанные клиентом ЮKassa бизнеса.
YOOKASSA_STEP_RU = {
    "create_payment": "создал платеж с чеком",
    "get_payment": "проверил статус платежа",
    "get_payments": "сверил платежи",
    "create_refund": "оформил возврат с чеком",
    "get_refund": "проверил статус возврата",
    "get_refunds": "сверил возвраты",
    "get_receipts": "проверил чеки",
    "payment_succeeded": "оплата {amount} прошла, запись №{booking} подтверждена",
    "refund_succeeded": "возврат {amount} прошел по записи №{booking}",
}
# События по ответу ЮKassa: какой вызов их показал.
YOOKASSA_EVENT_TOOL = {
    "payment_succeeded": "get_payment → succeeded",
    "refund_succeeded": "refund → succeeded",
}
# Инструменты помощника владельца: в журнале подписаны отдельно от ИИ-администратора клиентов.
OWNER_STEP_RU = {
    "list_bookings": "посмотрел записи",
    "find_client": "нашел клиента",
    "list_payments": "проверил оплаты в ЮKassa",
    "list_tasks": "посмотрел задачи",
    "money_summary": "посчитал деньги по ЮKassa",
    "receipts_for": "проверил чеки в ЮKassa",
    "propose_refund": "подготовил возврат на подтверждение",
    "propose_cancel_booking": "подготовил отмену на подтверждение",
    "propose_time_off": "подготовил закрытие времени на подтверждение",
}


class RefundIn(BaseModel):
    amount_rub: int | None = Field(default=None, ge=1)
    amount_kop: int | None = Field(default=None, ge=1, strict=True)
    payment_id: int | None = Field(default=None, ge=1, lt=2**63, strict=True)
    expected_remaining_kop: int | None = Field(default=None, ge=1, strict=True)


def _tenant(services: Services, slug: str, key: str | None) -> Tenant:
    with services.factory() as s:
        t = s.scalars(select(Tenant).where(Tenant.slug == slug)).first()
        if (
            t is None
            or not key
            or not t.owner_secret
            or not secrets.compare_digest(t.owner_secret.encode(), key.encode())
        ):
            raise HTTPException(403, "Нет доступа к кабинету")
        s.expunge(t)
        return t


@router.get("/owner/{slug}", response_class=HTMLResponse)
def owner_page(request: Request, slug: str) -> HTMLResponse:
    services: Services = request.app.state.services
    # Страница – только оболочка. Ключ проверяет каждый запрос API, после первого входа он хранится
    # в sessionStorage вкладки, а из адресной строки убирается.
    with services.factory() as s:
        t = s.scalars(select(Tenant).where(Tenant.slug == slug)).first()
        if t is None:
            raise HTTPException(404, "Бизнес не найден")
        s.expunge(t)
    base = services.settings.public_url.rstrip("/")
    return templates.TemplateResponse(
        request,
        "owner.html",
        {
            "t": t,
            "page_url": f"{base}/t/{t.slug}",
            "mcp_url": f"{base}/t/{t.slug}/mcp",
            "test_mode": services.test_mode(t),
        },
    )


def rub(kop: int) -> str:
    return agent_rub(kop).replace(".", ",")


def _phone(p: str | None) -> str:
    if p and len(p) == 11 and p.isdigit():
        return f"+7 {p[1:4]} {p[4:7]}-{p[7:9]}-{p[9:]}"
    return p or ""


def _booking_row(b: Booking, tz: str, paid_kop: int = 0) -> dict[str, Any]:
    return {
        "id": b.id,
        "service": b.service.name,
        "label": local_label(from_db(b.start_at), tz),
        "start": from_db(b.start_at).astimezone(ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M"),
        "status": b.status.value,
        "status_ru": STATUS_RU.get(b.status.value, b.status.value),
        "client": b.client.name or "без имени",
        "phone": _phone(b.client.phone) or b.client.email or "",
        "price": rub(b.price_kop),
        "prepay": rub(b.prepay_kop),
        "paid": rub(paid_kop) if paid_kop else "",
        "channel": b.channel.value,
    }


@router.get("/api/owner/{slug}/state")
def owner_state(request: Request, slug: str, x_owner_key: str = Header(default="")) -> dict[str, Any]:
    services: Services = request.app.state.services
    t = _tenant(services, slug, x_owner_key)
    now = utcnow()
    tz = t.timezone
    with services.factory() as s:
        start = datetime.combine(now.astimezone(ZoneInfo(tz)).date(), datetime.min.time(), ZoneInfo(tz))
        bookings = list(
            s.scalars(
                select(Booking)
                .where(
                    Booking.tenant_id == t.id,
                    Booking.start_at >= to_db(start),
                    Booking.start_at < to_db(start + timedelta(days=14)),
                    Booking.status.in_(
                        (
                            BookingStatus.HOLD,
                            BookingStatus.PAID,
                            BookingStatus.CANCEL_REQUESTED,
                            BookingStatus.DONE,
                        )
                    ),
                )
                .order_by(Booking.start_at)
            )
        )
        payments = list(
            s.scalars(
                select(PaymentRecord).where(PaymentRecord.booking_id.in_([b.id for b in bookings] or [0]))
            )
        )
        paid_by_booking: dict[int, int] = {}
        for p in payments:
            if p.status is PaymentStatus.SUCCEEDED and not p.superseded:
                paid_by_booking[p.booking_id] = paid_by_booking.get(p.booking_id, 0) + p.amount_kop
        tasks = list(
            s.scalars(
                select(OwnerTask)
                .where(OwnerTask.tenant_id == t.id, OwnerTask.status == "open")
                .order_by(OwnerTask.created_at.desc())
            )
        )
        task_rows = []
        for task in tasks:
            b = s.get(Booking, task.booking_id) if task.booking_id else None
            if b is not None and b.tenant_id != t.id:
                b = None
            refund = None
            if b is not None and (rec := _refund_target(s, task, b)) is not None:
                remaining = refund_remaining(s, rec)
                if remaining > 0:
                    refund = {"payment_id": rec.id, "amount_kop": remaining, "amount": rub(remaining)}
            task_rows.append(
                {
                    "id": task.id,
                    "kind": task.kind.value,
                    "title": TASK_RU.get(task.kind.value, task.kind.value),
                    "text": task.text,
                    "created": from_db(task.created_at).astimezone(ZoneInfo(tz)).strftime("%d.%m %H:%M"),
                    "booking": _booking_row(b, tz) if b else None,
                    "refund": refund,
                    "can_reply": _reply_target(s, task, t.id) is not None,
                }
            )
        steps = list(
            s.scalars(
                select(AgentStep)
                .where(AgentStep.tenant_id == t.id, AgentStep.kind.in_(("tool", "mcp", "yookassa")))
                .order_by(AgentStep.id.desc())
                .limit(300)
            )
        )
        step_rows: list[dict] = []
        previous_key = None
        for x in steps:
            yk_detail = (x.detail or {}) if x.kind == "yookassa" else {}
            row = {
                "time": from_db(x.created_at).astimezone(ZoneInfo(tz)).strftime("%H:%M:%S"),
                "who": "ИИ-помощник покупателя через\u00a0MCP"
                if x.kind == "mcp"
                else "MCP\u00a0ЮKassa"
                if x.kind == "yookassa"
                else "Помощник владельца"
                if x.name in OWNER_STEP_RU
                else "ИИ-администратор",
                "what": YOOKASSA_STEP_RU.get(x.name, x.name).format(
                    amount=rub(yk_detail.get("amount_kop", 0)),
                    booking=yk_detail.get("booking_id", ""),
                )
                if x.kind == "yookassa"
                else OWNER_STEP_RU.get(x.name) or STEP_RU.get(x.name, x.name),
                "tool": YOOKASSA_EVENT_TOOL.get(x.name, x.name),
                "ok": x.ok,
                "count": 1,
            }
            for field in ("payment_id", "booking_id"):
                if field in yk_detail:
                    row[field] = yk_detail[field]
            # Сворачиваем соседние повторы одного вызова, не смешивая платежи и записи.
            key = tuple(row.get(field) for field in ("who", "tool", "ok", "payment_id", "booking_id", "what"))
            if key == previous_key:
                step_rows[-1]["count"] += 1
                continue
            if len(step_rows) == 40:
                break
            step_rows.append(row)
            previous_key = key
        paid_today = [b for b in bookings if b.status is BookingStatus.PAID]
        return {
            "name": t.name,
            "today": start.strftime("%Y-%m-%d"),
            "bookings": [_booking_row(b, tz, paid_by_booking.get(b.id, 0)) for b in bookings],
            "tasks": task_rows,
            "steps": step_rows,
            "stats": {
                "upcoming": len(bookings),
                "paid": len(paid_today),
                "hold": sum(1 for b in bookings if b.status is BookingStatus.HOLD),
                "prepaid_sum": rub(sum(b.prepay_kop for b in paid_today)),
            },
        }


def _refund_target(s: Session, task: OwnerTask, b: Booking) -> PaymentRecord | None:
    if task.kind not in MONEY_TASKS or b.tenant_id != task.tenant_id:
        return None
    if task.payment_id:
        rec = s.get(PaymentRecord, task.payment_id)
    elif task.kind is OwnerTaskKind.REFUND_REQUEST:
        # В старой задаче без номера нельзя выбирать произвольный платеж записи.
        candidates = _booking_payments(s, b)
        rec = candidates[0] if len(candidates) == 1 else None
    else:
        return None
    if (
        rec is not None
        and rec.tenant_id == task.tenant_id
        and rec.booking_id == b.id
        and rec.status is PaymentStatus.SUCCEEDED
        and rec.yk_payment_id
    ):
        return rec
    return None


@router.post("/api/owner/{slug}/tasks/{task_id}/refund")
async def owner_refund(
    request: Request, slug: str, task_id: int, body: RefundIn, x_owner_key: str = Header(default="")
) -> dict[str, Any]:
    """Возврат только по нажатию владельца (I4). Сумму модель не задает."""
    services: Services = request.app.state.services
    t = _tenant(services, slug, x_owner_key)
    with services.factory() as s:
        task = s.get(OwnerTask, task_id)
        if task is None or task.tenant_id != t.id or task.status != "open" or task.booking_id is None:
            raise HTTPException(404, "Задача не найдена")
        b = s.get(Booking, task.booking_id)
        rec = _refund_target(s, task, b) if b else None
        if rec is None:
            raise HTTPException(409, "Для этой задачи не найден подтвержденный платеж")
        if body.payment_id is not None and body.payment_id != rec.id:
            raise HTTPException(409, "Платеж в задаче изменился. Проверьте задачу и подтвердите заново")
        if body.amount_kop is not None and body.amount_rub is not None:
            raise HTTPException(422, "Укажите сумму возврата только один раз")
        amount = body.amount_kop if body.amount_rub is None else body.amount_rub * 100
        if task.payment_id is None:
            task.payment_id = rec.id
        try:
            refund = await refund_payment(
                s,
                services.gateway(t.id),
                rec,
                amount,
                utcnow(),
                f"Решение владельца по задаче №{task.id}",
                expected_remaining_kop=body.expected_remaining_kop,
            )
        except (RefundError, YooKassaError) as e:
            raise HTTPException(409, getattr(e, "message", None) or str(e)) from e
        return {
            "status": refund.status.value,
            "amount": rub(refund.amount_kop),
            "yk_refund_id": refund.yk_refund_id,
        }


def _reply_target(s: Session, task: OwnerTask, tenant_id: int) -> Conversation | None:
    # Ответ доходит до клиента только в веб-чате: там он увидит его в истории.
    conv = s.get(Conversation, task.conversation_id) if task.conversation_id else None
    return conv if conv is not None and conv.tenant_id == tenant_id and conv.channel == "chat" else None


class ReplyIn(BaseModel):
    text: str = Field(min_length=1, max_length=1000)


@router.post("/api/owner/{slug}/tasks/{task_id}/reply")
def owner_reply(
    request: Request, slug: str, task_id: int, body: ReplyIn, x_owner_key: str = Header(default="")
) -> dict[str, str]:
    """Ответ владельца уходит в чат клиента, из которого пришла задача, и закрывает задачу."""
    services: Services = request.app.state.services
    t = _tenant(services, slug, x_owner_key)
    text = body.text.strip()
    if not text:
        raise HTTPException(422, "Напишите ответ")
    with services.factory() as s:
        task = s.get(OwnerTask, task_id)
        if task is None or task.tenant_id != t.id:
            raise HTTPException(404, "Задача не найдена")
        conv = _reply_target(s, task, t.id)
        if conv is None:
            raise HTTPException(409, "У этой задачи нет диалога с клиентом")
        now = to_db(utcnow())
        conv.messages = [*(conv.messages or []), {"role": "assistant", "content": f"{t.name}: {text}"}]
        conv.updated_at = now
        task.status = "done"
        task.resolved_at = now
        s.commit()
    return {"status": "sent"}


@router.post("/api/owner/{slug}/tasks/{task_id}/dismiss")
def owner_dismiss(
    request: Request, slug: str, task_id: int, x_owner_key: str = Header(default="")
) -> dict[str, str]:
    services: Services = request.app.state.services
    t = _tenant(services, slug, x_owner_key)
    with services.factory() as s:
        task = s.get(OwnerTask, task_id)
        if task is None or task.tenant_id != t.id:
            raise HTTPException(404, "Задача не найдена")
        task.status = "dismissed"
        task.resolved_at = to_db(utcnow())
        s.commit()
    return {"status": "dismissed"}


@router.get("/api/owner/{slug}/reconcile")
async def owner_reconcile(
    request: Request, slug: str, day: str = "", x_owner_key: str = Header(default="")
) -> dict[str, Any]:
    services: Services = request.app.state.services
    t = _tenant(services, slug, x_owner_key)
    try:
        d = date.fromisoformat(day) if day else utcnow().astimezone(ZoneInfo(t.timezone)).date()
    except ValueError as e:
        raise HTTPException(422, "Дата в формате YYYY-MM-DD") from e
    with services.factory() as s:
        try:
            rec = await reconcile_day(s, services.gateway(t.id), t, d, t.timezone)
        except YooKassaError as e:
            raise HTTPException(502, "ЮKassa не ответила, попробуйте еще раз") from e
        own = {
            p.yk_payment_id
            for p in s.scalars(select(PaymentRecord).where(PaymentRecord.tenant_id == t.id))
            if p.yk_payment_id
        }
        other = {
            p.yk_payment_id
            for p in s.scalars(select(PaymentRecord).where(PaymentRecord.tenant_id != t.id))
            if p.yk_payment_id
        }
        ranked_rows = []
        for r in rec.rows:
            if r.yk_payment_id in other and r.yk_payment_id not in own:
                continue  # операция другого бизнеса на общем тестовом магазине стенда
            priority = (
                0
                if ReconciliationFlag.MISSING_BOOKING in r.flags
                or ReconciliationFlag.AMOUNT_MISMATCH in r.flags
                else 1
                if r.flags
                else 2
            )
            row = {
                "kind": {"payment": "оплата", "refund": "возврат", "booking": "запись"}[r.kind],
                "booking_id": r.booking_id,
                "status": r.status or "",
                "amount": rub(r.amount_kop) if r.amount_kop else "",
                "time": from_db(r.created_at).astimezone(ZoneInfo(t.timezone)).strftime("%H:%M")
                if r.created_at
                else "",
                "flags": [FLAG_RU.get(f.value, f.value) for f in r.flags],
                "local_amount": rub(r.local_amount_kop)
                if ReconciliationFlag.AMOUNT_MISMATCH in r.flags and r.local_amount_kop is not None
                else "",
            }
            ranked_rows.append((priority, row))
        ranked_rows.sort(key=lambda item: (item[0], item[1]["time"]))
        rows = [row for _, row in ranked_rows]
        return {
            "day": d.isoformat(),
            "received": rub(rec.received_kop),
            "refunded": rub(rec.refunded_kop),
            "net": rub(rec.net_kop),
            "rows": rows,
            "issues": sum(1 for r in rows if r["flags"]),
        }

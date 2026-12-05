"""Проверка черновиков и исполнение действий только после решения владельца."""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import and_, case, or_, select, update
from sqlalchemy.orm import Session

from bron.agents.client import tidy
from bron.agents.owner_tools import (
    BOOKING_ID,
    CLIENT_QUERY,
    ToolInputError,
    booking_id,
    booking_query,
    clarify_clients,
    client_label,
    day_label,
    search_clients,
)
from bron.agents.tools import ToolContext, fn, local_label, rub
from bron.core.booking import Booking, BookingError, BookingStatus, _booking_lock, cancel_hold
from bron.core.journal import (
    OwnerProposal,
    OwnerTask,
    OwnerTaskKind,
    append_owner_messages,
)
from bron.core.journal import (
    OwnerProposalKind as Kind,
)
from bron.core.journal import (
    OwnerProposalStatus as Status,
)
from bron.core.models import Staff, Tenant, TimeOff, WorkingHours
from bron.core.payments import PaymentPurpose, PaymentRecord
from bron.core.refunds import RefundError, RefundStatus, _booking_payments, refund_payment, refund_remaining
from bron.core.timeutil import from_db, to_db
from bron.yookassa.errors import YooKassaError

TTL = timedelta(minutes=10)


class ProposalNotFound(Exception):
    pass


def proposal_view(p: OwnerProposal) -> dict:
    return {"id": p.id, "kind": p.kind.value, "summary": p.summary, "status": p.status.value}


def _proposed(tenant_id: int, now: datetime):
    return select(OwnerProposal).where(
        OwnerProposal.tenant_id == tenant_id,
        OwnerProposal.status == Status.PROPOSED,
        OwnerProposal.created_at > to_db(now - TTL),
    )


def open_proposals(s: Session, tenant_id: int, now: datetime) -> list[dict]:
    return [proposal_view(p) for p in s.scalars(_proposed(tenant_id, now).order_by(OwnerProposal.id))]


def _propose(s: Session, ctx: ToolContext, kind: Kind, payload: dict, summary: str) -> dict:
    # Под блокировкой повтор того же черновика в диалоге не создает вторую кнопку.
    summary = tidy(summary)
    now = ctx.now()
    s.execute(update(Tenant).where(Tenant.id == ctx.tenant_id).values(id=Tenant.id))
    for p in s.scalars(
        _proposed(ctx.tenant_id, now).where(
            OwnerProposal.conversation_id == ctx.conversation_id,
            OwnerProposal.kind == kind,
        )
    ):
        if p.payload == payload and p.summary == summary:
            return {"proposal": proposal_view(p)}
    p = OwnerProposal(
        tenant_id=ctx.tenant_id,
        conversation_id=ctx.conversation_id,
        kind=kind,
        payload=payload,
        summary=summary,
        status=Status.PROPOSED,
        created_at=to_db(now),
    )
    s.add(p)
    s.commit()
    return {"proposal": proposal_view(p)}


def _staff_ids(s: Session, tenant_id: int) -> list[int]:
    return list(
        s.scalars(
            select(Staff.id).where(Staff.tenant_id == tenant_id, Staff.active.is_(True)).order_by(Staff.id)
        )
    )


def _overlaps(
    s: Session, tenant_id: int, staff_ids: list[int], start: datetime, end: datetime, now: datetime
):
    return list(
        s.scalars(
            booking_query(tenant_id).where(
                Booking.staff_id.in_(staff_ids),
                Booking.start_at < end,
                Booking.end_at > start,
                or_(
                    Booking.status == BookingStatus.PAID,
                    and_(Booking.status == BookingStatus.HOLD, Booking.hold_expires_at > to_db(now)),
                ),
            )
        )
    )


def _booking_label(b: Booking, tz: str) -> str:
    return f"запись №{b.id}: {b.client.name or 'без имени'}, {b.service.name}, {local_label(from_db(b.start_at), tz)}"


def _closing_time(s: Session, staff_ids: list[int], day: date) -> time | None:
    hours = s.scalars(
        select(WorkingHours.end).where(
            WorkingHours.staff_id.in_(staff_ids), WorkingHours.weekday == day.weekday()
        )
    )
    return max(hours, default=None)


def _interval(s: Session, args: dict, tz: str, staff_ids: list[int]) -> tuple[date, datetime, datetime]:
    try:
        raw_day, raw_start = (str(args[k]) for k in ("date", "time_from"))
        raw_end = args.get("time_to")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_day) or not re.fullmatch(r"\d{2}:\d{2}", raw_start):
            raise ValueError
        day = date.fromisoformat(raw_day)
        zone = ZoneInfo(tz)
        start_time = time.fromisoformat(raw_start)
        if raw_end is None:
            end_time = _closing_time(s, staff_ids, day)
            if end_time is None or end_time <= start_time:
                raise ToolInputError(
                    f"{day_label(day)} после {start_time:%H:%M} нет рабочего времени для закрытия"
                )
        else:
            if not re.fullmatch(r"\d{2}:\d{2}", str(raw_end)):
                raise ValueError
            end_time = time.fromisoformat(raw_end)
        start = datetime.combine(day, start_time, zone)
        end = datetime.combine(day, end_time, zone)
        for dt in (start, end):
            if dt.replace(fold=1).utcoffset() != dt.utcoffset():
                raise ValueError
        if start >= end:
            raise ValueError
        return day, start, end
    except (KeyError, ValueError, OverflowError) as exc:
        raise ToolInputError(
            "Укажите местную дату YYYY-MM-DD и один интервал HH:MM–HH:MM в пределах дня"
        ) from exc


async def propose_time_off(ctx: ToolContext, args: dict) -> dict:
    with ctx.factory() as s:
        t = s.get(Tenant, ctx.tenant_id)
        staff_ids = _staff_ids(s, t.id)
        if not staff_ids:
            raise ToolInputError("Нет действующих мастеров")
        day, start, end = _interval(s, args, t.timezone, staff_ids)
        now = ctx.now()
        if end <= now:
            raise ToolInputError("Этот интервал уже прошел")
        start_db, end_db = to_db(start), to_db(end)
        conflicts = _overlaps(s, t.id, staff_ids, start_db, end_db, now)
        reason = tidy(str(args.get("reason") or "Занято по решению владельца").strip()[:300])
        until_close = args.get("time_to") is None
        suffix = " (до конца рабочего дня)" if until_close else ""
        summary = f"Закрыть {day_label(day)} с {start:%H:%M} до {end:%H:%M}{suffix} для всех мастеров."
        if conflicts:
            summary += (
                " Нужно будет перенести: " + "; ".join(_booking_label(b, t.timezone) for b in conflicts) + "."
            )
        else:
            summary += " Действующих записей в это время нет."
        return _propose(
            s,
            ctx,
            Kind.TIME_OFF,
            {
                "start": start_db.isoformat(),
                "end": end_db.isoformat(),
                "staff_ids": staff_ids,
                "reason": reason,
                "until_close": until_close,
            },
            summary,
        )


def _apply_time_off(s: Session, p: OwnerProposal, now: datetime) -> str:
    start, end = (datetime.fromisoformat(p.payload[x]) for x in ("start", "end"))
    if end <= to_db(now):
        raise ToolInputError("Интервал уже прошел")
    staff_ids = _staff_ids(s, p.tenant_id)
    if staff_ids != p.payload["staff_ids"]:
        raise ToolInputError("Список мастеров изменился. Попросите подготовить новое предложение")
    t = s.get(Tenant, p.tenant_id)
    local_end = from_db(end).astimezone(ZoneInfo(t.timezone))
    if p.payload.get("until_close") and _closing_time(s, staff_ids, local_end.date()) != local_end.time():
        raise ToolInputError("График изменился. Попросите подготовить новое предложение")
    conflicts = _overlaps(s, p.tenant_id, staff_ids, start, end, now)
    for sid in staff_ids:
        s.add(
            TimeOff(
                tenant_id=p.tenant_id, staff_id=sid, start_at=start, end_at=end, reason=p.payload["reason"]
            )
        )
    for b in conflicts:
        s.add(
            OwnerTask(
                tenant_id=p.tenant_id,
                booking_id=b.id,
                kind=OwnerTaskKind.HANDOFF,
                text=tidy(f"Перенесите запись: {_booking_label(b, t.timezone)} – мастер занят."),
                created_at=to_db(now),
            )
        )
    result = f"Время закрыто: {local_label(from_db(start), t.timezone)}–{local_end:%H:%M}."
    if conflicts:
        result += " Созданы задачи на перенос: " + ", ".join(f"№{b.id}" for b in conflicts) + "."
    return result


def _own_booking(s: Session, tenant_id: int, bid: int) -> Booking:
    b = s.get(Booking, bid)
    if b is None or b.tenant_id != tenant_id:
        raise ToolInputError("Запись не найдена")
    return b


def _prepayments(s: Session, b: Booking) -> list[PaymentRecord]:
    return [
        p
        for p in _booking_payments(s, b)
        if p.yk_payment_id and p.purpose in (PaymentPurpose.PREPAY, PaymentPurpose.REPEAT)
    ]


def _refund_choice(s: Session, bookings: list[Booking], tz: str) -> tuple[Booking, PaymentRecord, int] | dict:
    choices = []
    for b in bookings:
        for p in _prepayments(s, b):
            if (remaining := refund_remaining(s, p)) > 0:
                choices.append((b, p, remaining))
    if not choices:
        raise ToolInputError("Нет подтвержденной предоплаты с доступным остатком")
    if len(choices) > 1:
        candidates = [
            {"booking_id": b.id, "record": _booking_label(b, tz), "available": rub(kop)}
            for b, _, kop in choices
        ]
        if len({b.id for b, _, _ in choices}) < len(choices):
            text = "Найдено несколько предоплат по одной записи. Уточните платеж в кабинете владельца."
        else:
            text = (
                "Найдено несколько предоплат: "
                + "; ".join(c["record"] for c in candidates[:8])
                + ". Уточните номер записи."
            )
        return {"error": "Неоднозначная предоплата", "candidates": candidates[:8], "clarification": text}
    return choices[0]


def _amount_kop(args: dict, remaining: int) -> int:
    raw = args.get("amount_rub")
    if raw is None:
        return remaining
    if type(raw) not in (int, float):
        raise ToolInputError("Введите сумму в рублях с точностью до копеек")
    rubles = Decimal(str(raw))
    if not rubles.is_finite() or not 0 < rubles <= Decimal(remaining) / 100:
        raise ToolInputError(f"Сумма возврата должна быть больше нуля и не превышать {rub(remaining)}")
    kop = rubles * 100
    if kop != kop.to_integral_value():
        raise ToolInputError("Введите сумму в рублях с точностью до копеек")
    return int(kop)


async def propose_refund(ctx: ToolContext, args: dict) -> dict:
    with ctx.factory() as s:
        t = s.get(Tenant, ctx.tenant_id)
        if args.get("booking_id") is not None and args.get("query") is not None:
            raise ToolInputError("Укажите либо номер записи, либо клиента")
        if args.get("booking_id") is not None:
            bookings = [_own_booking(s, t.id, booking_id(args))]
        else:
            clients = search_clients(s, t.id, args.get("query"))
            if not clients:
                raise ToolInputError("Клиент не найден")
            if len(clients) > 1:
                candidates = [client_label(c) for c in clients]
                return {
                    "error": "Найдено несколько клиентов",
                    "candidates": candidates[:8],
                    "clarification": clarify_clients(candidates),
                }
            bookings = list(s.scalars(booking_query(t.id).where(Booking.client_id == clients[0].id)))
        choice = _refund_choice(s, bookings, t.timezone)
        if isinstance(choice, dict):
            return choice
        b, p, remaining = choice
        amount = _amount_kop(args, remaining)
        summary = f"Вернуть {rub(amount)} из предоплаты ({_booking_label(b, t.timezone)})."
        if b.status in (BookingStatus.PAID, BookingStatus.CANCEL_REQUESTED):
            summary += " При полном возврате всех оплат запись перестанет быть активной."
        return _propose(
            s, ctx, Kind.REFUND, {"booking_id": b.id, "payment_id": p.id, "amount_kop": amount}, summary
        )


def _check_cancellable(s: Session, b: Booking, now: datetime) -> None:
    if (
        b.status != BookingStatus.HOLD
        or b.hold_expires_at is None
        or b.hold_expires_at <= to_db(now)
        or _booking_payments(s, b)
    ):
        raise ToolInputError("Отменить этим действием можно только действующую неоплаченную бронь")


async def propose_cancel_booking(ctx: ToolContext, args: dict) -> dict:
    with ctx.factory() as s:
        b = _own_booking(s, ctx.tenant_id, booking_id(args))
        t = s.get(Tenant, ctx.tenant_id)
        _check_cancellable(s, b, ctx.now())
        return _propose(
            s,
            ctx,
            Kind.CANCEL_BOOKING,
            {"booking_id": b.id},
            f"Отменить неоплаченную бронь ({_booking_label(b, t.timezone)}).",
        )


def _apply_cancel(s: Session, p: OwnerProposal, now: datetime) -> str:
    b = _own_booking(s, p.tenant_id, p.payload["booking_id"])
    _check_cancellable(s, b, now)
    cancel_hold(s, b, now, unpaid_only=True, commit=False)
    return f"Неоплаченная бронь №{b.id} отменена."


async def _apply_refund(s: Session, p: OwnerProposal, now: datetime, gateway_for) -> str:
    b = _own_booking(s, p.tenant_id, p.payload["booking_id"])
    rec = next((rec for rec in _prepayments(s, b) if rec.id == p.payload["payment_id"]), None)
    if rec is None:
        raise ToolInputError("Предоплата больше не подходит для возврата")
    try:
        r = await refund_payment(
            s,
            gateway_for(p.tenant_id),
            rec,
            p.payload["amount_kop"],
            now,
            f"Решение владельца по предложению №{p.id}",
        )
    except RefundError as exc:
        if exc.code in ("refund_limit", "unknown", "not_paid"):
            raise ToolInputError(exc.message) from exc
        raise ToolInputError("ЮKassa не приняла возврат. Проверьте состояние платежа") from exc
    except YooKassaError as exc:
        raise ToolInputError(
            "Не удалось подтвердить результат в ЮKassa. Проверьте состояние, не повторяя возврат"
        ) from exc
    if r.status == RefundStatus.CANCELED:
        raise ToolInputError("ЮKassa отклонила возврат")
    if r.status == RefundStatus.PENDING:
        return f"Возврат {rub(r.amount_kop)} по записи №{b.id}: результат уточняется в ЮKassa. Не повторяйте действие."
    return f"ЮKassa подтвердила возврат {rub(r.amount_kop)} по записи №{b.id}."


def _finish(s: Session, p: OwnerProposal, now: datetime, status: Status, result: str) -> dict:
    p.status = status
    p.result = tidy(result)
    append_owner_messages(s, p.conversation_id, p.tenant_id, now, {"role": "assistant", "content": p.result})
    s.commit()
    return {**proposal_view(p), "result": p.result}


async def decide_proposal(
    factory, gateway_for, tenant_id: int, proposal_id: int, now: datetime, *, confirm: bool
):
    expired = OwnerProposal.created_at <= to_db(now - TTL)
    scope = (OwnerProposal.id == proposal_id, OwnerProposal.tenant_id == tenant_id)
    if not 0 < proposal_id < 2**63:
        raise ProposalNotFound
    with factory() as s:
        changed = s.scalar(
            update(OwnerProposal)
            .where(*scope, OwnerProposal.status == Status.PROPOSED)
            .values(
                status=case(
                    (expired, Status.FAILED.name),
                    else_=(Status.CONFIRMED if confirm else Status.REJECTED).name,
                ),
                decided_at=to_db(now),
            )
            .returning(OwnerProposal.id)
        )
        p = s.scalar(select(OwnerProposal).where(*scope))
        if p is None:
            raise ProposalNotFound
        if changed is None:
            return {**proposal_view(p), "result": p.result}
        if p.status == Status.FAILED:
            return _finish(
                s, p, now, Status.FAILED, f"Предложение №{p.id} просрочено. Попросите подготовить новое."
            )
        if p.status == Status.REJECTED:
            return _finish(
                s, p, now, Status.REJECTED, f"Предложение №{p.id} отклонено. Ничего не изменилось."
            )
        # Только победитель перехода proposed → confirmed доходит до исполнения.
        s.commit()
    try:
        if p.kind == Kind.REFUND:
            with factory() as s:
                p = s.scalars(select(OwnerProposal).where(*scope)).one()
                result = await _apply_refund(s, p, now, gateway_for)
                return _finish(s, p, now, Status.CONFIRMED, result)
        with _booking_lock, factory() as s:
            # Тот же порядок блокировок, что у hold и переноса. Сначала право записи, потом перечитываем брони.
            s.execute(update(OwnerProposal).where(*scope).values(id=OwnerProposal.id))
            p = s.scalars(select(OwnerProposal).where(*scope)).one()
            action = _apply_time_off if p.kind == Kind.TIME_OFF else _apply_cancel
            return _finish(s, p, now, Status.CONFIRMED, action(s, p, now))
    except (ToolInputError, BookingError) as exc:
        error = str(exc)
    except Exception:
        error = "Результат не подтвержден. Проверьте состояние в кабинете перед повтором"
    with factory() as s:
        p = s.scalars(select(OwnerProposal).where(*scope)).one()
        return _finish(s, p, now, Status.FAILED, f"Предложение №{p.id}: {error}.")


PROPOSAL_TOOLS = {
    "propose_time_off": propose_time_off,
    "propose_refund": propose_refund,
    "propose_cancel_booking": propose_cancel_booking,
}
PROPOSAL_SCHEMAS = [
    fn(
        "propose_refund",
        "Подготовить возврат предоплаты, не отправлять деньги. Указать либо номер записи, либо query. По имени вызывай с query; при неоднозначности спроси владельца",
        {
            "booking_id": BOOKING_ID,
            "query": CLIENT_QUERY,
            "amount_rub": {
                "type": "number",
                "description": "Только если владелец назвал сумму частичного возврата; иначе не передавать",
            },
        },
    ),
    fn(
        "propose_cancel_booking",
        "Подготовить отмену неоплаченной брони",
        {"booking_id": BOOKING_ID},
        ["booking_id"],
    ),
    fn(
        "propose_time_off",
        "Подготовить закрытие времени для всех мастеров; запись не меняется до кнопки",
        {
            "date": {"type": "string", "description": "Местная дата YYYY-MM-DD"},
            "time_from": {"type": "string", "description": "Местное время HH:MM"},
            "time_to": {
                "type": "string",
                "description": "Местное время HH:MM. Если сказано «после» или «до конца рабочего дня», не передавай: код найдет конец смены",
            },
            "reason": {"type": "string"},
        },
        ["date", "time_from"],
    ),
]

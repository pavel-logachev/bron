"""Инструменты оплаты для агента клиента: ссылка на предоплату и проверка оплаты."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from bron.agents.tools import ToolContext, _conv, booking_info, fn, rub
from bron.core.booking import Booking
from bron.core.models import Tenant
from bron.core.payments import Gateway, PaymentError, active_payment, check_payment, get_or_create_link


def payment_tools(gw_for: Callable[[int], Gateway]) -> tuple[dict, list]:
    async def payment_link(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        with ctx.factory() as s:
            conv = _conv(s, ctx)
            b = s.get(Booking, conv.booking_id) if conv.booking_id else None
            t = s.get(Tenant, ctx.tenant_id)
            if b is None or t is None:
                return {"error": "Сначала поставьте бронь через hold_slot"}
            try:
                r = await get_or_create_link(
                    s, gw_for(ctx.tenant_id), b, ctx.now(), save_card=bool(args.get("save_card"))
                )
            except PaymentError as e:
                return {"error": e.message}
            out: dict[str, Any] = {
                "status": r.status,
                "amount": rub(r.amount_kop),
                **booking_info(b, t.timezone),
            }
            if r.url:
                out["payment_url"] = r.url
                out["note"] = (
                    "Ссылку отправьте клиенту целиком. Оплата на форме ЮKassa, чек придет на контакт клиента."
                )
            if r.message:
                out["message"] = r.message
            return out

    async def payment_check(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        with ctx.factory() as s:
            conv = _conv(s, ctx)
            b = s.get(Booking, conv.booking_id) if conv.booking_id else None
            t = s.get(Tenant, ctx.tenant_id)
            if b is None or t is None:
                return {"error": "Брони нет"}
            rec = active_payment(s, b.id)
            result = await check_payment(s, gw_for(ctx.tenant_id), rec, ctx.now()) if rec else "no_payment"
            s.refresh(b)
            meaning = {
                "paid": "Оплата получена, запись подтверждена",
                "pending": "Оплата пока не поступила",
                "canceled": "Платеж не прошел, можно выдать новую ссылку",
                "late_payment": "Оплата пришла после снятия брони, окно занято – вопрос передан владельцу",
                "no_payment": "Ссылка еще не выдавалась",
                "unknown": "Проверяем, создан ли платеж",
            }
            return {"payment": result, "meaning": meaning.get(result, result), **booking_info(b, t.timezone)}

    tools = {"get_payment_link": payment_link, "check_payment": payment_check}
    schemas = [
        fn(
            "get_payment_link",
            "Ссылка на предоплату ЮKassa для текущей брони. Повторный вызов отдает ту же ссылку, новый платеж код создаст сам, только если старая ссылка истекла.",
            {
                "save_card": {
                    "type": "boolean",
                    "description": "true, только если клиент сам согласился сохранить карту для следующих записей",
                }
            },
        ),
        fn(
            "check_payment",
            "Проверить в ЮKassa, пришла ли оплата. Вызывайте, когда клиент пишет «оплатил» или спрашивает о статусе.",
            {},
        ),
    ]
    return tools, schemas

"""Инструменты оплаты для агента клиента: предоплата, повторное списание и остаток."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from bron.agents.client import amounts_in, tidy
from bron.agents.tools import ToolContext, _conv, _current_booking, booking_info, fn, rub
from bron.core.booking import Channel
from bron.core.models import Tenant
from bron.core.payments import (
    Gateway,
    PaymentError,
    PaymentPurpose,
    active_payment,
    balance_due,
    check_payment,
    get_or_create_balance_link,
    get_or_create_link,
    pay_with_saved_card,
)

_CONFIRMATION_REQUIRED = "Сначала подтвердите сумму у клиента"
_YES = {
    "да",
    "давайте",
    "ок",
    "окей",
    "хорошо",
    "согласен",
    "согласна",
    "подтверждаю",
    "списывайте",
    "спишите",
    "можно",
}


def _affirmative(text: str) -> bool:
    words = set(re.findall(r"\w+", text.lower()))
    return "?" not in text and bool(words) and words <= _YES


def _previous_reply(messages: list[dict], booking_id: int) -> str:
    last = messages[-1] if messages else {}
    if last.get("role") != "assistant" or last.get("event") or last.get("booking_id") != booking_id:
        return ""
    return last.get("content", "")


def _quoted_booking(text: str, info: dict, amount: int) -> bool:
    # Вопрос о списании не смешиваем с вопросом о времени или сохранении карты.
    prompt = f"{info['service']}, {info['label']}. Списать "
    normalized = " ".join(text.casefold().split())
    prefix = " ".join(tidy(prompt).casefold().split()) + " "
    match = re.fullmatch(re.escape(prefix) + r"([\d . ,]+ *(?:₽|руб\.?)) с сохраненной карты\?", normalized)
    return match is not None and amounts_in(match[1]) == {amount}


def payment_tools(gw_for: Callable[[int], Gateway]) -> tuple[dict, list]:
    async def payment_link(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        return await link(ctx, args, balance=False)

    async def balance_link(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        return await link(ctx, args, balance=True)

    async def link(ctx: ToolContext, args: dict[str, Any], *, balance: bool) -> dict[str, Any]:
        with ctx.factory() as s:
            conv = _conv(s, ctx)
            b = _current_booking(s, conv)
            t = s.get(Tenant, ctx.tenant_id)
            if b is None or t is None:
                return {"error": "Сначала поставьте бронь через hold_slot"}
            try:
                r = await (
                    get_or_create_balance_link(s, gw_for(ctx.tenant_id), b, ctx.now())
                    if balance
                    else get_or_create_link(
                        s,
                        gw_for(ctx.tenant_id),
                        b,
                        ctx.now(),
                        save_card=True
                        if (
                            args.get("save_card") is True
                            and ctx.channel in (Channel.CHAT, Channel.TELEGRAM)
                            and ctx.initial_booking_id == b.id
                            and _affirmative(ctx.user_text)
                            and "сохранить карту" in _previous_reply(conv.messages or [], b.id).lower()
                        )
                        else None,
                        conversation_id=conv.id,
                    )
                )
            except PaymentError as e:
                return {"error": e.message}
            out: dict[str, Any] = {
                **booking_info(b, t.timezone),
                "status": r.status,
                "booking_status": b.status.value,
                "amount": rub(r.amount_kop),
                "pay_on_site": rub(balance_due(s, b)),
            }
            if r.url:
                out["payment_url"] = r.url
                out["note"] = (
                    "Ссылку отправьте клиенту целиком. Оплата на форме ЮKassa, чек придет на контакт клиента."
                )
                if not balance and ctx.channel is Channel.TELEGRAM:
                    rec = active_payment(s, b.id, PaymentPurpose.PREPAY)
                    # В веб-чате для этого есть галочка в карточке, в Telegram – отдельная строка.
                    out["save_card_offer"] = (
                        rec is not None and not rec.save_card and b.client.saved_card_consent_at is None
                    )
            if r.message:
                out["message"] = r.message
            return out

    async def payment_check(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        with ctx.factory() as s:
            conv = _conv(s, ctx)
            b = _current_booking(s, conv)
            t = s.get(Tenant, ctx.tenant_id)
            if b is None or t is None:
                return {"error": "Брони нет"}
            balance = args.get("balance") is True
            rec = active_payment(s, b.id, PaymentPurpose.BALANCE if balance else PaymentPurpose.PREPAY)
            if rec:
                result = await check_payment(s, gw_for(ctx.tenant_id), rec, ctx.now())
            elif balance and b.price_kop > b.prepay_kop and not balance_due(s, b):
                result = "balance_paid"
            elif not balance and b.status.value == "paid":
                result = "paid"
            else:
                result = "no_payment"
            s.refresh(b)
            meaning = {
                "paid": "Оплата получена, запись подтверждена",
                "balance_paid": "Остаток получен",
                "pending": "Оплата пока не поступила",
                "canceled": "Платеж не прошел, можно выдать новую ссылку",
                "late_payment": "Оплата пришла после снятия брони, окно занято – вопрос передан владельцу",
                "no_payment": "Ссылка еще не выдавалась",
                "unknown": "Проверяем, создан ли платеж",
            }
            return {
                **booking_info(b, t.timezone),
                "payment": result,
                "meaning": meaning.get(result, result),
                "pay_on_site": rub(balance_due(s, b)),
            }

    async def saved_card(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        if (
            ctx.channel not in (Channel.CHAT, Channel.TELEGRAM)
            or args.get("confirm") is not True
            or ctx.card_attempted
            or not _affirmative(ctx.user_text)
        ):
            return {"error": _CONFIRMATION_REQUIRED}
        with ctx.factory() as s:
            conv = _conv(s, ctx)
            b = _current_booking(s, conv)
            t = s.get(Tenant, ctx.tenant_id)
            if b is None or t is None or ctx.initial_booking_id != b.id:
                return {"error": _CONFIRMATION_REQUIRED}
            if not _quoted_booking(
                _previous_reply(conv.messages or [], b.id), booking_info(b, t.timezone), b.prepay_kop
            ):
                return {"error": _CONFIRMATION_REQUIRED}
            ctx.card_attempted = True
            try:
                r = await pay_with_saved_card(
                    s, gw_for(ctx.tenant_id), b, ctx.now(), True, conversation_id=conv.id
                )
            except PaymentError as e:
                return {"error": e.message}
            return {
                **booking_info(b, t.timezone),
                "status": r.status,
                "amount": rub(r.amount_kop),
                "message": r.message,
            }

    tools = {
        "get_payment_link": payment_link,
        "get_balance_link": balance_link,
        "check_payment": payment_check,
        "pay_with_saved_card": saved_card,
    }
    schemas = [
        fn(
            "pay_with_saved_card",
            "Списать предоплату с сохраненной карты без формы. Сначала отдельным сообщением назовите услугу, окно и сумму: «{service}, {label}. Списать {prepay} с сохраненной карты?» Вызовите только после явного ответа «да».",
            {"confirm": {"type": "boolean"}},
            ["confirm"],
        ),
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
            "Проверить в ЮKassa, пришла ли оплата. Для проверки остатка передайте balance=true, иначе проверяется предоплата.",
            {"balance": {"type": "boolean"}},
        ),
        fn(
            "get_balance_link",
            "Ссылка на оплату остатка по текущей оплаченной записи. Вызывайте, если клиент хочет оплатить остаток заранее. Отправьте ссылку целиком.",
            {},
        ),
    ]
    return tools, schemas

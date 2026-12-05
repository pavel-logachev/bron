"""Машинный контракт MCP и отдельное безопасное сообщение для человека."""

from typing import Any

from bron.mcp.payment import BOOKING_STATES, PAYMENT_STATES

STR = {"type": "string"}
INT = {"type": "integer"}
BOOL = {"type": "boolean"}
KEY = {"type": "string", "description": "Секрет. Храните с ID, не показывайте человеку и не логируйте."}


def _object(required: dict, optional: dict | None = None) -> dict:
    return {"type": "object", "properties": {**required, **(optional or {})}, "required": list(required)}


def _array(items: dict) -> dict:
    return {"type": "array", "items": items}


SLOT = _object({"start": STR, "label": STR}, {"master": STR})
ERR = _object({"code": STR, "error": STR}, {"field": STR, "alternatives": _array(SLOT)})
BOOKING = {
    "booking_id": INT,
    "service": STR,
    "service_id": INT,
    "start": STR,
    "label": STR,
    "status": {"enum": list(BOOKING_STATES)},
    "price": STR,
    "prepay": STR,
    "pay_on_site": STR,
}
BOOKING_STATUS = {
    "enum": list(BOOKING_STATES),
    "description": "Состояние самой брони, независимо от наличия ссылки.",
}
PAYMENT_STATUS = {"enum": list(PAYMENT_STATES), "description": "Последнее известное состояние предоплаты."}
WAITLIST = {
    "ok": {"const": True},
    "waitlist_id": INT,
    "status": {"enum": ["waiting", "offered", "booked", "expired", "cancelled"]},
    "service": STR,
    "date": STR,
}
WAITLIST_OFFER = {"booking_id": INT, "access_key": KEY, "start": STR, "offered_until": STR, "next": STR}
SUCCESS = {
    "find_services": _object(
        {
            "services": _array(
                _object(
                    {
                        "service_id": INT,
                        "name": STR,
                        "category": STR,
                        "description": STR,
                        "duration_min": INT,
                        "price": STR,
                        "prepay": STR,
                        "pay_on_site": STR,
                        "prepay_is_full_price": BOOL,
                    }
                )
            )
        },
        {"hint": STR},
    ),
    "get_slots": _object(
        {"service": STR, "date_from": STR, "date_to": STR, "slots": _array(SLOT), "more": INT},
        {"hint": STR, "working_hours": _array(STR)},
    ),
    "hold_slot": _object(
        {**BOOKING, "ok": {"const": True}, "access_key": KEY}, {"hold_until": STR, "next": STR}
    ),
    "get_payment_link": _object(
        {
            **BOOKING,
            "status": {"enum": ["link", *PAYMENT_STATES]},
            "booking_status": BOOKING_STATUS,
            "payment_status": PAYMENT_STATUS,
            "amount": STR,
        },
        {"payment_url": STR, "note": STR, "message": STR, "hold_until": STR},
    ),
    "get_booking_status": _object(
        {
            "booking_id": INT,
            "booking": _object(BOOKING, {"hold_until": STR}),
            "booking_status": BOOKING_STATUS,
            "payment_status": PAYMENT_STATUS,
        }
    ),
    "reschedule_booking": _object({**BOOKING, "ok": {"const": True}}, {"hold_until": STR, "note": STR}),
    "cancel_booking": _object({**BOOKING, "ok": {"const": True}}, {"note": STR}),
    "join_waitlist": _object({**WAITLIST, "waitlist_key": KEY}, WAITLIST_OFFER),
    "get_waitlist_status": _object(WAITLIST, WAITLIST_OFFER),
    "cancel_waitlist": _object(WAITLIST),
}


def output_schema(name: str) -> dict:
    return {"type": "object", "oneOf": [{**SUCCESS[name], "not": {"required": ["error"]}}, ERR]}


def _summary(name: str, data: dict[str, Any]) -> str:
    if "error" in data:
        return data["error"]
    if name == "find_services":
        return "Найдены услуги в прайсе." if data["services"] else data.get("hint", "В прайсе нет услуг.")
    if name == "get_slots":
        return "Найдены свободные окна." if data["slots"] else data["hint"]
    if name == "hold_slot":
        return f"Окно удерживается до {data['hold_until']}. Для подтверждения нужна предоплата."
    if name == "get_payment_link":
        return (
            "Ссылка на предоплату готова. Оплатить нужно на форме ЮKassa."
            if data.get("payment_url")
            else PAYMENT_STATES[data["payment_status"]]
        )
    if name == "get_booking_status":
        return f"Бронь: {BOOKING_STATES[data['booking_status']]}. {PAYMENT_STATES[data['payment_status']]}"
    if name == "reschedule_booking":
        return f"Бронь перенесена на {data['label']}."
    if name == "cancel_booking":
        return "Бронь отменена." if data["status"] == "cancelled" else "Владелец получил запрос на отмену."
    return {
        "waiting": "Заявка в очереди.",
        "offered": "Освободилось окно. Оно временно удерживается для вас.",
        "booked": "Окно из очереди забронировано.",
        "expired": "Срок заявки истек.",
        "cancelled": "Заявка в очереди отменена.",
    }[data["status"]]


def tool_result(name: str, data: dict[str, Any]) -> dict[str, Any]:
    is_error = "error" in data
    if is_error:
        data.setdefault("code", "tool_error")
    return {
        "content": [{"type": "text", "text": _summary(name, data)}],
        "structuredContent": data,
        "isError": is_error,
    }

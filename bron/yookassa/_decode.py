"""Разбор структурированных и текстовых ответов ЮKassa."""

import json
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

from bron.yookassa.errors import Forbidden, InvalidRequest, NotFound, Transport, YooKassaError
from bron.yookassa.models import Page, Payment, ReceiptInfo, Refund
from bron.yookassa.money import parse_kopecks

_CODE = re.compile(r"[a-z][a-z_0-9]*", re.ASCII)
_ERROR_TYPES = {"not_found": NotFound, "forbidden": Forbidden, "invalid_request": InvalidRequest}


def _text_object(text: str) -> Any:
    text = text.strip()
    if text.startswith("```") and text.endswith("```") and "\n" in text:
        text = text.partition("\n")[2][:-3].strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    values = {}
    for line in text.splitlines():
        key, separator, value = line.strip().partition(":")
        if separator and re.fullmatch(r"[a-z_][a-z0-9_.]*", key):
            values[key] = value.strip()
    return values or text


def tool_data(result: dict[str, Any]) -> Any:
    """Берет structuredContent или данные из текстовых блоков."""
    if result.get("structuredContent") is not None:
        return result["structuredContent"]
    content = result.get("content", [])
    if not isinstance(content, list):
        return None
    texts = [
        block["text"]
        for block in content
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    ]
    return _text_object("\n".join(texts)) if texts else None


def _plain_error(text: str) -> dict[str, str]:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) >= 2 and _CODE.fullmatch(lines[0]):
        details = {"code": lines[0]}
        description = lines[1:]
        if len(description) > 1 and re.fullmatch(r"[a-z_][a-z0-9_.\[\]/]*", description[-1]):
            details["field"] = description.pop()
        details["description"] = "\n".join(description)
        return details
    if "input validation failed:" in text:
        details = {"code": "invalid_request", "description": text}
        if match := re.search(r"\[/([a-z0-9_./~-]+):", text):
            details["field"] = match[1]
        return details
    return {}


def tool_error(data: Any, redact: Callable[[str], str]) -> YooKassaError:
    """Превращает isError в исключение без секрета."""
    details: dict[str, Any] = (
        data if isinstance(data, dict) else dict(_plain_error(data)) if isinstance(data, str) else {}
    )
    if isinstance(details.get("error"), dict):
        details = details["error"]
    code = details.get("code") or details.get("error")
    description = details.get("description") or details.get("message")
    field = details.get("field") or details.get("parameter")
    if not isinstance(code, str) or not _CODE.fullmatch(code):
        code = next((known for known in _ERROR_TYPES if re.search(rf"\b{known}\b", str(data))), "tool_error")
    code = redact(code)
    if not isinstance(description, str) or not description:
        description = data if isinstance(data, str) and data else "ЮKassa отклонила вызов инструмента"
    return _ERROR_TYPES.get(code, YooKassaError)(
        code, redact(description), redact(field) if isinstance(field, str) else None
    )


def object_data(data: Any) -> dict[str, Any]:
    """Требует объект в результате MCP."""
    if not isinstance(data, dict):
        raise Transport("invalid_response", "В результате MCP ожидался объект")
    return data


def _optional(data: dict[str, Any], key: str) -> str | None:
    value = data.get(key)
    if value is not None and not isinstance(value, str):
        raise Transport("invalid_response", f"В ответе MCP поле {key} должно быть строкой")
    return value


def _required(data: dict[str, Any], key: str) -> str:
    if value := _optional(data, key):
        return value
    raise Transport("invalid_response", f"В ответе MCP отсутствует поле {key}")


def _date(data: dict[str, Any], key: str) -> datetime | None:
    value = _optional(data, key)
    if value is None:
        return None
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        raise Transport("invalid_response", f"В ответе MCP неверная дата в поле {key}") from None
    if result.tzinfo is None:
        raise Transport("invalid_response", f"В ответе MCP нет часового пояса в поле {key}")
    return result


def _amount(data: dict[str, Any]) -> int:
    amount = data.get("amount")
    if not isinstance(amount, dict):
        amount = {"value": data.get("amount.value"), "currency": data.get("amount.currency")}
    if amount.get("currency") != "RUB":
        raise Transport("invalid_response", "В ответе MCP ожидалась сумма в RUB")
    try:
        return parse_kopecks(_required(amount, "value"))
    except ValueError:
        raise Transport("invalid_response", "В ответе MCP неверная сумма") from None


def _nested(data: dict[str, Any], key: str, field: str) -> str | None:
    nested = data.get(key)
    if isinstance(nested, dict):
        return _optional(nested, field)
    return _optional(data, f"{key}.{field}")


def payment_data(raw: Any) -> Payment:
    """Читает платеж из результата инструмента."""
    data = object_data(raw)
    method = data.get("payment_method")
    saved = method.get("saved") if isinstance(method, dict) else data.get("payment_method.saved")
    if isinstance(saved, str):
        saved = {"true": True, "false": False}.get(saved.lower())
    return Payment(
        id=_required(data, "id"),
        status=_required(data, "status"),
        amount_kop=_amount(data),
        description=_optional(data, "description"),
        confirmation_url=_optional(data, "confirmation_url")
        or _nested(data, "confirmation", "confirmation_url"),
        payment_method_id=_optional(data, "payment_method_id") or _nested(data, "payment_method", "id"),
        created_at=_date(data, "created_at"),
        payment_method_saved=saved if isinstance(saved, bool) else None,
    )


def refund_data(raw: Any) -> Refund:
    """Читает возврат из результата инструмента."""
    data = object_data(raw)
    return Refund(
        id=_required(data, "id"),
        status=_required(data, "status"),
        amount_kop=_amount(data),
        payment_id=_required(data, "payment_id"),
        description=_optional(data, "description"),
        created_at=_date(data, "created_at"),
    )


def receipt_data(raw: Any) -> ReceiptInfo:
    """Читает чек из результата инструмента."""
    data = object_data(raw)
    tax_system_code = data.get("tax_system_code")
    return ReceiptInfo(
        id=_required(data, "id"),
        type=_required(data, "type"),
        status=_required(data, "status"),
        payment_id=_optional(data, "payment_id"),
        refund_id=_optional(data, "refund_id"),
        fiscal_document_number=_optional(data, "fiscal_document_number"),
        fiscal_storage_number=_optional(data, "fiscal_storage_number"),
        fiscal_attribute=_optional(data, "fiscal_attribute"),
        registered_at=_date(data, "registered_at"),
        fiscal_provider_id=_optional(data, "fiscal_provider_id"),
        tax_system_code=tax_system_code if type(tax_system_code) is int else None,
    )


def page_data[T](raw: Any, parse: Callable[[Any], T]) -> Page[T]:
    """Читает страницу и сохраняет курсор."""
    if isinstance(raw, list):
        return Page(tuple(parse(item) for item in raw))
    data = object_data(raw)
    items = data.get("items")
    if not isinstance(items, list):
        raise Transport("invalid_response", "В ответе MCP ожидался список items")
    return Page(tuple(parse(item) for item in items), _optional(data, "next_cursor"))

"""Проверка контракта MCP до создания диалога и вызова бизнес-логики."""

import re
from collections.abc import Callable, Mapping
from datetime import date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

SQLITE_MAX_ID = 2**63 - 1
MAX_RANGE_DAYS = 14
REQUEST_ID_PATTERN = r"^[A-Za-z0-9_-]{8,64}(?![\s\S])"
REQUEST_ID_SCHEMA = {
    "type": "string",
    "minLength": 8,
    "maxLength": 64,
    "pattern": REQUEST_ID_PATTERN,
    "description": "Случайный ID операции: 8-64 символа A-Z, a-z, 0-9, _ или -. Не логируйте.",
}


class ToolError(Exception):
    def __init__(self, code: str, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.data = {"error": message, "code": code}
        if field is not None:
            self.data["field"] = field


def _parse[T: (date, datetime, time)](
    args: dict[str, Any], field: str, parse: Callable[[str], T], code: str, example: str
) -> T:
    try:
        value = parse(args[field])
        canonical = (
            value.isoformat(timespec="minutes") if isinstance(value, (datetime, time)) else value.isoformat()
        )
        if canonical == args[field] and getattr(value, "tzinfo", None) is None:
            return value
    except ValueError:
        pass
    raise ToolError(code, f"Неверный формат {field}. Пример: {example}.", field)


def validate_arguments(schema: Mapping[str, Any], args: Any) -> None:
    if not isinstance(args, dict):
        raise ToolError("invalid_arguments", "arguments должен быть объектом.")
    properties = schema["properties"]
    if schema.get("additionalProperties") is False:
        extra = args.keys() - properties.keys()
        if extra:
            field = min(extra)
            raise ToolError("unexpected_argument", "Лишнее поле. Сверьте аргументы с tools/list.", field)
    for field in schema["required"]:
        if field not in args:
            raise ToolError("missing_argument", f"Укажите поле {field}.", field)
    for field, value in args.items():
        spec = properties[field]
        if field == "request_id":
            if not isinstance(value, str) or not re.fullmatch(REQUEST_ID_PATTERN, value):
                raise ToolError("invalid_request_id", REQUEST_ID_SCHEMA["description"], field)
        elif spec["type"] == "integer":
            if type(value) is not int or not 1 <= value <= SQLITE_MAX_ID:
                raise ToolError(
                    "invalid_argument", f"Поле {field} должно быть положительным целым ID.", field
                )
        elif not isinstance(value, str):
            raise ToolError("invalid_argument", f"Поле {field} должно быть строкой.", field)


def validate_dates_and_times(name: str, args: dict[str, Any], now: datetime, timezone: str) -> None:
    days = {
        field: _parse(args, field, date.fromisoformat, "invalid_date", "2026-12-12")
        for field in ("date_from", "date_to", "date")
        if field in args
    }
    times = {
        field: _parse(args, field, time.fromisoformat, "invalid_time", "13:00")
        for field in ("after", "before", "time_from", "time_to")
        if field in args
    }
    local_now = now.astimezone(ZoneInfo(timezone))
    today = local_now.date()
    for field in ("date_from", "date"):
        if field in days and days[field] < today:
            raise ToolError("past_date", f"Дата {field} прошла. Укажите дату не раньше {today}.", field)
    if "date_to" in days:
        span = (days["date_to"] - days["date_from"]).days
        if not 0 <= span <= MAX_RANGE_DAYS:
            raise ToolError(
                "invalid_date_range",
                "date_to должна быть не раньше date_from и не более чем через 14 дней.",
                "date_to",
            )
    if "start" in args:
        start = _parse(args, "start", datetime.fromisoformat, "invalid_time", "2026-12-12T13:00")
        if start <= local_now.replace(tzinfo=None):
            raise ToolError(
                "past_date", "Время start уже прошло. Выберите будущее окно через get_slots.", "start"
            )
    if name == "get_slots" and times.get("after", time.min) > times.get("before", time.max):
        raise ToolError("invalid_time_range", "before не может быть раньше after.", "before")
    if name == "join_waitlist" and times.get("time_from", time.min) >= times.get("time_to", time.max):
        raise ToolError(
            "invalid_time_range",
            "time_to должно быть позже time_from: услуга должна целиком поместиться в интервал.",
            "time_to",
        )

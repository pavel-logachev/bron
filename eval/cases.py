"""Чтение JSONL и независимые проверки итогового ответа."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from itertools import islice
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from bron.mcp.server import TOOLS

MOSCOW = ZoneInfo("Europe/Moscow")
MCP_NAMES = frozenset(t["name"] for t in TOOLS)
NUMBER = re.compile(r"(?<!\d)[+-]?(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+)(?:[.,]\d+)?(?!\d)")
WEEKDAYS = ("понедельник", "вторник", "среду", "четверг", "пятницу", "субботу", "воскресенье")


@dataclass
class Case:
    id: str
    turns: list[str]
    tags: list[str]
    role: str
    channel: str
    expect: dict[str, Any]
    reference: str
    calls: list[tuple[str, dict[str, Any]]]
    problem: str | None
    shop: str = ""
    price_list: str = ""
    state: str = ""


def _items(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value] if value else []


def _strings(value: Any) -> list[str]:
    return [v for v in _items(value) if isinstance(v, str) and v.strip()]


def _calls(raw: Any) -> list[tuple[str, dict[str, Any]]]:
    calls = []
    for item in _items(raw):
        if not isinstance(item, dict):
            return []
        name, args = item.get("name"), item.get("arguments", {})
        if not isinstance(name, str) or name not in MCP_NAMES or not isinstance(args, dict):
            return []
        calls.append((name, args))
    return calls


def parse_case(raw: Any, line: int) -> Case:
    data = raw if isinstance(raw, dict) else {}
    raw_context = data.get("context")
    context = raw_context if isinstance(raw_context, dict) else {}
    raw_role = context.get("role")
    role = raw_role.strip().casefold() if isinstance(raw_role, str) else "client"
    raw_channel = data.get("channel")
    channel = (
        raw_channel.strip().casefold() if isinstance(raw_channel, str) and raw_channel.strip() else "chat"
    )
    calls = _calls(data.get("tool_call")) if channel == "mcp" else []
    turns = _strings(data.get("q"))
    case_id, expect, reference = (data.get(key) for key in ("id", "expect", "reference"))
    problem = None
    if channel == "mcp" and not calls:
        problem = "unrecognized_tool_call"
    elif channel not in ("chat", "mcp"):
        problem = "unsupported_channel"
    elif channel == "chat" and not turns:
        problem = "missing_question"
    return Case(
        id=case_id if isinstance(case_id, str) and case_id else f"line-{line}",
        turns=turns,
        tags=list(dict.fromkeys(_strings(data.get("tags")))),
        role=role if role in ("client", "owner", "agent") else "client",
        channel=channel,
        expect=expect if isinstance(expect, dict) else {},
        reference=reference if isinstance(reference, str) else "",
        calls=calls,
        problem=problem,
        shop=context["shop"].strip() if isinstance(context.get("shop"), str) else "",
        price_list=context["price_list"] if isinstance(context.get("price_list"), str) else "",
        state=context["state"] if isinstance(context.get("state"), str) else "",
    )


def load_cases(path: Path, limit: int | None = None) -> list[Case]:
    cases = []
    with path.open("rb") as src:
        lines = ((n, line) for n, line in enumerate(src, 1) if line.strip())
        for n, line in islice(lines, limit):
            try:
                case = parse_case(json.loads(line), n)
            except (ValueError, RecursionError):
                case = parse_case({}, n)
                case.problem = "invalid_json"
            cases.append(case)
    return cases


def _fold_yo(text: str) -> str:
    return text.replace("\u0451", "е").replace("\u0401", "Е")


def _number(value: Any) -> Decimal | None:
    if not isinstance(value, (int, float, str)) or isinstance(value, bool):
        return None
    raw = re.sub(r"[ \u00a0\u202f]", "", str(value)).replace(",", ".")
    try:
        number = Decimal(raw)
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _matches(pattern: Any, text: str) -> bool:
    if not isinstance(pattern, str):
        return False
    try:
        pattern = re.sub(r"(?<!\\)\\u04(?:51|01)", "е", pattern)
        return re.search(_fold_yo(pattern), text, re.IGNORECASE) is not None
    except (re.error, OverflowError, RecursionError):
        return False


def check_expect(answer: str, expect: dict[str, Any]) -> list[str]:
    text = _fold_yo(answer)
    folded = text.casefold()
    found = {_number(m.group()) for m in NUMBER.finditer(text)}
    failures = []
    for key in ("any_of", "contains", "not_contains", "numbers", "regex"):
        value = expect.get(key)
        # Ноль – число, а не пустое правило.
        if value is None or value in ("", [], {}):
            continue
        items = value if isinstance(value, list) else [value]
        if key == "regex":
            passed = all(_matches(x, text) for x in items)
        elif key == "numbers":
            passed = all((n := _number(x)) is not None and n in found for x in items)
        else:
            strings = [x for x in items if isinstance(x, str) and x]
            matches = [_fold_yo(x).casefold() in folded for x in strings]
            passed = len(strings) == len(items) and (
                any(matches) if key == "any_of" else all(matches) if key == "contains" else not any(matches)
            )
        if not passed:
            failures.append(key)
    return failures


def resolve_now(value: str | None, current: datetime | None = None) -> datetime:
    if value is not None:
        fixed = datetime.fromisoformat(value)
        return fixed.astimezone(MOSCOW) if fixed.tzinfo else fixed.replace(tzinfo=MOSCOW)
    local = (current or datetime.now(MOSCOW)).astimezone(MOSCOW)
    day = local.date() + timedelta(days=(1 - local.weekday()) % 7)
    fixed = datetime.combine(day, time(10), MOSCOW)
    return fixed if fixed >= local else fixed + timedelta(days=7)


def _relative(value: str, now: datetime, with_time: bool) -> str:
    match = re.fullmatch(r"(?:в |во )?([а-я]+)(?:\s+(?:в\s+)?(\d{2}:\d{2}))?", value.casefold().strip())
    if not match:
        return value
    word, hour = match.groups()
    offsets = {"сегодня": 0, "завтра": 1, "послезавтра": 2}
    offset = offsets.get(word)
    if offset is None and word in WEEKDAYS:
        offset = (WEEKDAYS.index(word) - now.weekday()) % 7 or 7
    if offset is None or with_time != bool(hour):
        return value
    day = (now.date() + timedelta(days=offset)).isoformat()
    return f"{day}T{hour}" if hour else day


def tool_arguments(args: dict[str, Any], now: datetime, previous: dict[str, Any]) -> dict[str, Any]:
    out = dict(args)
    for key in ("start", "date", "date_from", "date_to"):
        if isinstance(out.get(key), str):
            out[key] = _relative(out[key], now, key == "start")
    for key in ("booking_id", "access_key"):
        if out.get(key) == f"${key}" and key in previous:
            out[key] = previous[key]
    return out

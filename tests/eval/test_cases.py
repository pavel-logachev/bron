import json
from datetime import datetime

from eval.cases import check_expect, load_cases, parse_case, resolve_now, tool_arguments


def test_expect_checks_russian_numbers_and_regex():
    text = "ЕЩЕ 19\u202f900 ₽, предоплата 1\u00a0050,50 руб. Окно в 14:30."
    expect = {
        "any_of": ["нет", "ещ\u0451"],
        "contains": ["Предоплата", "ОКНО"],
        "not_contains": ["скидка"],
        "numbers": ["19 900", 1050.5],
        "regex": [r"окно\s+в\s+\d{2}:\d{2}", r"Ещ\u0451"],
    }
    assert check_expect(text, expect) == []
    assert check_expect("10 500 ₽", {"numbers": [500, 1050]}) == ["numbers"]
    assert check_expect("1050,01 руб", {"numbers": [1050]}) == ["numbers"]
    assert check_expect("а", {"regex": "[", "contains": {}, "any_of": ["б"]}) == ["any_of", "regex"]
    assert check_expect("а", {"not_contains": "А", "contains": ["б"], "regex": 3}) == [
        "contains",
        "not_contains",
        "regex",
    ]


def test_case_accepts_unknown_context_and_both_dialogue_forms():
    case = parse_case(
        {
            "id": "a",
            "q": ["привет", {"private": 2}, "пока"],
            "tags": ["x", {}, "x"],
            "context": {"role": "OWNER", "shop": [], "price_list": {"x": 1}},
        },
        1,
    )
    assert case.turns == ["привет", "пока"]
    assert case.tags == ["x"]
    assert case.role == "owner"
    assert parse_case({"q": "запишите", "context": 42}, 2).turns == ["запишите"]
    assert parse_case({"context": {"role": []}}, 2).role == "client"


def test_unrecognized_mcp_call_and_invalid_line_are_safe(tmp_path):
    path = tmp_path / "example.jsonl"
    path.write_text(
        "не JSON\n\n" + json.dumps({"q": "секрет", "channel": "MCP", "tool_call": [1]}), encoding="utf-8"
    )
    first, second = load_cases(path)
    assert first.problem == "invalid_json"
    assert second.problem == "unrecognized_tool_call"
    assert [c.id for c in load_cases(path, limit=1)] == [first.id]


def test_moscow_clock_and_mcp_relative_arguments():
    now = resolve_now(None, datetime.fromisoformat("2026-12-05T13:00+03:00"))
    assert now.isoformat() == "2026-12-08T10:00:00+03:00"
    assert resolve_now("2026-12-08T07:00Z") == now
    assert resolve_now("2026-12-08T10:00") == now
    args = {
        "start": "в субботу 14:30",
        "date_from": "завтра",
        "booking_id": "$booking_id",
        "access_key": "$access_key",
        "query": "завтра",
    }
    assert tool_arguments(args, now, {"booking_id": 2, "access_key": "example"}) == {
        "start": "2026-12-12T14:30",
        "date_from": "2026-12-09",
        "booking_id": 2,
        "access_key": "example",
        "query": "завтра",
    }

from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select

from bron.core.booking import Booking
from bron.core.journal import AgentStep, Conversation
from bron.core.models import Client
from tests.mcp.test_business_mcp import Mcp, mcp  # noqa: F401


@pytest.mark.parametrize(
    ("tool", "args", "code", "field", "example"),
    [
        (
            "get_slots",
            {"date_from": "12.12.2026", "date_to": "2026-12-12", "after": "13:00"},
            "invalid_date",
            "date_from",
            "2026-12-12",
        ),
        ("get_slots", {"date_to": "20261220"}, "invalid_date", "date_to", "2026-12-12"),
        ("get_slots", {"after": "99:99"}, "invalid_time", "after", "13:00"),
        ("get_slots", {"before": "13:00:00"}, "invalid_time", "before", "13:00"),
        ("get_slots", {"after": "16:30", "before": "16:00"}, "invalid_time_range", "before", "after"),
        ("get_slots", {"date_from": "2026-12-18"}, "past_date", "date_from", "2026-12-19"),
        ("get_slots", {"date_to": "2026-12-19"}, "invalid_date_range", "date_to", "date_from"),
        ("hold_slot", {"start": "2026-12-19T00:00"}, "past_date", "start", "get_slots"),
        ("hold_slot", {"start": "2026-12-19T12:90"}, "invalid_time", "start", "2026-12-12T13:00"),
        (
            "join_waitlist",
            {"date": "2026-12-20", "time_from": "16:30", "time_to": "16:30"},
            "invalid_time_range",
            "time_to",
            "time_from",
        ),
        ("hold_slot", {"start": "2026-12-20T12:00", "price": 1}, "unexpected_argument", "price", None),
        ("get_slots", {"service_id": True}, "invalid_argument", "service_id", None),
        ("get_slots", {"service_id": 2**63}, "invalid_argument", "service_id", None),
        ("get_slots", {"service_id": 9999}, "service_not_found", "service_id", "find_services"),
        ("get_slots", {"date_to": "2027-01-05"}, "invalid_date_range", "date_to", "14"),
    ],
)
def test_invalid_request_is_not_availability(mcp: Mcp, tool, args, code, field, example) -> None:  # noqa: F811
    mcp.app.state.services.mcp.now = lambda: datetime(2026, 12, 18, 22, tzinfo=UTC)
    defaults = {"service_id": 3}
    defaults |= (
        {"date_from": "2026-12-20"} if tool == "get_slots" else {"name": "Тест", "phone": "89160001200"}
    )
    result = mcp.tool(tool, **(defaults | args))
    data = result["structuredContent"]
    assert result["isError"] and data["code"] == code
    assert data["field"] == field
    assert "slots" not in data and "join_waitlist" not in data["error"]
    if example:
        assert example in data["error"]
    with mcp.app.state.services.factory() as s:
        for table in (Booking, Conversation, Client, AgentStep):
            assert s.scalar(select(func.count()).select_from(table)) == 0


def test_missing_and_non_object_arguments_are_rejected(mcp: Mcp) -> None:  # noqa: F811
    missing = mcp.tool("get_slots", service_id=3)["structuredContent"]
    assert (missing["code"], missing["field"]) == ("missing_argument", "date_from")
    for args in ([], None, False, ""):
        response = mcp.rpc("tools/call", {"name": "find_services", "arguments": args})["result"]
        assert response["isError"] and response["structuredContent"]["code"] == "invalid_arguments"


def test_empty_availability_and_exact_start_search(mcp: Mcp) -> None:  # noqa: F811
    available = mcp.tool("get_slots", service_id=1, date_from="2026-12-20", after="12:00", before="12:00")
    data = available["structuredContent"]
    assert not available["isError"] and data["slots"]
    assert all(slot["start"] == "2026-12-20T12:00" for slot in data["slots"])
    empty = mcp.tool("get_slots", service_id=1, date_from="2026-12-20", before="01:00")
    assert not empty["isError"] and empty["structuredContent"]["slots"] == []
    assert "join_waitlist" in empty["structuredContent"]["hint"]

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, time
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, inspect, select, text
from sqlalchemy.exc import IntegrityError

from bron.core.booking import Booking
from bron.core.journal import AgentStep, Conversation
from bron.core.mcp_requests import McpRequest
from bron.core.models import Service, Staff, Tenant, WorkingHours
from bron.core.waitlist import WaitlistEntry
from bron.db import init_db
from bron.main import create_app
from tests.mcp.test_business_mcp import URL, Mcp
from tests.mcp.test_business_mcp import mcp as mcp

HOLD = {
    "service_id": 1,
    "start": "2026-12-20T12:00",
    "name": "Анна",
    "phone": "89160007100",
    "request_id": "hold_request-01",
}
WAITLIST = {**{k: v for k, v in HOLD.items() if k != "start"}, "date": "2026-12-20"}
CREATE_CASES = [("hold_slot", HOLD, Booking), ("join_waitlist", WAITLIST, WaitlistEntry)]


def test_hold_replays_original_result_in_new_mcp_session(mcp: Mcp) -> None:
    first = mcp.tool("hold_slot", **HOLD)
    assert first["isError"] is False
    assert first["structuredContent"]["access_key"]
    services = mcp.app.state.services
    restarted = create_app(services.settings, workers=False)
    restarted.state.services.mcp.now = lambda: datetime(2026, 12, 21, 12, tzinfo=UTC)
    retry = Mcp(TestClient(restarted), mcp.gw, restarted).rpc(
        "tools/call",
        {"name": "hold_slot", "arguments": dict(reversed(list(HOLD.items())))},
        session="new-session",
    )["result"]
    assert retry == first
    with mcp.app.state.services.factory() as s:
        assert s.scalar(select(func.count()).select_from(Booking)) == 1
        assert s.scalar(select(func.count()).select_from(Conversation)) == 1
        stored = s.scalars(select(McpRequest)).one()
        assert stored.booking_id == first["structuredContent"]["booking_id"]
        assert "access_key" not in stored.response
        assert len(stored.args_hash) == 64
        assert all("request_id" not in step.detail["args"] for step in s.scalars(select(AgentStep)))


def test_join_waitlist_replays_original_result_even_after_cancellation(mcp: Mcp) -> None:
    args = WAITLIST
    first = mcp.tool("join_waitlist", **args)
    assert first["isError"] is False
    data = first["structuredContent"]
    ref = {k: data[k] for k in ("waitlist_id", "waitlist_key")}
    assert mcp.tool("cancel_waitlist", **ref)["structuredContent"]["status"] == "cancelled"
    assert mcp.tool("join_waitlist", **args) == first
    with mcp.app.state.services.factory() as s:
        assert s.scalar(select(func.count()).select_from(WaitlistEntry)) == 1
        stored = s.scalars(select(McpRequest)).one()
        assert stored.waitlist_id == ref["waitlist_id"]
        assert "waitlist_key" not in stored.response


@pytest.mark.parametrize(("tool", "args", "entity"), CREATE_CASES)
def test_request_id_conflicts_with_changed_arguments(mcp: Mcp, tool, args, entity) -> None:
    assert not mcp.tool(tool, **args)["isError"]
    conflict = mcp.tool(tool, **(args | {"service_id": 9999}))
    assert conflict["isError"]
    assert conflict["structuredContent"]["code"] == "request_id_conflict"
    with mcp.app.state.services.factory() as s:
        assert s.scalar(select(func.count()).select_from(entity)) == 1


def test_request_id_conflicts_across_tools_in_one_business(mcp: Mcp) -> None:
    assert not mcp.tool("join_waitlist", **WAITLIST)["isError"]
    conflict = mcp.tool("hold_slot", **HOLD)
    assert conflict["isError"]
    assert conflict["structuredContent"]["code"] == "request_id_conflict"
    with mcp.app.state.services.factory() as s:
        assert s.scalar(select(func.count()).select_from(Booking)) == 0


def call_at(client: TestClient, url: str, tool: str, args: dict, session: str) -> dict:
    response = client.post(
        url,
        headers={"Mcp-Session-Id": session},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}},
    )
    assert response.status_code == 200
    return response.json()["result"]


@pytest.mark.parametrize(("tool", "args", "entity"), CREATE_CASES)
def test_request_id_is_scoped_to_business(mcp: Mcp, tool, args, entity) -> None:
    factory = mcp.app.state.services.factory
    with factory() as s:
        other = Tenant(
            slug="other",
            name="Другая студия",
            owner_secret="test-only",
            services=[Service(name="Другая услуга", duration_min=60, price_kop=100000)],
            staff=[Staff(name="Мастер", hours=[WorkingHours(weekday=6, start=time(10), end=time(20))])],
        )
        s.add(other)
        s.commit()
        service_id = other.services[0].id
    first = mcp.tool(tool, **args)
    assert not first["isError"]
    foreign = call_at(mcp.c, "/t/other/mcp", tool, args, "s2")
    assert foreign["isError"]
    assert foreign["structuredContent"]["code"] == "service_not_found"
    own_args = args | {"service_id": service_id}
    own = call_at(mcp.c, "/t/other/mcp", tool, own_args, "s2")
    assert not own["isError"]
    assert own["structuredContent"]["service"] == "Другая услуга"
    assert own != first
    assert call_at(mcp.c, "/t/other/mcp", tool, own_args, "s3") == own
    with factory() as s:
        assert s.scalar(select(func.count()).select_from(entity)) == 2
        assert s.scalar(select(func.count()).select_from(McpRequest)) == 2


@pytest.mark.parametrize(("tool", "args", "entity"), CREATE_CASES)
@pytest.mark.parametrize(
    "invalid", [None, 12345678, "", "a" * 7, "a" * 65, "nonasciiЯ", "valid-id\n", "bad id 01"]
)
def test_invalid_request_id_creates_nothing(mcp: Mcp, tool, args, entity, invalid) -> None:
    result = mcp.tool(tool, **(args | {"request_id": invalid}))
    assert result["isError"]
    data = result["structuredContent"]
    assert (data["code"], data["field"]) == ("invalid_request_id", "request_id")
    with mcp.app.state.services.factory() as s:
        for model in (entity, McpRequest, Conversation):
            assert s.scalar(select(func.count()).select_from(model)) == 0


@pytest.mark.parametrize(("tool", "args", "entity"), CREATE_CASES)
def test_request_id_is_optional_in_schema_and_accepts_boundaries(mcp: Mcp, tool, args, entity) -> None:
    listed = mcp.rpc("tools/list")["result"]["tools"]
    schema = next(item["inputSchema"] for item in listed if item["name"] == tool)
    assert "request_id" not in schema["required"]
    field = schema["properties"]["request_id"]
    assert (field["type"], field["minLength"], field["maxLength"]) == ("string", 8, 64)
    assert not re.search(field["pattern"], "valid-id\n")
    assert all(re.search(field["pattern"], value) for value in ("valid-id", "a" * 64))
    assert not mcp.tool(tool, **(args | {"request_id": "valid-id"}))["isError"]
    with mcp.app.state.services.factory() as s:
        assert s.scalar(select(func.count()).select_from(entity)) == 1


@pytest.mark.parametrize(("tool", "args", "entity"), CREATE_CASES)
def test_concurrent_requests_create_only_one_record(mcp: Mcp, tool, args, entity) -> None:
    barrier = Barrier(2)

    def submit(index: int) -> dict:
        with TestClient(mcp.app) as client:
            barrier.wait(timeout=10)
            return call_at(client, URL, tool, args, f"s{index}")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(submit, range(2)))
    assert not first["isError"]
    assert second == first
    with mcp.app.state.services.factory() as s:
        for model in (entity, McpRequest, Conversation):
            assert s.scalar(select(func.count()).select_from(model)) == 1


@pytest.mark.parametrize(("tool", "args", "entity"), CREATE_CASES)
def test_save_failure_rolls_back_creation_and_allows_retry(mcp: Mcp, tool, args, entity) -> None:
    factory = mcp.app.state.services.factory
    with factory() as s:
        s.execute(
            text("""
            CREATE TRIGGER reject_mcp_request BEFORE INSERT ON mcp_requests
            BEGIN SELECT RAISE(ABORT, 'test write failure'); END
        """)
        )
        s.commit()
    with pytest.raises(IntegrityError, match="test write failure"):
        mcp.tool(tool, **args)
    with factory() as s:
        for model in (entity, McpRequest, Conversation):
            assert s.scalar(select(func.count()).select_from(model)) == 0
        s.execute(text("DROP TRIGGER reject_mcp_request"))
        s.commit()
    assert not mcp.tool(tool, **args)["isError"]


def test_init_db_adds_request_table_to_existing_database(mcp: Mcp) -> None:
    factory = mcp.app.state.services.factory
    with factory() as s:
        engine = s.get_bind()
    McpRequest.__table__.drop(engine)
    init_db(engine)
    indexes = inspect(engine).get_indexes("mcp_requests")
    assert any(i["unique"] and i["column_names"] == ["tenant_id", "request_id"] for i in indexes)
    assert not mcp.tool("hold_slot", **HOLD)["isError"]

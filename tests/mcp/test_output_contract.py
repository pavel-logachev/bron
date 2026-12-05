import json
from datetime import timedelta

from bron.yookassa.errors import Transport
from tests.mcp.test_business_mcp import Mcp, mcp  # noqa: F401


def test_search_miss_does_not_return_price_list(mcp: Mcp) -> None:  # noqa: F811
    miss = mcp.tool("find_services", query="qa-no-match-99999")
    assert not miss["isError"] and miss["structuredContent"]["services"] == []
    assert "без query" in miss["structuredContent"]["hint"]
    assert mcp.tool("find_services")["structuredContent"]["services"]


def test_truncated_slots_explain_how_to_narrow(mcp: Mcp) -> None:  # noqa: F811
    data = mcp.tool("get_slots", service_id=3, date_from="2026-12-12", date_to="2026-12-14")[
        "structuredContent"
    ]
    assert len(data["slots"]) == 12 and data["more"] > 0
    assert "after" in data["hint"] and "date_from" in data["hint"]


def test_outputs_have_schemas_and_human_text_without_keys(mcp: Mcp) -> None:  # noqa: F811
    tools = {t["name"]: t["outputSchema"] for t in mcp.rpc("tools/list")["result"]["tools"]}
    assert all(s["type"] == "object" and len(s["oneOf"]) == 2 for s in tools.values())
    assert "payment_status" in tools["get_booking_status"]["oneOf"][0]["required"]
    held = mcp.tool("hold_slot", service_id=1, start="2026-12-20T12:00", name="Б", phone="89160007200")
    data = held["structuredContent"]
    text = json.dumps(held["content"], ensure_ascii=False)
    assert data["access_key"] not in text and "удерживается" in text
    assert not held["content"][0]["text"].startswith("{")


def test_no_gateway_configuration_returns_tool_error(mcp: Mcp) -> None:  # noqa: F811
    services = mcp.app.state.services
    services.settings.yookassa_mcp_token = type(services.settings.yookassa_mcp_token)("")
    services.mcp.gw_for = services.gateway
    held = mcp.tool("hold_slot", service_id=1, start="2026-12-20T12:00", name="Б", phone="89160007201")[
        "structuredContent"
    ]
    ref = {field: held[field] for field in ("booking_id", "access_key")}
    response = mcp.tool("get_payment_link", **ref)
    assert response["isError"] and response["structuredContent"]["code"] == "payment_unavailable"


def test_expired_hold_cannot_create_link_before_worker_runs(mcp: Mcp) -> None:  # noqa: F811
    server = mcp.app.state.services.mcp
    held = mcp.tool("hold_slot", service_id=1, start="2026-12-20T12:00", name="Б", phone="89160007202")[
        "structuredContent"
    ]
    ref = {field: held[field] for field in ("booking_id", "access_key")}
    now = server.now() + timedelta(hours=1)
    server.now = lambda: now
    status = mcp.tool("get_booking_status", **ref)["structuredContent"]
    assert status["booking_status"] == "expired" and "hold_until" not in status["booking"]
    response = mcp.tool("get_payment_link", **ref)
    assert response["isError"] and response["structuredContent"]["code"] == "not_on_hold"
    assert not mcp.gw.created


def test_link_recheck_failure_is_a_tool_error(mcp: Mcp) -> None:  # noqa: F811
    held = mcp.tool("hold_slot", service_id=1, start="2026-12-20T12:00", name="Б", phone="89160007203")[
        "structuredContent"
    ]
    ref = {field: held[field] for field in ("booking_id", "access_key")}
    assert not mcp.tool("get_payment_link", **ref)["isError"]

    async def offline(id):
        raise Transport("timeout", "нет ответа")

    mcp.gw.get_payment = offline
    result = mcp.tool("get_payment_link", **ref)
    assert result["isError"] and result["structuredContent"]["code"] == "payment_check_failed"
    assert len(mcp.gw.created) == 1

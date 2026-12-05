from datetime import UTC, datetime, timedelta

from bron.core.booking import Booking, BookingStatus
from bron.core.journal import AgentStep
from bron.core.models import Tenant
from bron.mcp.server import BusinessMcp
from tests.mcp.test_business_mcp import Mcp, mcp  # noqa: F401


def queue(mcp: Mcp, phone: str) -> dict:  # noqa: F811
    response = mcp.tool("join_waitlist", service_id=1, date="2026-12-20", name="Анна", phone=phone)
    assert not response["isError"], response
    item = response["structuredContent"]
    return {key: item[key] for key in ("waitlist_id", "waitlist_key")}


def hold_and_release(mcp: Mcp) -> dict:  # noqa: F811
    first = mcp.tool("hold_slot", service_id=1, start="2026-12-20T12:00", name="А", phone="89160007100")
    assert not first["isError"]
    data = first["structuredContent"]
    ref = {key: data[key] for key in ("booking_id", "access_key")}
    return mcp.tool("cancel_booking", **ref)["structuredContent"]


def test_waitlist_key_is_tenant_scoped_persistent_and_private(mcp: Mcp) -> None:  # noqa: F811
    services = mcp.app.state.services
    ref = queue(mcp, "89160007101")
    with services.factory() as s:
        s.add(Tenant(slug="other", name="Другой бизнес", owner_secret="other-secret"))
        s.commit()
    services.mcp = BusinessMcp(
        services.factory,
        services.gateway,
        services.mcp.now,
        secret_key=services.settings.secret_key.get_secret_value(),
    )
    valid = mcp.tool("get_waitlist_status", **ref)
    assert valid["structuredContent"]["status"] == "waiting"
    assert "access_key" not in valid["structuredContent"]
    assert "waitlist_key" not in valid["structuredContent"]
    wrong_ref = ref | {"waitlist_key": "неверный"}
    assert mcp.tool("cancel_waitlist", **wrong_ref)["structuredContent"]["code"] == "waitlist_access_denied"
    other = mcp.c.post(
        "/t/other/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "get_waitlist_status", "arguments": ref},
        },
    ).json()["result"]["structuredContent"]
    assert other["code"] == "waitlist_access_denied"
    with services.factory() as s:
        assert ref["waitlist_key"] not in str([step.detail for step in s.query(AgentStep)])


def test_waitlist_offer_credentials_enable_payment(mcp: Mcp) -> None:  # noqa: F811
    ref = queue(mcp, "89160007102")
    assert hold_and_release(mcp)["status"] == "cancelled"
    data = mcp.tool("get_waitlist_status", **ref)["structuredContent"]
    assert data["status"] == "offered" and data["offered_until"]
    booking = {key: data[key] for key in ("booking_id", "access_key")}
    result = mcp.tool("get_payment_link", **booking)
    assert not result["isError"] and result["structuredContent"]["payment_url"]
    with mcp.app.state.services.factory() as s:
        from bron.core.booking import mark_paid

        assert mark_paid(s, s.get(Booking, booking["booking_id"]), mcp.app.state.services.mcp.now())
    data = mcp.tool("get_waitlist_status", **ref)["structuredContent"]
    assert data["status"] == "booked" and data["access_key"] == booking["access_key"]
    assert mcp.tool("cancel_waitlist", **ref)["structuredContent"]["code"] == "waitlist_not_cancellable"


def test_cancel_waiting_entry_is_idempotent_and_skips_offer(mcp: Mcp) -> None:  # noqa: F811
    first = queue(mcp, "89160007103")
    second = queue(mcp, "89160007104")
    for name in ("cancel_waitlist", "cancel_waitlist", "get_waitlist_status"):
        assert mcp.tool(name, **first)["structuredContent"]["status"] == "cancelled"
    hold_and_release(mcp)
    assert mcp.tool("get_waitlist_status", **second)["structuredContent"]["status"] == "offered"


def test_cancel_offered_entry_transfers_hold_to_next(mcp: Mcp) -> None:  # noqa: F811
    first = queue(mcp, "89160007105")
    second = queue(mcp, "89160007106")
    hold_and_release(mcp)
    former = mcp.tool("get_waitlist_status", **first)["structuredContent"]
    assert former["status"] == "offered"
    result = mcp.tool("cancel_waitlist", **first)["structuredContent"]
    assert result["status"] == "cancelled" and "access_key" not in result
    next_offer = mcp.tool("get_waitlist_status", **second)["structuredContent"]
    assert next_offer["status"] == "offered" and next_offer["booking_id"] != former["booking_id"]
    with mcp.app.state.services.factory() as s:
        holds = s.query(Booking).filter_by(status=BookingStatus.HOLD).all()
        assert [b.id for b in holds] == [next_offer["booking_id"]]


def test_expired_offer_hides_credentials_before_worker_runs(mcp: Mcp) -> None:  # noqa: F811
    server = mcp.app.state.services.mcp
    now = datetime(2026, 12, 19, 10, tzinfo=UTC)
    server.now = lambda: now
    ref = queue(mcp, "89160007107")
    hold_and_release(mcp)
    now += timedelta(hours=1)
    data = mcp.tool("get_waitlist_status", **ref)["structuredContent"]
    assert data["status"] == "expired" and "access_key" not in data

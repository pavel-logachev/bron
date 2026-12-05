from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from bron.config import Settings
from bron.core.booking import Booking, BookingStatus, Channel, hold_slot
from bron.core.journal import OwnerTask
from bron.core.models import Tenant
from bron.core.payments import get_or_create_link, poll_payments
from bron.core.refunds import request_cancel
from bron.core.slots import to_utc
from bron.core.timeutil import utcnow
from bron.main import create_app
from bron.seed import seed_yulia
from tests.conftest import add_client
from tests.core.test_refunds import RefundGateway


@pytest.fixture
def owner(tmp_path):
    app = create_app(Settings(database_path=str(tmp_path / "own.db"), yookassa_mcp_token="t"), workers=False)
    services = app.state.services
    with services.factory() as s:
        t = seed_yulia(s)
        s.commit()
        key, tid = t.owner_secret, t.id
    gw = RefundGateway()
    services._gateways[tid] = gw
    return TestClient(app), services, gw, key


async def _paid_and_cancelled(services, gw) -> int:
    now = utcnow()
    with services.factory() as s:
        t = s.scalars(select(Tenant)).one()
        svc = next(x for x in t.services if x.name == "2D")
        b = None
        for d in range(2, 9):  # ближайший рабочий день мастера
            try:
                b = hold_slot(
                    s,
                    tenant=t,
                    service=svc,
                    client=add_client(s, t),
                    start=to_utc(
                        datetime.fromordinal(now.date().toordinal() + d).replace(hour=14), "Europe/Moscow"
                    ),
                    channel=Channel.CHAT,
                    now=now,
                )
                break
            except Exception:  # noqa: S112 – подбираем рабочий день
                continue
        assert b is not None
        await get_or_create_link(s, gw, b, now)
        gw.pay("pay-0001")
        await poll_payments(s, lambda _t: gw, now)
        s.refresh(b)
        assert b.status is BookingStatus.PAID
        request_cancel(s, b, now)
        s.commit()
        return b.id


def test_owner_page_requires_key(owner) -> None:
    c, _, _, key = owner
    assert c.get("/owner/yulia").status_code == 200  # оболочка без данных
    assert c.get("/api/owner/yulia/state", headers={"X-Owner-Key": key}).status_code == 200
    assert c.get("/owner/nope").status_code == 404
    assert c.get("/api/owner/yulia/state", headers={"X-Owner-Key": "nope"}).status_code == 403


async def test_owner_refund_only_by_button(owner) -> None:
    c, services, gw, key = owner
    booking_id = await _paid_and_cancelled(services, gw)
    h = {"X-Owner-Key": key}
    state = c.get("/api/owner/yulia/state", headers=h).json()
    task = state["tasks"][0]
    assert task["kind"] == "refund_request" and task["refundable_rub"] == 1050
    assert state["bookings"][0]["status"] == "cancel_requested"
    r = c.post(f"/api/owner/yulia/tasks/{task['id']}/refund", json={"amount_rub": 2000}, headers=h)
    assert r.status_code == 409  # больше оплаченного нельзя
    r = c.post(f"/api/owner/yulia/tasks/{task['id']}/refund", json={}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["amount"] == "1 050 ₽"
    with services.factory() as s:
        assert s.get(Booking, booking_id) is not None


def test_dismiss_and_foreign_task(owner) -> None:
    c, services, _, key = owner
    with services.factory() as s:
        t = s.scalars(select(Tenant)).one()
        s.add(
            OwnerTask(
                tenant_id=t.id,
                kind="handoff",
                text="позовите человека",
                created_at=utcnow().replace(tzinfo=None),
            )
        )
        s.commit()
        task_id = s.scalars(select(OwnerTask.id)).one()
    h = {"X-Owner-Key": key}
    assert c.get("/api/owner/yulia/state", headers=h).json()["tasks"][0]["title"] == "Клиент просит человека"
    assert c.post(f"/api/owner/yulia/tasks/{task_id}/dismiss", headers=h).json() == {"status": "dismissed"}
    assert c.get("/api/owner/yulia/state", headers=h).json()["tasks"] == []
    assert c.post("/api/owner/yulia/tasks/999/refund", json={}, headers=h).status_code == 404


def test_every_agent_and_mcp_tool_has_journal_label() -> None:
    # Журнал владельца не должен показывать технические имена инструментов.
    from bron.agents.payment_tools import payment_tools
    from bron.agents.tools import BASE_SCHEMAS
    from bron.mcp.server import TOOLS
    from bron.web.owner import STEP_RU

    _, payment_schemas = payment_tools(lambda _: None)
    names = {s["function"]["name"] for s in [*BASE_SCHEMAS, *payment_schemas]} | {t["name"] for t in TOOLS}
    assert names - STEP_RU.keys() == set()

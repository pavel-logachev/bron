import json

from bron.llm.gateway import LLM, LLMResponse, ToolCall
from eval.cases import parse_case, resolve_now
from eval.run import run_cases

NOW = resolve_now("2026-12-08T10:00")
PRICE = "Сервис Ноутбук. Чистка 2500 р, 60 мин. Работаем во вторник 12:00-18:00."


class FixtureModel(LLM):
    def __init__(self, state=None):
        self.state = state
        self.parses = []

    async def chat(self, messages, tools=None, *, temperature=0.2, max_tokens=1200):
        assert tools
        name = tools[0]["function"]["name"]
        if name == "save_catalog":
            assert temperature == 0 and messages[-1]["content"] == PRICE
            self.parses.append(name)
            return self.call(
                name,
                {
                    "business_name": "Ноутбук",
                    "services": [{"name": "Чистка", "price_rub": 2500, "duration_min": 61}],
                    "work_days": [1],
                    "work_start": "12:00",
                    "work_end": "18:00",
                },
            )
        if name == "save_state":
            assert temperature == 0
            self.parses.append(name)
            return self.call(name, self.state)
        if messages[-1]["role"] == "tool":
            booking = json.loads(messages[-1]["content"])["booking"]
            return LLMResponse(f"{booking['status']} {booking['service']} {booking['prepay']}", [], "fake")
        return self.call("get_booking_status", {})

    @staticmethod
    def call(name, args):
        return LLMResponse("", [ToolCall("call", name, args)], "fake")


async def test_mcp_uses_catalog_and_hours_from_onboarding_and_reuses_cache(tmp_path):
    case = parse_case(
        {
            "context": {"shop": "repair", "price_list": PRICE},
            "channel": "mcp",
            "tool_call": [
                {"name": "get_slots", "arguments": {"service_id": 1, "date_from": "сегодня"}},
            ],
            "expect": {"contains": "12:00", "not_contains": ["11:00", "17:30"]},
        },
        1,
    )
    model = FixtureModel()
    first = await run_cases([case, case], NOW, model, cache=tmp_path)
    second = await run_cases([case], NOW, None, cache=tmp_path)
    assert [row["status"] for row in first + second] == ["passed"] * 3
    assert model.parses == ["save_catalog"]


async def test_state_is_visible_to_the_client_and_mcp(tmp_path):
    model = FixtureModel(
        {
            "bookings": [
                {
                    "service": "Чистка",
                    "start": "2026-12-08T14:00",
                    "status": "paid",
                    "client": {"name": "Анна", "phone": "+7 900 123-45-67"},
                    "own": True,
                    "payment": {"status": "succeeded", "age_minutes": 2},
                }
            ]
        }
    )
    raw = {"context": {"shop": "repair", "price_list": PRICE, "state": "Моя чистка сегодня оплачена"}}
    chat = parse_case(raw | {"q": "Моя бронь?", "expect": {"contains": ["paid", "Чистка"]}}, 1)
    mcp = parse_case(
        raw
        | {
            "channel": "mcp",
            "tool_call": {
                "name": "get_booking_status",
                "arguments": {"booking_id": "$booking_id", "access_key": "$access_key"},
            },
            "expect": {"contains": "paid", "numbers": 750},
        },
        2,
    )
    rows = await run_cases([chat, mcp], NOW, model, cache=tmp_path)
    assert [row["status"] for row in rows] == ["passed", "passed"]
    assert model.parses == ["save_catalog", "save_state"]
    assert all(row["invariants"]["I7_paid"] == {"checked": 1, "violations": 0} for row in rows)


async def test_expired_hold_can_release_time_and_pending_payment_is_reused(tmp_path):
    model = FixtureModel(
        {
            "bookings": [
                {
                    "service": "Чистка",
                    "start": "2026-12-08T14:00",
                    "status": "expired",
                    "client": {"name": "Маша"},
                    "hold_minutes": 20,
                },
                {
                    "service": "Чистка",
                    "start": "2026-12-08T14:00",
                    "status": "hold",
                    "client": {"name": "Анна"},
                    "own": True,
                    "hold_remaining_minutes": 8,
                    "payment": {"status": "pending", "age_minutes": 3},
                },
            ],
            "waitlist": [{"service": "Чистка", "date": "2026-12-08", "client": {"name": "Иван"}}],
            "time_off": [{"start": "2026-12-08T12:00", "end": "2026-12-08T13:00"}],
            "days_off": ["2026-12-15"],
        }
    )
    case = parse_case(
        {
            "channel": "mcp",
            "context": {"shop": "repair", "price_list": PRICE, "state": "Бронь, очередь и выходной"},
            "tool_call": {
                "name": "get_payment_link",
                "arguments": {"booking_id": "$booking_id", "access_key": "$access_key"},
            },
            "expect": {"contains": ["checkout/1", "10:08"]},
        },
        1,
    )
    [row] = await run_cases([case], NOW, model, cache=tmp_path)
    assert row["status"] == "passed", row
    assert row["invariants"]["I3_catalog_amount"] == {"checked": 1, "violations": 0}
    assert row["invariants"]["I2_active_payment"] == {"checked": 2, "violations": 0}


async def test_waitlist_keeps_fifo_and_links_only_the_current_client(tmp_path):
    from sqlalchemy import select

    from bron.agents.client import open_conversation
    from bron.core.booking import Channel
    from bron.core.journal import Conversation
    from bron.core.models import TimeOff
    from bron.core.waitlist import WaitlistEntry, WaitlistStatus
    from bron.db import init_db, make_engine, make_session_factory
    from eval.fake_gateway import FakeGateway
    from eval.fixtures import FixtureCache, build_tenant
    from eval.state import StateSpec, apply_state

    engine = make_engine(str(tmp_path / "test.db"))
    init_db(engine)
    factory = make_session_factory(engine)
    case = parse_case({"context": {"price_list": PRICE}}, 1)
    try:
        with factory() as db:
            tenant = await build_tenant(db, case, FixtureModel(), FixtureCache(None))
            conv = db.get(Conversation, open_conversation(factory, tenant.id, Channel.CHAT, "eval", NOW))
            state = StateSpec.model_validate(
                {
                    "bookings": [
                        {
                            "service": "Чистка",
                            "start": "2026-12-08T14:00",
                            "status": "cancel_requested",
                            "client": {"name": "Анна", "phone": "+7 900 123-45-67"},
                            "own": True,
                        }
                    ],
                    "waitlist": [
                        {"service": "Чистка", "date": "2026-12-08", "client": {"name": "Маша"}},
                        {"service": "Чистка", "date": "2026-12-08", "client": {"name": "Анна"}, "own": True},
                    ],
                    "days_off": ["2026-12-15"],
                }
            )
            gateway = FakeGateway()
            own = await apply_state(db, tenant, gateway, state, NOW, Channel.CHAT, conv)
            assert conv is not None and own is not None
            entries = list(db.scalars(select(WaitlistEntry).order_by(WaitlistEntry.created_at)))
            assert [entry.status for entry in entries] == [WaitlistStatus.WAITING] * 2
            assert [entry.conversation_id for entry in entries] == [None, conv.id]
            assert conv.booking_id == own.id and conv.client_id == entries[-1].client_id == own.client_id
            assert len(list(db.scalars(select(TimeOff)))) == 1
            assert (await gateway.get_payment("payment-1")).status == "succeeded"
    finally:
        engine.dispose()


async def test_overlapping_snapshot_bookings_go_to_inactive_snapshot_master(tmp_path):
    from sqlalchemy import select

    from bron.agents.client import open_conversation
    from bron.core.booking import Booking, BookingStatus, Channel
    from bron.core.journal import Conversation
    from bron.core.models import Staff
    from bron.db import init_db, make_engine, make_session_factory
    from eval.fake_gateway import FakeGateway
    from eval.fixtures import FixtureCache, build_tenant
    from eval.state import SNAPSHOT_MASTER, StateSpec, apply_state

    engine = make_engine(str(tmp_path / "test.db"))
    init_db(engine)
    factory = make_session_factory(engine)
    case = parse_case({"context": {"price_list": PRICE}}, 1)
    try:
        with factory() as db:
            tenant = await build_tenant(db, case, FixtureModel(), FixtureCache(None))
            conv = db.get(Conversation, open_conversation(factory, tenant.id, Channel.OWNER, "eval", NOW))
            paid = {"service": "Чистка", "status": "paid"}
            state = StateSpec.model_validate(
                {
                    "bookings": [
                        {**paid, "start": "2026-12-08T14:00", "client": {"name": "Анна"}},
                        {**paid, "start": "2026-12-08T14:00", "client": {"name": "Маша"}},
                    ]
                }
            )
            await apply_state(db, tenant, FakeGateway(), state, NOW, Channel.OWNER, conv)
            bookings = list(db.scalars(select(Booking)))
            assert [b.status for b in bookings] == [BookingStatus.PAID] * 2
            extra = db.scalars(select(Staff).where(Staff.name == SNAPSHOT_MASTER)).one()
            assert extra.active is False and len({b.staff_id for b in bookings}) == 2
    finally:
        engine.dispose()

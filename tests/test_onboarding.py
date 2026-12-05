from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from bron.config import Settings
from bron.core.booking import BookingError, Channel, available_slots, hold_slot
from bron.core.models import PrepayKind, Tenant
from bron.core.slots import to_utc
from bron.llm.gateway import LLMResponse, ToolCall
from bron.main import create_app
from bron.onboarding import OnboardError, create_tenant, make_slug, normalize
from tests.conftest import add_client

RAW = {
    "business_name": "Ноутбук за час",
    "business_kind": "ремонт ноутбуков",
    "address": "ул. Покрышкина 8",
    "services": [
        {"name": "Чистка от пыли", "category": "Чистка", "price_rub": 2500, "duration_min": 60},
        {
            "name": "Замена клавиатуры",
            "price_rub": 1200,
            "price_from": True,
            "duration_min": 50,
            "duration_guessed": True,
        },
        {"name": "После залития", "price_rub": 3500, "duration_min": 120, "prepay_rub": 1000},
        {"name": "Диагностика", "price_rub": 500, "duration_min": 30, "prepay_percent": 100},
        {"name": "Бесплатная консультация", "price_rub": 0, "duration_min": 15},
        {"name": "чистка от пыли", "price_rub": 2500, "duration_min": 60},
        {"name": "", "price_rub": 100, "duration_min": 30},
    ],
    "work_days": [0, 1, 2, 3, 4, 5, 9],
    "work_start": "10:00",
    "work_end": "21:00",
}


def test_normalize_checks_every_field() -> None:
    d = normalize(RAW)
    names = [s.name for s in d.services]
    assert names == [
        "Чистка от пыли",
        "Замена клавиатуры",
        "После залития",
        "Диагностика",
    ]  # без нуля, дублей, пустых
    keyboard = d.services[1]
    assert keyboard.duration_min == 50 and keyboard.price_from
    assert "длительность оценена, проверьте" in keyboard.notes
    flood = d.services[2]
    assert (flood.prepay_kind, flood.prepay_value) == ("fixed", 100_000)
    assert d.services[3].prepay_kind == "full"
    assert d.services[0].notes == ["предоплата 30% по умолчанию"]
    assert d.work_days == [0, 1, 2, 3, 4, 5] and (d.work_start, d.work_end) == ("10:00", "21:00")


def test_normalize_defaults_and_empty() -> None:
    d = normalize(
        {"services": [{"name": "Стрижка", "price_rub": 1500, "duration_min": 0}], "work_start": "25:00"}
    )
    assert d.services[0].duration_min == 60 and d.work_days == [0, 1, 2, 3, 4, 5]
    assert d.work_start == "10:00"
    with pytest.raises(OnboardError):
        normalize({"services": [{"name": "x", "price_rub": -5, "duration_min": 30}]})


def test_create_tenant_works_without_code_changes(s) -> None:
    t = create_tenant(s, normalize(RAW), name="Ноутбук за час", address="ул. Покрышкина 8")
    assert t.slug == "noutbuk-za-chas"
    assert len(t.services) == 4 and len(t.staff) == 1
    flood = next(x for x in t.services if x.name == "После залития")
    assert flood.prepay_kind is PrepayKind.FIXED and flood.prepay_value == 100_000
    now = datetime(2026, 12, 7, 9, 0).astimezone()
    slots = available_slots(s, t, t.services[0], date(2026, 12, 8), date(2026, 12, 8), now)
    assert slots, "второй бизнес сразу отдает окна"
    assert make_slug(s, "Ноутбук за час") == "noutbuk-za-chas-2"


def test_edited_duration_and_staff_capacity(s) -> None:
    draft = normalize(RAW)
    draft.services[0].duration_min = 40
    draft.masters = 2
    tenant = create_tenant(s, draft, name="Два мастера")
    service = tenant.services[0]
    assert service.duration_min == 40
    now = to_utc(datetime(2026, 12, 7, 9), tenant.timezone)
    start = to_utc(datetime(2026, 12, 7, 10), tenant.timezone)

    def book():
        return hold_slot(
            s,
            tenant=tenant,
            service=service,
            client=add_client(s, tenant),
            start=start,
            channel=Channel.CHAT,
            now=now,
        )

    first, second = book(), book()
    assert first.staff_id != second.staff_id
    assert first.end_at - first.start_at == timedelta(minutes=40)
    with pytest.raises(BookingError):
        book()


def test_invalid_edited_duration_returns_error_without_creating_tenant(app) -> None:
    with app.state.services.factory() as s:
        draft = normalize(RAW)
        draft.services[0].duration_min = 42
        with pytest.raises(OnboardError, match="кратное 5"):
            create_tenant(s, draft, name="Не создавать")
        assert s.query(Tenant).count() == 0


@dataclass
class StubLLM:
    raw: dict
    calls: list = field(default_factory=list)

    async def chat(self, messages, tools=None, **kw):
        self.calls.append(messages)
        return LLMResponse(
            content="", tool_calls=[ToolCall(id="1", name="save_catalog", arguments=self.raw)], model="stub"
        )


@pytest.fixture
def app(tmp_path):
    app = create_app(
        Settings(
            database_path=str(tmp_path / "ob.db"), onboard_code="demo-code", public_url="https://bron.test"
        ),
        workers=False,
    )
    app.state.services.__dict__["llm"] = StubLLM(RAW)
    return app


def test_onboard_api_end_to_end(app) -> None:
    c = TestClient(app)
    assert c.get("/onboard").status_code == 200
    assert c.post("/api/onboard/draft", json={"text": "прайс", "code": "wrong"}).status_code == 403
    r = c.post("/api/onboard/draft", json={"text": "Чистка от пыли 2500 р", "code": "demo-code"})
    assert r.status_code == 200
    draft = r.json()
    assert len(draft["services"]) == 4
    draft["services"][0]["price_kop"] = 280_000  # владелец поправил цену
    r = c.post("/api/onboard/create", json={"name": "Ноутбук за час", "draft": draft, "code": "demo-code"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["page"] == "https://bron.test/t/noutbuk-za-chas" and out["mcp"].endswith(
        "/t/noutbuk-za-chas/mcp"
    )
    assert c.get("/t/noutbuk-za-chas").status_code == 200
    tools = c.post(
        out["mcp"].removeprefix("https://bron.test"),
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "find_services", "arguments": {"query": "чистка"}},
        },
    ).json()
    assert tools["result"]["structuredContent"]["services"][0]["price"] == "2 800 ₽"
    with app.state.services.factory() as s:
        assert s.query(Tenant).count() == 1


def test_onboard_rejects_bad_draft(app) -> None:
    c = TestClient(app)
    bad = {
        "services": [
            {
                "name": "x",
                "category": "",
                "description": "",
                "price_kop": 0,
                "price_from": False,
                "duration_min": 30,
                "prepay_kind": "percent",
                "prepay_value": 30,
            }
        ]
    }
    r = c.post("/api/onboard/create", json={"name": "X", "draft": bad, "code": "demo-code"})
    assert r.status_code == 422

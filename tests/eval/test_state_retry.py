"""Разбор состояния кейса: повтор с подсказкой, если модель не вызвала save_state или сломала схему."""

from datetime import UTC, datetime

import pytest

from bron.core.models import Tenant
from bron.llm.gateway import LLM, LLMResponse, ToolCall
from eval.fixtures import FixtureCache
from eval.state import FixtureStateError, parse_state


class Flaky(LLM):
    def __init__(self, replies):
        self.replies = list(replies)
        self.seen = []

    async def chat(self, messages, tools=None, *, temperature=0.2, max_tokens=1200):
        self.seen.append(messages)
        reply = self.replies.pop(0)
        calls = [] if reply is None else [ToolCall("c1", "save_state", reply, "")]
        return LLMResponse("текст", calls, "m", 0, 0, 0, 0.0)


NOW = datetime(2026, 12, 8, 7, tzinfo=UTC)


async def test_retries_until_valid_state() -> None:
    llm = Flaky([None, {"bookings": "не список"}, {"bookings": []}])
    spec = await parse_state(
        "пусто", Tenant(name="X", timezone="Europe/Moscow"), NOW, llm, FixtureCache(None)
    )
    assert spec.bookings == [] and len(llm.seen) == 3
    assert "save_state" in llm.seen[1][-1]["content"]
    assert "bookings" in llm.seen[2][-1]["content"]


async def test_gives_up_after_three_attempts() -> None:
    llm = Flaky([None, None, None])
    with pytest.raises(FixtureStateError):
        await parse_state("пусто", Tenant(name="X", timezone="Europe/Moscow"), NOW, llm, FixtureCache(None))
    assert len(llm.seen) == 3

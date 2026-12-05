import json

from eval.cases import parse_case
from eval.run import main, run_cases


def test_quiet_cli_filters_every_free_text_field(tmp_path, capsys):
    path, output = tmp_path / "cases.jsonl", tmp_path / "result.json"
    case = {
        "id": "m001",
        "q": "секрет вопроса",
        "tags": ["mcp"],
        "context": {"role": "agent", "shop": {"name": "секрет контекста"}},
        "channel": "mcp",
        "tool_call": {"name": "find_services", "arguments": {"query": "2D"}},
        "expect": {"contains": ["секрет проверки"]},
        "reference": "секрет эталона",
        "note": "секрет заметки",
    }
    path.write_text(json.dumps(case, ensure_ascii=False), encoding="utf-8")
    assert main(["--cases", str(path), "--out", str(output), "--quiet", "--now", "2026-12-08T10:00"]) == 0
    raw = output.read_text(encoding="utf-8")
    printed = capsys.readouterr()
    assert all(x not in raw + printed.out + printed.err for x in ["секрет", "Мокрый", "find_services"])
    result = json.loads(raw)
    assert result["cases"][0]["failed_checks"] == ["contains"]
    assert result["summary"]["failed"] == 1
    assert result["summary"]["by_tag"]["mcp"]["total"] == 1


async def test_same_fake_link_and_isolated_database_in_mcp_cases():
    hold = {
        "name": "hold_slot",
        "arguments": {"service_id": 3, "start": "завтра 14:00", "name": "Анна", "email": "a@example.test"},
    }
    link = {
        "name": "get_payment_link",
        "arguments": {"booking_id": "$booking_id", "access_key": "$access_key"},
    }
    raw = {
        "q": "бронь",
        "channel": "mcp",
        "tool_call": [hold, link, link],
        "expect": {"numbers": [1050], "contains": ["checkout/1"]},
    }
    from eval.cases import resolve_now

    results = await run_cases([parse_case(raw, 1), parse_case(raw, 2)], resolve_now("2026-12-08T10:00"), None)
    for result in results:
        assert result["status"] == "passed"
        assert result["invariants"]["I3_catalog_amount"] == {"checked": 1, "violations": 0}
        assert result["tools"] == ["hold_slot", "get_payment_link", "get_payment_link"]


async def test_chat_uses_journal_tokens_and_keeps_errors_private():
    from bron.llm.gateway import LLMError, LLMResponse
    from eval.cases import resolve_now

    class Model:
        async def chat(self, messages, tools):
            if messages[-1]["content"] == "сбой":
                raise LLMError("HTTP 403 секрет провайдера")
            return LLMResponse("ответ", [], "fake", prompt_tokens=55, completion_tokens=8, cost_rub=0.13)

    cases = [
        parse_case({"q": ["начало", "конец"], "expect": {"contains": "ответ"}}, 1),
        parse_case({"q": "сбой"}, 2),
    ]
    good, error = await run_cases(cases, resolve_now("2026-12-08T10:00"), Model())
    assert good["status"] == "passed"
    assert good["prompt_tokens"] == 110 and good["completion_tokens"] == 16 and good["cost_rub"] == 0.26
    assert error["status"] == "error" and error["error"] == "llm_http_403"
    assert "секрет" not in str(error)


async def test_owner_is_skipped_without_agent_even_with_context(monkeypatch):
    from eval import run
    from eval.cases import resolve_now

    monkeypatch.setattr(run, "OWNER_AGENT_FACTORY", None)
    case = parse_case({"q": "Сводка", "context": {"role": "owner", "price_list": "Прайс владельца"}}, 1)
    now = resolve_now("2026-12-08T10:00")
    [row] = await run_cases([case], now, None)
    assert row["status"] == "skipped" and row["reason"] == "owner_agent_missing"
    result = run.make_result([row], "fake", now, quiet=True)
    assert result["summary"]["by_role"]["owner"]["skip_reasons"] == {"owner_agent_missing": 1}
    assert result["summary"]["by_channel_role"]["chat"]["owner"]["total"] == 1


async def test_owner_uses_its_agent_when_available(monkeypatch):
    from types import SimpleNamespace

    from bron.core.booking import Channel
    from bron.llm.gateway import LLM
    from eval import run
    from eval.cases import resolve_now
    from eval.fake_gateway import FakeGateway

    class Owner:
        async def reply(self, ctx, user_text):
            assert ctx.channel == Channel.OWNER
            return SimpleNamespace(text=f"Сводка: {user_text}")

    def owner_agent(llm, gateway):
        assert isinstance(gateway, FakeGateway)
        return Owner()

    monkeypatch.setattr(run, "OWNER_AGENT_FACTORY", owner_agent)
    case = parse_case({"q": "оплаты", "context": {"role": "owner"}, "expect": {"contains": "Сводка"}}, 1)
    [row] = await run_cases([case], resolve_now("2026-12-08T10:00"), LLM(auth="", folder_id="", model=""))
    assert row["status"] == "passed"

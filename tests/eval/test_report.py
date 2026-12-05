from eval.cases import parse_case, resolve_now
from eval.report import render_report
from eval.run import make_result, run_cases


async def test_report_renders_only_aggregates_and_distinguishes_no_checks():
    case = parse_case(
        {
            "id": "private-id",
            "q": "private-text",
            "tags": ["mcp"],
            "channel": "mcp",
            "tool_call": {"name": "find_services"},
            "expect": {"contains": ["service_id"]},
        },
        1,
    )
    now = resolve_now("2026-12-08T10:00")
    rows = await run_cases([case], now, None)
    run = make_result(rows, "deepseek", now, quiet=True)
    report = render_report([("Закрытый", run)])
    assert "| Закрытый | deepseek | 1/1 (100,00%)" in report
    assert "I3_catalog_amount" in report
    assert "private-" not in report
    assert "0/0" in report
    assert "| Роль: client | 1/1" in report
    assert "| mcp / client | 1/1" in report
    assert "| Тег |" not in report

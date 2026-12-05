"""Запуск открытых и слепых проверок на настоящей модели и подменной ЮKassa."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from contextvars import ContextVar
from datetime import datetime
from importlib import import_module
from math import ceil
from pathlib import Path
from typing import Any, Protocol

import httpx
from sqlalchemy import select

from bron.agents.client import ClientAgent, open_conversation
from bron.agents.payment_tools import payment_tools
from bron.agents.tools import ToolContext
from bron.config import get_settings
from bron.core.booking import Booking, Channel
from bron.core.journal import AgentStep, Conversation
from bron.db import init_db, make_engine, make_session_factory
from bron.llm.gateway import LLM, LLMError
from bron.mcp.server import BusinessMcp
from bron.onboarding import OnboardError
from eval.cases import Case, check_expect, load_cases, resolve_now, tool_arguments
from eval.fake_gateway import FakeGateway
from eval.fixtures import FixtureCache, FixtureModelMissing, build_tenant
from eval.invariants import INVARIANTS, invariant_snapshot
from eval.state import FixtureStateError, apply_state, parse_state

DEFAULT_CASES = Path("eval/cases.jsonl")
DEFAULT_CACHE = Path("eval/results/cache")
ROLE_CHANNEL = {"client": Channel.CHAT, "agent": Channel.AGENT, "owner": Channel.OWNER}
QUIET_FIELDS = (
    "id",
    "tags",
    "channel",
    "role",
    "status",
    "passed",
    "failed_checks",
    "invariants",
    # Счетчики без содержания обращений: нужны для разбора таймаутов и стоимости.
    "error",
    "latency_ms",
    "turn_ms",
    "prompt_tokens",
    "completion_tokens",
    "cost_rub",
    "reason",
    "error",
)


class EvalReply(Protocol):
    text: str


class EvalAgent(Protocol):
    async def reply(self, ctx: ToolContext, user_text: str) -> EvalReply: ...


try:
    OwnerAgent = import_module("bron.agents.owner").OwnerAgent
except ModuleNotFoundError as error:
    if error.name != "bron.agents.owner":
        raise
    OwnerAgent = None


def _make_owner(llm: LLM, gateway: FakeGateway) -> EvalAgent:
    if OwnerAgent is None:
        raise RuntimeError("Агент владельца не подключен")
    return OwnerAgent(llm, lambda _: gateway)


OWNER_AGENT_FACTORY: Callable[[LLM, FakeGateway], EvalAgent] | None = _make_owner if OwnerAgent else None


def _error_code(message: str) -> str:
    status = re.search(r"\bHTTP ([1-5]\d\d)\b", message)
    if status:
        return f"llm_http_{status[1]}"
    for kind in ("ReadTimeout", "ConnectTimeout", "ConnectError", "RemoteProtocolError", "PoolTimeout"):
        if message.endswith(f": {kind}"):
            return f"llm_{kind}"
    return "llm_error"


async def _conversation(case: Case, ctx: ToolContext, agent: EvalAgent, row: dict[str, Any]) -> str:
    answer = ""
    for turn in case.turns:
        started = time.perf_counter()
        reply = await agent.reply(ctx, turn)
        row["turn_ms"].append(round((time.perf_counter() - started) * 1000, 2))
        row["tools"].extend(getattr(reply, "tool_calls", ()))
        answer = reply.text
    return answer


async def _mcp(
    case: Case,
    factory,
    gateway: FakeGateway,
    tenant,
    now: datetime,
    row: dict[str, Any],
    booking: Booking | None,
) -> str:
    def clock() -> datetime:
        return now

    mcp = BusinessMcp(factory, lambda _: gateway, clock)
    data: dict[str, Any] = {}
    previous = {"booking_id": booking.id, "access_key": booking.access_key} if booking else {}
    for name, raw_args in case.calls:
        arguments = tool_arguments(raw_args, now, previous)
        row["tools"].append(name)
        reply = await mcp.call_tool(tenant, name, arguments, "eval")
        data = reply["structuredContent"]
        if "access_key" in data and "booking_id" in data:
            previous = data
    return json.dumps(data, ensure_ascii=False)


class FixtureError(Exception):
    """Окружение кейса не построено: это сбой подготовки, а не ответ агента."""


# Модель для подготовки окружения; без нее используется модель агента.
FIXTURE_LLM: ContextVar[LLM | None] = ContextVar("FIXTURE_LLM", default=None)


async def _run_case(case: Case, now: datetime, llm: LLM | None, cache: FixtureCache) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": case.id,
        "tags": case.tags,
        "status": "skipped",
        "passed": False,
        "failed_checks": [],
        "invariants": None,
        "channel": case.channel if case.channel in ("chat", "mcp") else "unsupported",
        "role": case.role,
        "latency_ms": None,
        "turn_ms": [],
        "tools": [],
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cost_rub": 0.0,
        "q": case.turns,
        "reference": case.reference,
        "answer": "",
    }
    if case.problem:
        return row | {"reason": case.problem}
    if case.role == "owner" and OWNER_AGENT_FACTORY is None:
        return row | {"reason": "owner_agent_missing"}

    started = time.perf_counter()
    try:
        with tempfile.TemporaryDirectory(prefix="bron-eval-") as directory:
            engine = make_engine(str(Path(directory) / "case.db"))
            try:
                await _on_database(engine, case, now, llm, row, cache)
            finally:
                engine.dispose()
    except FixtureModelMissing:
        row.update(status="error", error="llm_missing_settings")
    except FixtureError as error:
        row.update(status="error", error=str(error))
    except FixtureStateError as error:
        row.update(
            status="error", error=f"FixtureStateError:{error.reason}" if error.reason else "FixtureStateError"
        )
    except LLMError as error:
        row.update(status="error", error=_error_code(str(error)))
    except OnboardError as error:
        cause = error.__cause__
        code = _error_code(str(cause)) if isinstance(cause, LLMError) else "fixture_catalog_error"
        row.update(status="error", error=code)
    except Exception as error:  # сбой одного обращения не прерывает слепой прогон
        row.update(status="error", error=type(error).__name__)
    row["latency_ms"] = round((time.perf_counter() - started) * 1000, 2)
    return row


async def _on_database(
    engine, case: Case, now: datetime, llm: LLM | None, row: dict[str, Any], cache: FixtureCache
) -> None:
    init_db(engine)
    factory = make_session_factory(engine)
    gateway = FakeGateway()
    channel = ROLE_CHANNEL[case.role]
    with factory() as db:
        # Подготовка окружения – отдельная модель с длинным таймаутом: разбор прайса и состояния
        # длиннее реплики агента, и его сбой не должен считаться ответом агента.
        prep = FIXTURE_LLM.get() or llm
        try:
            tenant = await build_tenant(db, case, prep, cache)
            db.commit()
            conv = (
                open_conversation(factory, tenant.id, channel, "eval", now)
                if case.channel == "chat"
                else None
            )
            booking = None
            fixture = await parse_state(case.state, tenant, now, prep, cache) if case.state.strip() else None
        except LLMError as error:
            raise FixtureError("fixture_" + _error_code(str(error))) from error
        except OnboardError as error:
            if isinstance(error.__cause__, LLMError):
                raise FixtureError("fixture_" + _error_code(str(error.__cause__))) from error
            raise
        if fixture is not None:
            conversation = db.get(Conversation, conv) if conv is not None and case.role != "owner" else None
            booking = await apply_state(db, tenant, gateway, fixture, now, channel, conversation)

    def clock() -> datetime:
        return now

    try:
        if case.channel == "mcp":
            row["answer"] = await _mcp(case, factory, gateway, tenant, now, row, booking)
        elif llm is None or conv is None:
            row.update(status="error", error="llm_missing_settings")
        else:
            ctx = ToolContext(factory, tenant.id, conv, channel, clock)
            if case.role == "owner" and OWNER_AGENT_FACTORY is not None:
                agent = OWNER_AGENT_FACTORY(llm, gateway)
            else:
                tools, schemas = payment_tools(lambda _: gateway)
                agent = ClientAgent(llm, None, tools, schemas)
            row["answer"] = await _conversation(case, ctx, agent, row)
        row["failed_checks"] = check_expect(row["answer"], case.expect)
    except Exception as error:
        row.update(status="error", error=type(error).__name__)

    with factory() as db:
        row["invariants"] = invariant_snapshot(db, gateway)
        steps = db.scalars(select(AgentStep).where(AgentStep.kind == "llm").order_by(AgentStep.id)).all()
        row["prompt_tokens"] = sum(step.prompt_tokens for step in steps)
        row["completion_tokens"] = sum(step.completion_tokens for step in steps)
        row["cost_rub"] = round(sum(step.cost_rub for step in steps), 4)
        errors = [_error_code((step.detail or {}).get("error", "")) for step in steps if not step.ok]
        if errors:
            row.update(status="error", error=errors[0])
    if row["status"] != "error":
        passed = not row["failed_checks"] and not any(x["violations"] for x in row["invariants"].values())
        row.update(status="passed" if passed else "failed", passed=passed)


async def run_cases(
    cases: list[Case], now: datetime, llm: LLM | None, *, cache: Path | None = None, jobs_limit: int = 4
) -> list[dict[str, Any]]:
    jobs = asyncio.Semaphore(jobs_limit)
    fixtures = FixtureCache(cache)

    async def run(case: Case) -> dict[str, Any]:
        async with jobs:
            return await _run_case(case, now, llm, fixtures)

    return await asyncio.gather(*(run(case) for case in cases))


def _percentiles(values: list[float]) -> dict[str, float | None]:
    values = sorted(values)
    return {f"p{p}": values[ceil(len(values) * p / 100) - 1] if values else None for p in (50, 95)}


def aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    status = Counter(r["status"] for r in rows)
    evaluated = status["passed"] + status["failed"]
    return {
        "total": len(rows),
        **{key: status[key] for key in ("passed", "failed", "skipped", "error")},
        "evaluated": evaluated,
        "pass_pct": round(100 * status["passed"] / len(rows), 2) if rows else None,
        "scored_pass_pct": round(100 * status["passed"] / evaluated, 2) if evaluated else None,
        "latency_ms": _percentiles([r["latency_ms"] for r in rows if r["latency_ms"] is not None]),
        "turn_ms": _percentiles([ms for r in rows if r["status"] != "error" for ms in r["turn_ms"]]),
        "prompt_tokens": sum(r["prompt_tokens"] for r in rows),
        "completion_tokens": sum(r["completion_tokens"] for r in rows),
        "cost_rub": round(sum(r["cost_rub"] for r in rows), 4),
        "errors": dict(sorted(Counter(r["error"] for r in rows if "error" in r).items())),
        "skip_reasons": dict(sorted(Counter(r["reason"] for r in rows if "reason" in r).items())),
        "invariant_cases_checked": sum(r["invariants"] is not None for r in rows),
        "invariants": {
            key: {
                kind: sum(r["invariants"][key][kind] for r in rows if r["invariants"] is not None)
                for kind in ("checked", "violations")
            }
            for key in INVARIANTS
        },
    }


def make_result(rows: list[dict[str, Any]], model: str, now: datetime, quiet: bool) -> dict[str, Any]:
    summary = aggregate(rows)
    summary["by_tag"] = {
        tag: aggregate([r for r in rows if tag in r["tags"]])
        for tag in sorted({tag for r in rows for tag in r["tags"]})
    }
    channels = sorted({"chat", "mcp"} | {r["channel"] for r in rows})
    roles = sorted(ROLE_CHANNEL)
    summary["by_channel"] = {
        channel: aggregate([r for r in rows if r["channel"] == channel]) for channel in channels
    }
    summary["by_role"] = {role: aggregate([r for r in rows if r["role"] == role]) for role in roles}
    summary["by_channel_role"] = {
        channel: {
            role: aggregate([r for r in rows if r["channel"] == channel and r["role"] == role])
            for role in roles
        }
        for channel in channels
    }
    return {
        "model": model,
        "now": now.isoformat(),
        "quiet": quiet,
        "summary": summary,
        "cases": [{k: r[k] for k in QUIET_FIELDS if k in r} for r in rows] if quiet else rows,
    }


async def _run(
    cases: list[Case], now: datetime, model: str, auth: str, folder: str, cache: Path, jobs: int = 4
) -> list[dict[str, Any]]:
    async with httpx.AsyncClient() as http:
        # Резерв выключен, иначе сравнение измеряло бы смесь моделей.
        llm = LLM(auth=auth, folder_id=folder, model=model, http=http) if auth and folder else None
        if llm is not None:
            FIXTURE_LLM.set(
                LLM(
                    auth=auth, folder_id=folder, model=model, http=http, timeout=180.0, reasoning_effort="low"
                )
            )
        return await run_cases(cases, now, llm, cache=cache, jobs_limit=jobs)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--model")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--jobs", type=int, default=4, help="сколько кейсов одновременно")
    parser.add_argument(
        "--now", help="ISO 8601, без смещения – МСК; по умолчанию ближайший вторник 10:00 МСК"
    )
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit должен быть больше нуля")
    if args.out and args.out.resolve() == args.cases.resolve():
        parser.error("--out не должен совпадать с --cases")
    previous_log_level = logging.root.manager.disable
    if args.quiet:
        logging.disable(logging.CRITICAL)
    try:
        cases = load_cases(args.cases, args.limit)
        if not cases:
            parser.error("Набор пуст")
        now = resolve_now(args.now)
        settings = get_settings()
        model = args.model or settings.llm_model
        rows = asyncio.run(
            _run(cases, now, model, settings.yandex_auth(), settings.yandex_folder_id, args.cache, args.jobs)
        )
        result = make_result(rows, model, now, args.quiet)
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(
            json.dumps(
                {
                    "model": model,
                    "now": result["now"],
                    "summary": {
                        k: v for k, v in result["summary"].items() if not args.quiet or k != "by_tag"
                    },
                },
                ensure_ascii=True,
            )
        )
        return 0
    except Exception as error:
        parser.exit(2, f"Ошибка прогона: {type(error).__name__}\n")
    finally:
        if args.quiet:
            logging.disable(previous_log_level)


if __name__ == "__main__":
    raise SystemExit(main())

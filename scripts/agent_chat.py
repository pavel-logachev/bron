"""Живой прогон агента клиента на настоящей модели и временной базе.

uv run python scripts/agent_chat.py "хочу 2D в субботу после обеда" "в 15, Аня, 89100001122"
"""

import asyncio
import sys
import tempfile
import time
from pathlib import Path

from bron.agents.client import ClientAgent, open_conversation
from bron.agents.payment_tools import payment_tools
from bron.agents.tools import ToolContext
from bron.config import get_settings
from bron.core.booking import Channel
from bron.core.timeutil import utcnow
from bron.db import init_db, make_engine, make_session_factory
from bron.llm.gateway import LLM, LLMResponse
from bron.seed import seed_yulia
from bron.yookassa.client import YooKassaMCP


def format_metrics(calls: list[LLMResponse], elapsed: float, cost_rub: float) -> str:
    prompt = sum(call.prompt_tokens for call in calls)
    completion = sum(call.completion_tokens for call in calls)
    models = ",".join(dict.fromkeys(call.model for call in calls)) or "-"
    return (
        f"{elapsed:.3f} с, {cost_rub:.4f} ₽, "
        f"prompt_tokens={prompt}, completion_tokens={completion}, models={models}"
    )


async def main(lines: list[str]) -> None:
    st = get_settings()
    db = Path(tempfile.mkdtemp()) / "chat.db"
    engine = make_engine(str(db))
    init_db(engine)
    factory = make_session_factory(engine)
    with factory() as s:
        tid = seed_yulia(s).id
        s.commit()
    conv = open_conversation(factory, tid, Channel.CHAT, "cli", utcnow())
    ctx = ToolContext(factory=factory, tenant_id=tid, conversation_id=conv, channel=Channel.CHAT, now=utcnow)
    calls: list[LLMResponse] = []

    def journal(response: LLMResponse | None, _model: str, _error: str | None) -> None:
        if response is not None:
            calls.append(response)

    llm = LLM(
        auth=st.yandex_auth(),
        folder_id=st.yandex_folder_id,
        model=st.llm_model,
        fallback_model=st.llm_fallback_model,
        journal=journal,
    )
    gw = (
        YooKassaMCP(st.yookassa_mcp_url, st.yookassa_mcp_token)
        if st.yookassa_mcp_token.get_secret_value()
        else None
    )
    tools, schemas = payment_tools(lambda _tid: gw) if gw else ({}, [])
    agent = ClientAgent(llm, None, tools, schemas)
    for line in lines:
        calls.clear()
        t0 = time.monotonic()
        r = await agent.reply(ctx, line)
        metrics = format_metrics(calls, time.monotonic() - t0, r.cost_rub)
        print(f"> {line}\n< {r.text}\n  [{', '.join(r.tool_calls)}] {metrics}\n", flush=True)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))

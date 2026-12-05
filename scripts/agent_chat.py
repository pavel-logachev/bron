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
from bron.llm.gateway import LLM
from bron.seed import seed_yulia
from bron.yookassa.client import YooKassaMCP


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
    llm = LLM(
        auth=st.yandex_auth(),
        folder_id=st.yandex_folder_id,
        model=st.llm_model,
        fallback_model=st.llm_fallback_model,
    )
    gw = (
        YooKassaMCP(st.yookassa_mcp_url, st.yookassa_mcp_token)
        if st.yookassa_mcp_token.get_secret_value()
        else None
    )
    tools, schemas = payment_tools(lambda _tid: gw) if gw else ({}, [])
    agent = ClientAgent(llm, None, tools, schemas)
    for line in lines:
        t0 = time.monotonic()
        r = await agent.reply(ctx, line)
        print(
            f"> {line}\n< {r.text}\n  [{', '.join(r.tool_calls)}] {time.monotonic() - t0:.1f} с, {r.cost_rub} ₽\n"
        )


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))

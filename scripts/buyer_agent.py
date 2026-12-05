"""ИИ-помощник покупателя: чужой агент записывает человека через MCP бизнеса.

Агент не знает ничего о «Брони», кроме адреса MCP. Инструменты он получает из `tools/list`,
вызывает их по JSON-RPC и действует от имени своего человека. Модель – любая с вызовом
инструментов, здесь из Yandex AI Studio.

uv run python scripts/buyer_agent.py https://bron.hack.logachev.net/t/yulia/mcp \
    "Запиши меня на 2D в субботу после 14, я Нина, 89160004455" "да, давай первое"
"""

from __future__ import annotations

import asyncio
import itertools
import json
import sys
import time
from typing import Any

import httpx

from bron.config import get_settings
from bron.llm.gateway import LLM

SYSTEM = (
    "Вы личный ИИ-помощник человека. Вам подключен MCP-сервер бизнеса. Выполните просьбу человека "
    "через его инструменты: найдите услугу, свободное окно по пожеланиям, поставьте бронь на имя и "
    "контакт человека и получите ссылку на предоплату. Оплачивает сам человек по ссылке. "
    "В конце коротко по-русски: что, когда, сколько предоплата и ссылка. Не выдумывайте окна и цены."
)


class McpHttp:
    def __init__(self, url: str) -> None:
        self.url = url
        self.http = httpx.AsyncClient(timeout=60)
        self.session: str | None = None
        self.ids = itertools.count(1)

    async def rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        headers = {"Accept": "application/json, text/event-stream"}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        body = {"jsonrpc": "2.0", "id": next(self.ids), "method": method, "params": params or {}}
        r = await self.http.post(self.url, json=body, headers=headers)
        r.raise_for_status()
        self.session = r.headers.get("Mcp-Session-Id", self.session)
        data = r.json()
        if "error" in data:
            raise RuntimeError(data["error"]["message"])
        return data["result"]

    async def start(self) -> list[dict[str, Any]]:
        info = await self.rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "buyer-agent", "version": "1"},
            },
        )
        await self.http.post(
            self.url,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers={"Mcp-Session-Id": self.session or ""},
        )
        print(f"[mcp] {info['serverInfo']['title']}")
        self.instructions = info.get("instructions", "")
        return (await self.rpc("tools/list"))["tools"]


async def main(url: str, asks: list[str]) -> None:
    st = get_settings()
    llm = LLM(
        auth=st.yandex_auth(),
        folder_id=st.yandex_folder_id,
        model=st.llm_model,
        fallback_model=st.llm_fallback_model,
    )
    mcp = McpHttp(url)
    tools = await mcp.start()
    schemas = [
        {
            "type": "function",
            "function": {"name": t["name"], "description": t["description"], "parameters": t["inputSchema"]},
        }
        for t in tools
    ]
    today = time.strftime("%Y-%m-%d, %A")
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": f"{SYSTEM}\nСегодня {today}.\nПодсказка сервера: {mcp.instructions}"}
    ]
    started = time.monotonic()
    for ask in asks:
        print(f"\n> {ask}")
        messages.append({"role": "user", "content": ask})
        for _ in range(10):
            resp = await llm.chat(messages, schemas)
            if not resp.tool_calls:
                messages.append({"role": "assistant", "content": resp.content})
                print(f"< {resp.content}")
                break
            messages.append(
                {
                    "role": "assistant",
                    "content": resp.content or "",
                    "tool_calls": [
                        {
                            "id": c.id,
                            "type": "function",
                            "function": {
                                "name": c.name,
                                "arguments": json.dumps(c.arguments, ensure_ascii=False),
                            },
                        }
                        for c in resp.tool_calls
                    ],
                }
            )
            for c in resp.tool_calls:
                result = await mcp.rpc("tools/call", {"name": c.name, "arguments": c.arguments})
                text = result["content"][0]["text"]
                print(f"  [mcp] {c.name}({json.dumps(c.arguments, ensure_ascii=False)}) -> {text[:140]}")
                messages.append({"role": "tool", "tool_call_id": c.id, "content": text})
    print(f"\n[{time.monotonic() - started:.1f} с]")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2:]))

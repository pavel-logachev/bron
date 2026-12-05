"""Шлюз языковой модели (ARCHITECTURE §3).

Один OpenAI-совместимый клиент Chat Completions с вызовом инструментов. По умолчанию –
Yandex AI Studio: модели DeepSeek, GLM и YandexGPT работают в российском облаке.
При ошибке или таймауте основной модели запрос повторяется на резервной.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

RETRIES = 1
RETRY_DELAY = 1.0  # секунды
YANDEX_URL = "https://llm.api.cloud.yandex.net/v1/chat/completions"

# Цена за 1 млн токенов (вход, выход), ₽, Yandex AI Studio. Для журнала и экономики,
# сверяется с тарифами перед расчетом в docs/ECONOMICS.md.
PRICE_PER_1M: dict[str, tuple[float, float]] = {
    "deepseek-v4.1-flash/latest": (300, 500),
    "glm-5.4/latest": (600, 1200),
    "yandexgpt/latest": (800, 800),
    "aliceai-llm-flash/latest": (100, 200),
}


class LLMError(Exception):
    pass


class TransientLLMError(LLMError):
    """Таймаут, обрыв или перегрузка: тот же запрос имеет смысл повторить."""


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    raw_arguments: str = ""


@dataclass
class LLMResponse:
    content: str
    tool_calls: list[ToolCall]
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    duration_ms: int = 0
    cost_rub: float = 0.0
    raw_message: dict[str, Any] = field(default_factory=dict)


Journal = Callable[[LLMResponse | None, str, str | None], None]


def _cost(model: str, prompt: int, completion: int) -> float:
    inp, out = PRICE_PER_1M.get(model, (0.0, 0.0))
    return round((prompt * inp + completion * out) / 1_000_000, 4)


def _parse_tool_calls(message: dict[str, Any]) -> list[ToolCall]:
    calls = []
    for tc in message.get("tool_calls") or []:
        fn = tc.get("function") or {}
        raw = fn.get("arguments") or "{}"
        try:
            args = json.loads(raw) if isinstance(raw, str) else dict(raw)
        except json.JSONDecodeError:
            args = {"_invalid_json": raw}
        calls.append(
            ToolCall(
                id=tc.get("id") or fn.get("name", ""),
                name=fn.get("name", ""),
                arguments=args,
                raw_arguments=str(raw),
            )
        )
    return calls


class LLM:
    """Клиент модели с резервом. `auth` – готовое значение заголовка Authorization."""

    def __init__(
        self,
        *,
        auth: str,
        folder_id: str,
        model: str,
        fallback_model: str | None = None,
        url: str = YANDEX_URL,
        timeout: float = 40.0,
        http: httpx.AsyncClient | None = None,
        journal: Journal | None = None,
        reasoning_effort: str | None = None,
    ) -> None:
        self._auth = auth
        # none | low | medium | high. Пусто – по умолчанию модели. Рассуждения тратят max_tokens.
        self.reasoning_effort = reasoning_effort
        self.folder_id = folder_id
        self.model = model
        self.fallback_model = fallback_model
        self.url = url
        self.timeout = timeout
        self._http = http
        self.journal = journal

    def __repr__(self) -> str:
        return f"LLM(model={self.model!r}, fallback={self.fallback_model!r})"

    def _model_uri(self, model: str) -> str:
        return model if model.startswith("gpt://") else f"gpt://{self.folder_id}/{model}"

    async def _once(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        temperature: float,
        max_tokens: int,
    ) -> LLMResponse:
        body: dict[str, Any] = {
            "model": self._model_uri(model),
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if tools:
            body["tools"] = tools
        if self.reasoning_effort:
            body["reasoning_effort"] = self.reasoning_effort
        headers = {"Authorization": self._auth, "x-folder-id": self.folder_id}
        started = time.monotonic()
        client = self._http or httpx.AsyncClient(timeout=self.timeout)
        try:
            r = await client.post(self.url, json=body, headers=headers, timeout=self.timeout)
        except (httpx.TimeoutException, httpx.TransportError) as e:
            raise TransientLLMError(f"{model}: {type(e).__name__}") from e
        except httpx.HTTPError as e:
            raise LLMError(f"{model}: {type(e).__name__}") from e
        finally:
            if self._http is None:
                await client.aclose()
        if r.status_code == 429 or r.status_code >= 500:
            raise TransientLLMError(f"{model}: HTTP {r.status_code} {r.text[:300]}")
        if r.status_code != 200:
            raise LLMError(f"{model}: HTTP {r.status_code} {r.text[:300]}")
        data = r.json()
        message = (data.get("choices") or [{}])[0].get("message") or {}
        usage = data.get("usage") or {}
        p, c = int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)
        return LLMResponse(
            content=message.get("content") or "",
            tool_calls=_parse_tool_calls(message),
            model=model,
            prompt_tokens=p,
            completion_tokens=c,
            duration_ms=int((time.monotonic() - started) * 1000),
            cost_rub=_cost(model, p, c),
            raw_message=message,
        )

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        temperature: float = 0.2,
        max_tokens: int = 1200,
    ) -> LLMResponse:
        models = [self.model] + ([self.fallback_model] if self.fallback_model else [])
        last: Exception | None = None
        # Каждая модель: попытка и один повтор при временном сбое, затем резервная модель.
        attempts = [(m, n) for m in models for n in range(RETRIES + 1)]
        for m, n in attempts:
            if n and not isinstance(last, TransientLLMError):
                continue
            if n:
                await asyncio.sleep(RETRY_DELAY * n)
            try:
                resp = await self._once(m, messages, tools, temperature, max_tokens)
                if self.journal:
                    self.journal(resp, m, None)
                return resp
            except LLMError as e:
                last = e
                if self.journal:
                    self.journal(None, m, str(e))
        raise LLMError(f"Модели недоступны: {last}")

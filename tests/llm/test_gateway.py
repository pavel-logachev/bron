import json

import httpx
import pytest

from bron.llm import gateway
from bron.llm.gateway import LLM, LLMError


@pytest.fixture(autouse=True)
def no_retry_delay(monkeypatch):
    monkeypatch.setattr(gateway, "RETRY_DELAY", 0)


def make(handler, journal=None, fallback="glm-5.4/latest") -> LLM:
    return LLM(
        auth="Api-Key secret-key",
        folder_id="folder1",
        model="deepseek-v4.1-flash/latest",
        fallback_model=fallback,
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        journal=journal,
    )


def ok_tool_call(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    assert body["model"] == "gpt://folder1/deepseek-v4.1-flash/latest"
    assert request.headers["authorization"] == "Api-Key secret-key"
    assert request.headers["x-folder-id"] == "folder1"
    assert body["tools"][0]["function"]["name"] == "get_slots"
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "c1",
                                "type": "function",
                                "function": {
                                    "name": "get_slots",
                                    "arguments": '{"service":"2D","date":"2026-12-06"}',
                                },
                            }
                        ],
                    }
                }
            ],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 200},
        },
    )


TOOLS = [
    {
        "type": "function",
        "function": {"name": "get_slots", "parameters": {"type": "object", "properties": {}}},
    }
]


async def test_tool_call_parsed_and_cost_counted() -> None:
    log = []
    llm = make(ok_tool_call, journal=lambda r, m, e: log.append((m, e, r.cost_rub if r else None)))
    r = await llm.chat([{"role": "user", "content": "хочу 2D в субботу"}], TOOLS)
    assert r.tool_calls[0].name == "get_slots"
    assert r.tool_calls[0].arguments == {"service": "2D", "date": "2026-12-06"}
    assert r.cost_rub == pytest.approx(0.4)  # 1000 * 300/1e6 + 200 * 500/1e6
    assert log == [("deepseek-v4.1-flash/latest", None, pytest.approx(0.4))]


async def test_fallback_on_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        if "deepseek" in model:
            return httpx.Response(503, text="busy")
        return httpx.Response(200, json={"choices": [{"message": {"content": "Здравствуйте!"}}], "usage": {}})

    r = await make(handler).chat([{"role": "user", "content": "привет"}])
    assert r.model == "glm-5.4/latest"
    assert r.content == "Здравствуйте!"


async def test_timeout_retried_on_same_model_before_fallback() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content)["model"])
        if len(calls) == 1:
            raise httpx.ReadTimeout("slow")
        return httpx.Response(200, json={"choices": [{"message": {"content": "Да"}}], "usage": {}})

    r = await make(handler).chat([{"role": "user", "content": "привет"}])
    assert r.model == "deepseek-v4.1-flash/latest" and len(calls) == 2


async def test_client_error_not_retried() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content)["model"])
        if "deepseek" in calls[-1]:
            return httpx.Response(400, text="bad request")
        return httpx.Response(200, json={"choices": [{"message": {"content": "Да"}}], "usage": {}})

    r = await make(handler).chat([{"role": "user", "content": "привет"}])
    assert r.model == "glm-5.4/latest"
    assert [m.split("/")[-2] for m in calls] == ["deepseek-v4.1-flash", "glm-5.4"]


async def test_all_models_down() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timeout")

    with pytest.raises(LLMError):
        await make(handler).chat([{"role": "user", "content": "привет"}])


async def test_bad_json_arguments_do_not_crash() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "tool_calls": [
                                {"id": "c1", "function": {"name": "get_slots", "arguments": "{oops"}}
                            ]
                        }
                    }
                ]
            },
        )

    r = await make(handler, fallback=None).chat([{"role": "user", "content": "x"}], TOOLS)
    assert r.tool_calls[0].arguments == {"_invalid_json": "{oops"}


def test_repr_has_no_secret() -> None:
    assert "secret" not in repr(make(ok_tool_call))


async def test_reasoning_effort_sent_only_when_set() -> None:
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "Да"}}], "usage": {}})

    await make(handler).chat([{"role": "user", "content": "x"}])
    llm = make(handler)
    llm.reasoning_effort = "low"
    await llm.chat([{"role": "user", "content": "x"}])
    assert "reasoning_effort" not in bodies[0] and bodies[1]["reasoning_effort"] == "low"

import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest

from bron.yookassa.client import YooKassaMCP
from bron.yookassa.errors import Forbidden, InvalidRequest, NotFound, Transport
from bron.yookassa.receipt import ReceiptItem, build_receipt

URL = "https://example.test/mcp"
TOKEN = "test-credential-never-journal"
PAYMENT = {"id": "p-1", "status": "pending", "amount": {"value": "10.00", "currency": "RUB"}}


def rpc(request, result, *, sse=False, headers=None):
    body = {"id": request["id"], "jsonrpc": "2.0", "result": result}
    if sse:
        return httpx.Response(
            200,
            text=f': keepalive\n\nevent: message\ndata: {{"jsonrpc":"2.0","method":"ping"}}\n\n'
            f"data: {{\ndata: {json.dumps(body)[1:]}\n\n",
            headers={"Content-Type": "text/event-stream", **(headers or {})},
        )
    return httpx.Response(200, json=body, headers=headers)


def handshake(request, *, session=None):
    if request["method"] == "initialize":
        return rpc(
            request,
            {"protocolVersion": "2025-06-18"},
            headers={"Mcp-Session-Id": session} if session else None,
        )
    if request["method"] == "notifications/initialized":
        assert "id" not in request
        return httpx.Response(202)
    raise AssertionError(f"Неожиданный метод: {request['method']}")


def receipt():
    return build_receipt("smoke@example.com", [ReceiptItem("Bron smoke", 1000, 1)], 1, "full_prepayment")


def test_handshake_list_and_sse_get():
    methods = []

    def handle(req):
        request = json.loads(req.content)
        method = request["method"]
        methods.append(method)
        assert req.headers["Authorization"] == f"Bearer {TOKEN}"
        assert req.headers["Accept"] == "application/json, text/event-stream"
        assert req.extensions["timeout"]["read"] == 15
        if method == "initialize":
            assert req.headers.get("Mcp-Session-Id") is None
        else:
            assert req.headers["Mcp-Session-Id"] == "session-1"
            assert req.headers["MCP-Protocol-Version"] == "2025-06-18"
        if method == "tools/list":
            return rpc(request, {"tools": [{"name": "get_payment"}]})
        if method == "tools/call":
            assert request["params"] == {"name": "get_payment", "arguments": {"id": "p-1"}}
            return rpc(
                request,
                {"structuredContent": PAYMENT, "content": [{"type": "text", "text": "unused"}]},
                sse=True,
            )
        return handshake(request, session="session-1")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            async with YooKassaMCP(URL, TOKEN, http_client=http) as client:
                await client.initialize()
                assert await client.list_tools() == [{"name": "get_payment"}]
                payment = await client.get_payment("p-1")
                assert (payment.id, payment.status, payment.amount_kop) == ("p-1", "pending", 1000)
            assert not http.is_closed

    asyncio.run(run())
    assert methods == ["initialize", "notifications/initialized", "tools/list", "tools/call"]


@pytest.mark.parametrize(
    ("code", "error_type"),
    [("not_found", NotFound), ("forbidden", Forbidden), ("invalid_request", InvalidRequest)],
)
def test_tool_error_is_typed_and_not_retried(code, error_type):
    attempts = []

    def handle(req):
        request = json.loads(req.content)
        if request["method"] != "tools/call":
            return handshake(request)
        attempts.append(request)
        return rpc(
            request,
            {
                "isError": True,
                "content": [{"type": "text", "text": f"code: {code}\ndescription: Недоступно\nfield: id"}],
            },
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            client = YooKassaMCP(URL, TOKEN, http_client=http)
            with pytest.raises(error_type) as caught:
                await client.get_payment("p-1")
            assert (caught.value.code, caught.value.description, caught.value.field) == (
                code,
                "Недоступно",
                "id",
            )
            assert not caught.value.retryable

    asyncio.run(run())
    assert len(attempts) == 1


@pytest.mark.parametrize(
    ("text", "error_type", "code", "description", "field"),
    [
        (
            "not_found\nIncorrect payment ID.\npayment_id",
            NotFound,
            "not_found",
            "Incorrect payment ID.",
            "payment_id",
        ),
        (
            "Tool (get_payment) input validation failed: JSON schema validation errors: [/id: too short]",
            InvalidRequest,
            "invalid_request",
            None,
            "id",
        ),
    ],
)
def test_live_plaintext_errors(text, error_type, code, description, field):
    def handle(req):
        request = json.loads(req.content)
        if request["method"] != "tools/call":
            return handshake(request)
        return rpc(request, {"isError": True, "content": [{"type": "text", "text": text}]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            client = YooKassaMCP(URL, TOKEN, http_client=http)
            with pytest.raises(error_type) as caught:
                await client.get_payment("p-1")
            assert (caught.value.code, caught.value.description, caught.value.field) == (
                code,
                description or text,
                field,
            )

    asyncio.run(run())


def test_read_retries_timeout_and_5xx():
    attempts = []

    def handle(req):
        request = json.loads(req.content)
        if request["method"] != "tools/call":
            return handshake(request)
        attempts.append(request["id"])
        if len(attempts) == 1:
            raise httpx.ReadTimeout("timeout", request=req)
        if len(attempts) == 2:
            return httpx.Response(503)
        return rpc(request, {"content": [{"type": "text", "text": json.dumps(PAYMENT)}]})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            assert (await YooKassaMCP(URL, TOKEN, http_client=http).get_payment("p-1")).id == "p-1"

    asyncio.run(run())
    assert len(set(attempts)) == 3


@pytest.mark.parametrize("http_status", [400, 404])
def test_expired_session_is_reinitialized_on_read(http_status):
    sessions = []

    def handle(req):
        request = json.loads(req.content)
        if request["method"] == "initialize":
            sessions.append(f"session-{len(sessions) + 1}")
        if request["method"] != "tools/call":
            return handshake(request, session=sessions[-1])
        assert req.headers["Mcp-Session-Id"] == sessions[-1]
        if len(sessions) == 1:
            return httpx.Response(http_status, json={"error": {"message": "Session not found"}})
        return rpc(request, {"structuredContent": PAYMENT})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            assert (await YooKassaMCP(URL, TOKEN, http_client=http).get_payment("p-1")).id == "p-1"

    asyncio.run(run())
    assert sessions == ["session-1", "session-2"]


@pytest.mark.parametrize("tool", ["create_payment", "create_refund"])
@pytest.mark.parametrize("failure", ["timeout", "server", "session"])
def test_write_never_retried_and_journal_omits_contact(tool, failure):
    attempts, entries = [], []

    def handle(req):
        request = json.loads(req.content)
        if request["method"] != "tools/call":
            return handshake(request, session="session-1")
        assert request["params"]["name"] == tool
        args = request["params"]["arguments"]
        attempts.append(args)
        assert args["receipt"]["customer"] == {"email": "smoke@example.com"}
        if failure == "timeout":
            raise httpx.ReadTimeout(f"timeout with {TOKEN}", request=req)
        return httpx.Response(503 if failure == "server" else 404)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            client = YooKassaMCP(URL, TOKEN, http_client=http, journal=lambda *entry: entries.append(entry))
            assert TOKEN not in repr(client)
            with pytest.raises(Transport) as caught:
                if tool == "create_payment":
                    await client.create_payment(1000, TOKEN, receipt())
                else:
                    await client.create_refund("p-1", 1000, TOKEN, receipt())
            assert TOKEN not in str(caught.value)
            assert not caught.value.retryable

    asyncio.run(run())
    assert len(attempts) == len(entries) == 1
    name, payment_id, refund_id, booking_id, duration_ms, ok, error_code = entries[0]
    assert name == tool and duration_ms >= 0 and not ok and error_code
    assert payment_id == ("p-1" if tool == "create_refund" else None)
    assert refund_id is None and booking_id is None
    assert "smoke@example.com" not in repr(entries) and TOKEN not in repr(entries)


def test_calls_use_live_names_and_return_typed_data():
    refund = {**PAYMENT, "id": "r-1", "payment_id": "p-1", "status": "succeeded"}
    fiscal = {
        "id": "rc-1",
        "type": "refund",
        "status": "succeeded",
        "refund_id": "r-1",
        "fiscal_attribute": "123",
    }
    results = {
        "create_payment": (
            "id: p-1\nstatus: pending\namount.value: 10.00\namount.currency: RUB\n"
            "confirmation_url: https://example.test/pay:p-1\ncreated_at: 2026-12-05T09:02:00Z"
        ),
        "get_payments": {"items": [PAYMENT], "next_cursor": "next"},
        "create_refund": refund,
        "get_refund": refund,
        "get_refunds": {"items": [refund]},
        "get_receipts": {"items": [fiscal]},
    }
    calls = {}

    def handle(req):
        request = json.loads(req.content)
        if request["method"] != "tools/call":
            return handshake(request)
        tool = request["params"]["name"]
        calls[tool] = request["params"]["arguments"]
        data = results[tool]
        result = (
            {"structuredContent": data}
            if isinstance(data, dict)
            else {"content": [{"type": "text", "text": data}]}
        )
        return rpc(request, result)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            client = YooKassaMCP(URL, TOKEN, http_client=http)
            payment = await client.create_payment(
                1000, "Bron smoke", receipt(), save_payment_method="optional"
            )
            assert payment.confirmation_url == "https://example.test/pay:p-1"
            assert payment.created_at == datetime(2026, 12, 5, 9, 2, tzinfo=UTC)
            assert (await client.list_payments(limit=3, status="pending")).next_cursor == "next"
            assert (await client.create_refund("p-1", 1000, "Отмена", receipt())).status == "succeeded"
            assert (await client.get_refund("r-1")).amount_kop == 1000
            assert (await client.list_refunds(payment_id="p-1"))[0].id == "r-1"
            assert (await client.get_receipts(refund_id="r-1"))[0].fiscal_attribute == "123"

    asyncio.run(run())
    assert calls["create_payment"]["amount"] == PAYMENT["amount"]
    assert calls["create_payment"]["save_payment_method"] == "optional"
    assert calls["get_payments"] == {"limit": 3, "status": "pending"}
    assert calls["get_refunds"] == {"payment_id": "p-1"}
    assert calls["get_receipts"] == {"refund_id": "r-1"}


@pytest.mark.parametrize("tool", ["create_payment", "create_refund"])
def test_write_rejects_mismatched_receipt_before_http(tool):
    def handle(_req):
        pytest.fail("Сеть не должна вызываться")

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            client = YooKassaMCP(URL, TOKEN, http_client=http)
            with pytest.raises(ValueError, match="не совпадает"):
                if tool == "create_payment":
                    await client.create_payment(999, "Bron smoke", receipt())
                else:
                    await client.create_refund("p-1", 999, "Отмена", receipt())

    asyncio.run(run())

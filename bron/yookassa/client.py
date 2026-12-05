"""Асинхронный клиент Streamable HTTP для MCP ЮKassa."""

import asyncio
import itertools
import json
import re
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from time import perf_counter
from types import TracebackType
from typing import Any, Literal, Self

import httpx
from pydantic import SecretStr

from bron.yookassa._decode import (
    object_data,
    page_data,
    payment_data,
    receipt_data,
    refund_data,
    tool_data,
    tool_error,
)
from bron.yookassa.errors import Forbidden, InvalidRequest, Transport, YooKassaError
from bron.yookassa.models import Page, Payment, ReceiptInfo, Refund
from bron.yookassa.money import parse_kopecks, rub_amount
from bron.yookassa.receipt import Receipt, validate_receipt_amount

JsonObject = dict[str, Any]
Journal = Callable[[str, str | None, str | None, int | None, int, bool, str | None], None]
SavePaymentMethod = Literal["required", "optional", "none"]
_TIMEOUT = 15.0
_PROTOCOL_VERSION = "2025-06-18"
_READ_TOOLS = {"get_payment", "get_payments", "get_refund", "get_refunds", "get_receipts", "get_invoice"}
_RECEIPT_TOOLS = {"create_payment", "create_refund", "create_invoice"}
_SESSION_ERROR = re.compile(r"\bsession\b|mcp-session-id", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class _Session:
    id: str | None
    protocol: str


class _ExpiredSession(Transport):
    pass


def _provided(**args: Any) -> JsonObject:
    return {key: value for key, value in args.items() if value is not None}


def _receipt_payload(receipt: Receipt | Mapping[str, Any]) -> Mapping[str, Any]:
    return receipt.to_mcp() if isinstance(receipt, Receipt) else dict(receipt)


def _validate_write(args: JsonObject) -> None:
    amount, receipt = args.get("amount"), args.get("receipt")
    if not isinstance(amount, Mapping) or amount.get("currency") != "RUB":
        raise ValueError("Сумма операции должна быть в RUB")
    if not isinstance(receipt, Mapping):
        raise ValueError("Для операции обязателен чек")
    validate_receipt_amount(receipt, parse_kopecks(amount.get("value")))


async def _sse_events(lines: AsyncIterator[str]) -> AsyncIterator[Any]:
    data: list[str] = []
    async for line in lines:
        if not line and data:
            yield json.loads("\n".join(data))
            data.clear()
        elif line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
    if data:
        yield json.loads("\n".join(data))


class YooKassaMCP:
    """Вызывает инструменты магазина и не повторяет операции записи."""

    def __init__(
        self,
        url: str,
        token: str | SecretStr,
        http_client: httpx.AsyncClient | None = None,
        journal: Journal | None = None,
    ) -> None:
        self._url = url
        self._token = token if isinstance(token, SecretStr) else SecretStr(token)
        if not self._token.get_secret_value():
            raise ValueError("Нужен токен MCP ЮKassa")
        self._owns_http = http_client is None
        self._http = http_client if http_client is not None else httpx.AsyncClient()
        self._journal = journal
        self._session: _Session | None = None
        self._initialize_lock = asyncio.Lock()
        self._ids = itertools.count(1)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, _type: type[BaseException] | None, _value: BaseException | None, _trace: TracebackType | None
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Закрывает только собственный HTTP-клиент."""
        if self._owns_http:
            await self._http.aclose()

    def _redact(self, text: str) -> str:
        return text.replace(self._token.get_secret_value(), "***")

    def _sanitize(self, data: Any) -> Any:
        if isinstance(data, str):
            return self._redact(data)
        if isinstance(data, (list, tuple)):
            return [self._sanitize(value) for value in data]
        if isinstance(data, Mapping):
            return {self._redact(key): self._sanitize(value) for key, value in data.items()}
        return data

    def _journal_id(self, value: Any) -> str | None:
        if (
            isinstance(value, str)
            and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", value)
            and self._token.get_secret_value() not in value
        ):
            return value
        return None

    async def _rpc(
        self,
        method: str,
        params: JsonObject,
        session: _Session | None,
        *,
        notification: bool = False,
    ) -> tuple[JsonObject, str | None]:
        payload: JsonObject = {"jsonrpc": "2.0", "method": method, "params": params}
        request_id = None if notification else next(self._ids)
        if request_id is not None:
            payload["id"] = request_id
        headers = {
            "Authorization": f"Bearer {self._token.get_secret_value()}",
            "Accept": "application/json, text/event-stream",
        }
        if session is not None:
            headers["MCP-Protocol-Version"] = session.protocol
            if session.id:
                headers["Mcp-Session-Id"] = session.id
        try:
            async with (
                asyncio.timeout(_TIMEOUT),
                self._http.stream(
                    "POST", self._url, json=payload, headers=headers, timeout=_TIMEOUT, follow_redirects=False
                ) as response,
            ):
                await self._check_http(response, session)
                if notification:
                    return {}, None
                if response.headers.get("content-type", "").split(";", 1)[0].strip() == "text/event-stream":
                    async for event in _sse_events(response.aiter_lines()):
                        if isinstance(event, dict) and event.get("id") == request_id:
                            envelope = event
                            break
                    else:
                        raise Transport("invalid_response", "В потоке SSE нет ответа на запрос")
                else:
                    envelope = json.loads(await response.aread())
                session_id = response.headers.get("Mcp-Session-Id")
        except (TimeoutError, httpx.TransportError):
            raise Transport("transport_error", "Сбой сети или таймаут MCP", retryable=True) from None
        except (ValueError, httpx.DecodingError):
            raise Transport("invalid_response", "Некорректный ответ MCP") from None
        if (
            not isinstance(envelope, dict)
            or envelope.get("jsonrpc") != "2.0"
            or envelope.get("id") != request_id
        ):
            raise Transport("invalid_response", "Некорректный конверт JSON-RPC")
        if "error" in envelope:
            raise Transport("rpc_error", "Сервер вернул ошибку JSON-RPC")
        return object_data(envelope.get("result")), session_id

    @staticmethod
    async def _check_http(response: httpx.Response, session: _Session | None) -> None:
        status = response.status_code
        if response.is_success:
            return
        if (
            session is not None
            and session.id
            and (
                status == 404
                or (
                    status == 400 and _SESSION_ERROR.search((await response.aread()).decode(errors="replace"))
                )
            )
        ):
            raise _ExpiredSession("session_expired", "Сессия MCP недействительна", retryable=True)
        if status in (401, 403):
            raise Forbidden("forbidden", f"Доступ к MCP отклонен (HTTP {status})")
        if status == 400:
            raise InvalidRequest("invalid_request", "Сервер MCP отклонил запрос (HTTP 400)")
        raise Transport("http_error", f"Сервер MCP вернул HTTP {status}", retryable=500 <= status <= 599)

    async def _get_session(self) -> _Session:
        async with self._initialize_lock:
            if self._session is None:
                data, session_id = await self._rpc(
                    "initialize",
                    {
                        "protocolVersion": _PROTOCOL_VERSION,
                        "capabilities": {},
                        "clientInfo": {"name": "bron", "version": "0.1.0"},
                    },
                    None,
                )
                protocol = data.get("protocolVersion")
                if protocol not in (_PROTOCOL_VERSION, "2025-03-26", "2025-11-25"):
                    raise Transport("invalid_response", "Сервер согласовал неподдерживаемую версию MCP")
                session = _Session(session_id, protocol)
                await self._rpc("notifications/initialized", {}, session, notification=True)
                self._session = session
            return self._session

    async def initialize(self) -> None:
        """Устанавливает сессию MCP, если ее еще нет."""
        await self._get_session()

    async def list_tools(self) -> list[JsonObject]:
        """Возвращает список схем инструментов MCP."""
        tools: list[JsonObject] = []
        cursor: str | None = None
        seen: set[str] = set()
        while True:
            session = await self._get_session()
            try:
                result, _ = await self._rpc("tools/list", _provided(cursor=cursor), session)
            except _ExpiredSession as exc:
                if self._session is session:
                    self._session = None
                raise Transport(exc.code, exc.description) from None
            batch = result.get("tools")
            if not isinstance(batch, list):
                raise Transport("invalid_response", "В tools/list нет списка tools")
            tools.extend(self._sanitize(object_data(tool)) for tool in batch)
            cursor = result.get("nextCursor")
            if cursor is None:
                return tools
            if not isinstance(cursor, str) or cursor in seen:
                raise Transport("invalid_response", "Некорректный курсор tools/list")
            seen.add(cursor)

    async def call(self, name: str, args: Mapping[str, Any]) -> Any:
        """Вызывает инструмент и извлекает данные из результата MCP."""
        return await self._invoke(name, dict(args), lambda data: data)

    async def _invoke[T](
        self, name: str, args: JsonObject, decode: Callable[[Any], T], *, booking_id: int | None = None
    ) -> T:
        if name in _RECEIPT_TOOLS:
            _validate_write(args)
        read = name in _READ_TOOLS
        retries = 2 if read else 0
        for attempt in range(retries + 1):
            started = perf_counter()
            error_code: str | None = "interrupted"
            session = None
            result = None
            try:
                session = await self._get_session()
                data, _ = await self._rpc("tools/call", {"name": name, "arguments": args}, session)
                result = tool_data(data)
                if data.get("isError") is True:
                    raise tool_error(result, self._redact)
                decoded = decode(self._sanitize(result))
                error_code = None
                return decoded
            except YooKassaError as exc:
                error_code = exc.code
                if isinstance(exc, _ExpiredSession) and self._session is session:
                    self._session = None
                if not read and exc.retryable:
                    raise Transport(exc.code, exc.description) from None
                if not exc.retryable or attempt == retries:
                    raise
            finally:
                if self._journal is not None:
                    # Сбой журнала не должен маскировать результат уже отправленной записи.
                    with suppress(Exception):
                        # Для возврата связываем строку с исходным платежом, а не с id возврата.
                        fields = result if error_code is None and isinstance(result, dict) else {}
                        payment_id, refund_id = None, None
                        if name == "get_payment":
                            payment_id = args.get("id")
                        elif name == "create_payment":
                            payment_id = fields.get("id")
                        elif name in ("create_refund", "get_refund"):
                            payment_id = fields.get("payment_id") or args.get("payment_id")
                            if name == "get_refund":
                                refund_id = args.get("id")
                        self._journal(
                            self._redact(name),
                            self._journal_id(payment_id),
                            self._journal_id(refund_id),
                            booking_id,
                            round((perf_counter() - started) * 1000),
                            error_code is None,
                            error_code,
                        )
            await asyncio.sleep(0.1 * (attempt + 1))
        raise AssertionError("Цикл MCP завершился без результата")

    async def create_payment(
        self,
        amount_kop: int,
        description: str,
        receipt: Receipt | Mapping[str, Any],
        save_payment_method: SavePaymentMethod | None = None,
        payment_method_id: str | None = None,
        *,
        booking_id: int | None = None,
    ) -> Payment:
        """Создает платеж с чеком без повторов."""
        return await self._invoke(
            "create_payment",
            _provided(
                amount=rub_amount(amount_kop),
                description=description,
                receipt=_receipt_payload(receipt),
                save_payment_method=save_payment_method,
                payment_method_id=payment_method_id,
            ),
            payment_data,
            booking_id=booking_id,
        )

    async def get_payment(self, id: str) -> Payment:
        """Читает платеж по идентификатору."""
        return await self._invoke("get_payment", {"id": id}, payment_data)

    async def list_payments(
        self,
        *,
        created_at_gte: str | None = None,
        created_at_lte: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
        payment_method: str | None = None,
        status: str | None = None,
    ) -> Page[Payment]:
        """Читает страницу платежей с фильтрами."""
        return await self._invoke(
            "get_payments",
            _provided(
                created_at_gte=created_at_gte,
                created_at_lte=created_at_lte,
                cursor=cursor,
                limit=limit,
                payment_method=payment_method,
                status=status,
            ),
            lambda raw: page_data(raw, payment_data),
        )

    async def create_refund(
        self, payment_id: str, amount_kop: int, description: str, receipt: Receipt | Mapping[str, Any]
    ) -> Refund:
        """Создает возврат без повторов. Режим чека задает вызывающий код."""
        return await self._invoke(
            "create_refund",
            {
                "payment_id": payment_id,
                "amount": rub_amount(amount_kop),
                "description": description,
                "receipt": _receipt_payload(receipt),
            },
            refund_data,
        )

    async def get_refund(self, id: str) -> Refund:
        """Читает возврат по идентификатору."""
        return await self._invoke("get_refund", {"id": id}, refund_data)

    async def list_refunds(
        self,
        *,
        created_at_gte: str | None = None,
        created_at_lte: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
        payment_id: str | None = None,
        status: str | None = None,
    ) -> Page[Refund]:
        """Читает страницу возвратов с фильтрами."""
        return await self._invoke(
            "get_refunds",
            _provided(
                created_at_gte=created_at_gte,
                created_at_lte=created_at_lte,
                cursor=cursor,
                limit=limit,
                payment_id=payment_id,
                status=status,
            ),
            lambda raw: page_data(raw, refund_data),
        )

    async def get_receipts(
        self,
        payment_id: str | None = None,
        *,
        refund_id: str | None = None,
        created_at_gte: str | None = None,
        created_at_lte: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
        status: str | None = None,
    ) -> Page[ReceiptInfo]:
        """Читает чеки для одного платежа или возврата."""
        if (payment_id is None) == (refund_id is None) or not (payment_id or refund_id):
            raise ValueError("Укажите либо идентификатор платежа, либо идентификатор возврата")
        return await self._invoke(
            "get_receipts",
            _provided(
                payment_id=payment_id,
                refund_id=refund_id,
                created_at_gte=created_at_gte,
                created_at_lte=created_at_lte,
                cursor=cursor,
                limit=limit,
                status=status,
            ),
            lambda raw: page_data(raw, receipt_data),
        )

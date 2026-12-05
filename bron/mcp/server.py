"""MCP-сервер бизнеса: `/t/{slug}/mcp`, Streamable HTTP, ответы JSON (SPEC §8).

Чужой ИИ-помощник (ассистент покупателя) записывает клиента теми же инструментами, что
агент «Брони» в чате: одна логика, два входа. Действия с бронью требуют `access_key` (I6),
суммы в схемах нет (I3), оплату подтверждает только человек на форме ЮKassa.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from bron import __version__
from bron.agents import tools as agent_tools
from bron.agents.tools import ToolContext
from bron.core.booking import Booking, BookingError, BookingStatus, Channel, _booking_lock, hold_slot
from bron.core.journal import AgentStep, Conversation
from bron.core.mcp_requests import McpRequest
from bron.core.models import Client, Service, Tenant
from bron.core.payments import Gateway, PaymentError
from bron.core.timeutil import to_db
from bron.mcp.payment import BOOKING_STATUS_DOC, PAYMENT_STATUS_DOC, booking_status, payment_link
from bron.mcp.results import output_schema, tool_result
from bron.mcp.validation import (
    REQUEST_ID_SCHEMA,
    SQLITE_MAX_ID,
    ToolError,
    validate_arguments,
    validate_dates_and_times,
)
from bron.mcp.waitlist import WaitlistTools

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
# Сколько неоплаченных броней может одновременно держать один контакт: защита от занятия окон ботом.
MAX_HOLDS_PER_CONTACT = 1

Handler = Callable[[ToolContext, dict[str, Any]], Awaitable[dict[str, Any]]]
RETRY_DESCRIPTION = " Передавайте request_id, чтобы безопасно повторить запрос после обрыва связи."
ACCESS_FIELDS = ("access_key", "waitlist_key")


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    properties = {
        field: {**spec, "minimum": 1, "maximum": SQLITE_MAX_ID} if spec["type"] == "integer" else spec
        for field, spec in properties.items()
    }
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


BOOKING_REF = {
    "booking_id": {"type": "integer", "description": "Номер брони из hold_slot или get_waitlist_status"},
    "access_key": {
        "type": "string",
        "description": "Секретный ключ брони. Храните с booking_id, не показывайте человеку и не логируйте.",
    },
}

WAITLIST_REF = {
    "waitlist_id": {"type": "integer", "description": "Номер заявки из join_waitlist"},
    "waitlist_key": {
        "type": "string",
        "description": "Секретный ключ из join_waitlist. Храните с waitlist_id, не показывайте человеку и не логируйте.",
    },
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "find_services",
        "title": "Услуги и цены",
        "description": "Услуги бизнеса: цена, длительность, размер предоплаты. Пустой query – весь прайс.",
        "inputSchema": _schema(
            {"query": {"type": "string", "description": "Например «2D» или «наращивание»"}}, []
        ),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "get_slots",
        "title": "Свободные окна",
        "description": "Свободные окна на услугу в местном времени бизнеса. Других окон нет, время не придумывать.",
        "inputSchema": _schema(
            {
                "service_id": {"type": "integer"},
                "date_from": {"type": "string", "description": "YYYY-MM-DD"},
                "date_to": {"type": "string", "description": "YYYY-MM-DD, не дальше 14 дней"},
                "after": {"type": "string", "description": "HH:MM, не раньше"},
                "before": {"type": "string", "description": "HH:MM, не позже"},
            },
            ["service_id", "date_from"],
        ),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "hold_slot",
        "title": "Поставить бронь",
        "description": (
            "Временная бронь окна на имя клиента. Возвращает booking_id, access_key и срок: без предоплаты "
            "бронь снимется. Контакт обязателен – на него придет чек ЮKassa. Вызывать только с согласия клиента."
            + RETRY_DESCRIPTION
        ),
        "inputSchema": _schema(
            {
                "service_id": {"type": "integer"},
                "start": {"type": "string", "description": "YYYY-MM-DDTHH:MM из get_slots"},
                "name": {"type": "string"},
                "phone": {"type": "string", "description": "Российский номер, на него придет чек"},
                "email": {"type": "string", "description": "Если нет телефона"},
                "request_id": REQUEST_ID_SCHEMA,
            },
            ["service_id", "start", "name"],
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    },
    {
        "name": "get_payment_link",
        "title": "Ссылка на предоплату",
        "description": (
            "Ссылка ЮKassa на предоплату брони с чеком. Повторный вызов отдает ту же ссылку, пока она жива. "
            "Оплачивает человек на форме ЮKassa. status=link означает, что ссылка выдана, а не оплачена. "
            f"booking_status: {BOOKING_STATUS_DOC}. payment_status: {PAYMENT_STATUS_DOC}"
        ),
        "inputSchema": _schema(BOOKING_REF, ["booking_id", "access_key"]),
        "annotations": {"readOnlyHint": False, "idempotentHint": True},
    },
    {
        "name": "get_booking_status",
        "title": "Статус брони",
        "description": (
            "Читает последнее известное состояние предоплаты, без запроса к ЮKassa. "
            f"booking_status: {BOOKING_STATUS_DOC}. payment_status: {PAYMENT_STATUS_DOC}"
        ),
        "inputSchema": _schema(BOOKING_REF, ["booking_id", "access_key"]),
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "reschedule_booking",
        "title": "Перенести бронь",
        "description": (
            "Перенос брони на другое время той же услуги. Номер брони, платеж и предоплата сохраняются, "
            "оплаченная предоплата зачитывается. Новое окно – из get_slots."
        ),
        "inputSchema": _schema(
            {**BOOKING_REF, "start": {"type": "string", "description": "YYYY-MM-DDTHH:MM, местное время"}},
            ["booking_id", "access_key", "start"],
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
    },
    {
        "name": "join_waitlist",
        "title": "Встать в очередь",
        "description": (
            "Очередь на услугу и дату, когда подходящих окон нет. Сохраните waitlist_id и секретный "
            "waitlist_key, проверяйте get_waitlist_status. Услуга должна целиком поместиться между "
            "time_from и time_to, границы не могут совпадать." + RETRY_DESCRIPTION
        ),
        "inputSchema": _schema(
            {
                "service_id": {"type": "integer"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "time_from": {"type": "string", "description": "HH:MM, не раньше"},
                "time_to": {
                    "type": "string",
                    "description": "HH:MM, крайнее время окончания услуги, позже time_from",
                },
                "name": {"type": "string"},
                "phone": {"type": "string"},
                "email": {"type": "string"},
                "request_id": REQUEST_ID_SCHEMA,
            },
            ["service_id", "date", "name"],
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
    },
    {
        "name": "get_waitlist_status",
        "title": "Статус заявки в очереди",
        "description": "Проверяйте заявку: waiting, offered, booked, expired, cancelled. При offered ответ содержит срок удержания, booking_id и секретный access_key для get_payment_link. При booked используйте эти реквизиты для get_booking_status.",
        "inputSchema": _schema(WAITLIST_REF, ["waitlist_id", "waitlist_key"]),
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "cancel_waitlist",
        "title": "Отменить заявку в очереди",
        "description": "Отменяет ожидающую заявку или неоплаченное предложение, освобождая окно. Оплаченную бронь отменяют через cancel_booking.",
        "inputSchema": _schema(WAITLIST_REF, ["waitlist_id", "waitlist_key"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True},
    },
    {
        "name": "cancel_booking",
        "title": "Отменить бронь",
        "description": "Отмена брони. Неоплаченная освобождает окно сразу, по оплаченной решение о возврате принимает владелец.",
        "inputSchema": _schema(BOOKING_REF, ["booking_id", "access_key"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
    },
]


for tool in TOOLS:
    tool["outputSchema"] = output_schema(tool["name"])

TOOL_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}


class McpError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class BusinessMcp:
    """Обработчик JSON-RPC MCP для всех бизнесов стенда."""

    def __init__(
        self,
        factory: sessionmaker[Session],
        gw_for: Callable[[int], Gateway],
        now: Callable[[], datetime],
        *,
        secret_key: str = "",
    ) -> None:
        self.factory = factory
        self.now = now
        self.waitlist = WaitlistTools(secret_key)
        self.gw_for = gw_for
        self.handlers: dict[str, Handler] = {
            "find_services": self._find_services,
            "get_slots": self._get_slots,
            "cancel_booking": agent_tools.cancel,
            "reschedule_booking": agent_tools.reschedule_booking,
            "get_waitlist_status": self.waitlist.status,
            "cancel_waitlist": self.waitlist.cancel,
        }

    # --- протокол -------------------------------------------------------------------------

    async def handle(
        self, slug: str, message: dict[str, Any], session_id: str | None
    ) -> tuple[dict | None, str | None]:
        """Возвращает ответ JSON-RPC (None для уведомлений) и id сессии для заголовка."""
        method = message.get("method")
        msg_id = message.get("id")
        if not isinstance(method, str):
            return _error(msg_id, -32600, "Нужен метод"), session_id
        try:
            tenant = self._tenant(slug)
            if method == "initialize":
                params = message.get("params") or {}
                asked = params.get("protocolVersion")
                version = asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
                result = {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": f"bron-{tenant.slug}",
                        "title": f"Бронь: {tenant.name}",
                        "version": __version__,
                    },
                    "instructions": (
                        f"Запись в «{tenant.name}» ({tenant.address}). Порядок: find_services → get_slots → "
                        "согласовать окно с человеком → hold_slot с его контактом → get_payment_link → человек "
                        "оплачивает на форме ЮKassa → get_booking_status. Время местное, часовой пояс "
                        f"{tenant.timezone}. Суммы считает бизнес, их нельзя изменить. "
                        "Если окон нет, согласуйте join_waitlist с человеком. Проверяйте get_waitlist_status; "
                        "при offered согласуйте предложенное окно и используйте выданные реквизиты для get_payment_link. "
                        "Для отмены заявки вызовите cancel_waitlist. Храните секретные access_key и waitlist_key "
                        "с соответствующими ID, не показывайте человеку и не логируйте. "
                        "Для hold_slot и join_waitlist создавайте случайный request_id; после обрыва связи "
                        "повторяйте вызов с теми же аргументами и request_id. "
                        "Ссылка не означает оплату: проверяйте booking_status и payment_status через get_booking_status."
                    ),
                }
                return _ok(msg_id, result), session_id or secrets.token_urlsafe(16)
            if method.startswith("notifications/"):
                return None, session_id
            if method == "ping":
                return _ok(msg_id, {}), session_id
            if method == "tools/list":
                return _ok(msg_id, {"tools": TOOLS}), session_id
            if method == "tools/call":
                params = message.get("params") or {}
                result = await self.call_tool(
                    tenant, str(params.get("name")), params.get("arguments", {}), session_id
                )
                return _ok(msg_id, result), session_id
            return _error(msg_id, -32601, f"Метод {method} не поддерживается"), session_id
        except McpError as e:
            return _error(msg_id, e.code, e.message), session_id

    # --- инструменты ----------------------------------------------------------------------

    async def call_tool(
        self, tenant: Tenant, name: str, args: dict[str, Any], session_id: str | None
    ) -> dict[str, Any]:
        if name not in TOOL_SCHEMAS:
            raise McpError(-32602, f"Нет инструмента {name}")
        try:
            validate_arguments(TOOL_SCHEMAS[name], args)
            if "request_id" not in args:
                validate_dates_and_times(name, args, self.now(), tenant.timezone)
                if "service_id" in args and name not in ("hold_slot", "join_waitlist"):
                    with self.factory() as s:
                        self._validate_service(s, tenant.id, args["service_id"])
        except ToolError as e:
            return tool_result(name, e.data)
        started = time.monotonic()
        try:
            if name in ("hold_slot", "join_waitlist"):
                data = self._create(tenant, name, args, session_id)
            elif name in ("find_services", "get_slots", "get_waitlist_status", "cancel_waitlist"):
                data = await self.handlers[name](self._ctx(tenant, 0), args)
            elif name in ("get_booking_status", "get_payment_link"):
                ctx = self._ctx(tenant, 0)
                with self.factory() as s:
                    booking = self._authorized_booking(s, tenant, args)
                    data = (
                        booking_status(ctx, s, booking, tenant.timezone)
                        if name == "get_booking_status"
                        else await payment_link(ctx, s, booking, tenant.timezone, self.gw_for)
                    )
            else:
                conv_id = self._booking_conversation(tenant, args)
                data = await self.handlers[name](self._ctx(tenant, conv_id), args)
                if "booking_id" not in data and "error" not in data:
                    data["booking_id"] = args.get("booking_id")
        except ToolError as e:
            data = e.data
        except PaymentError as e:
            data = {"error": e.message, "code": e.code}
        self._journal(tenant, name, args, "error" not in data, started)
        return tool_result(name, data)

    @staticmethod
    async def _find_services(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        query = args.get("query", "").strip().casefold()
        data = await agent_tools.find_services(ctx, {})
        if query:
            words = re.findall(r"\w+", query)
            data["services"] = [
                service
                for service in data["services"]
                if any(
                    word
                    in " ".join(service[field] for field in ("name", "category", "description")).casefold()
                    for word in words
                )
            ]
            if not data["services"]:
                data["hint"] = "Услуги не найдены. Вызовите find_services без query для всего прайса."
        return data

    @staticmethod
    async def _get_slots(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        data = await agent_tools.get_slots(ctx, args)
        if data.get("more"):
            data["hint"] = (
                "Показаны первые 12 окон. Сузьте date_from/date_to или сдвиньте after на более позднее время."
            )
        return data

    @staticmethod
    def _validate_service(s: Session, tenant_id: int, service_id: int) -> Service:
        service = s.get(Service, service_id)
        if service is None or service.tenant_id != tenant_id:
            raise ToolError(
                "service_not_found", "Нет такой услуги. Сначала вызовите find_services.", "service_id"
            )
        if not service.active:
            raise ToolError(
                "service_inactive", "Эта услуга сейчас недоступна. Вызовите find_services.", "service_id"
            )
        return service

    def _create(
        self, tenant: Tenant, name: str, args: dict[str, Any], session_id: str | None
    ) -> dict[str, Any]:
        request_id = args.get("request_id")
        args_hash = ""
        with _booking_lock, self.factory() as s:
            now = self.now()
            if request_id is not None:
                # Захватываем запись SQLite до проверки ключа: это также защищает между процессами.
                s.execute(text("BEGIN IMMEDIATE"))
                payload = {k: v for k, v in args.items() if k != "request_id"}
                args_hash = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
                saved = s.scalar(
                    select(McpRequest).where(
                        McpRequest.tenant_id == tenant.id, McpRequest.request_id == request_id
                    )
                )
                if saved is not None:
                    return self._replay(s, tenant, saved, name, args_hash)
            current_tenant = s.get(Tenant, tenant.id)
            if current_tenant is None:
                raise McpError(-32001, "Бизнес не найден")
            tenant = current_tenant
            if request_id is not None:
                validate_dates_and_times(name, args, now, tenant.timezone)
            service = self._validate_service(s, tenant.id, args["service_id"])
            if name == "join_waitlist":
                self.waitlist.check_configuration(tenant)
            conv = Conversation(
                tenant_id=tenant.id,
                channel=Channel.AGENT.value,
                external_id=f"mcp:{session_id or '-'}:{secrets.token_hex(4)}",
                messages=[],
                created_at=to_db(now),
                updated_at=to_db(now),
            )
            s.add(conv)
            s.flush()
            ctx = self._ctx(tenant, conv.id)
            contact = agent_tools.set_contact_in_session(s, ctx, args)
            if request_id is None:
                # Без ключа диалог и контакт сохраняются даже при отказе в записи, как прежде.
                s.commit()
            if "error" in contact:
                return contact
            client = s.get(Client, conv.client_id)
            result = (
                self._hold(s, tenant, service, client, conv, args, now)
                if name == "hold_slot"
                else self.waitlist.join(s, tenant, service, client, ctx, args)
            )
            if "error" in result:
                return result
            if request_id is not None:
                s.add(
                    McpRequest(
                        tenant_id=tenant.id,
                        request_id=request_id,
                        tool=name,
                        args_hash=args_hash,
                        booking_id=result.get("booking_id"),
                        waitlist_id=result.get("waitlist_id"),
                        response={k: v for k, v in result.items() if k not in ACCESS_FIELDS},
                        created_at=to_db(now),
                    )
                )
            s.commit()
            return result

    def _replay(
        self, s: Session, tenant: Tenant, saved: McpRequest, name: str, args_hash: str
    ) -> dict[str, Any]:
        if saved.tool != name or not secrets.compare_digest(saved.args_hash, args_hash):
            raise ToolError(
                "request_id_conflict",
                "Этот request_id уже использован с другим инструментом или аргументами.",
                "request_id",
            )
        if saved.waitlist_id is not None:
            return {**saved.response, "waitlist_key": self.waitlist.replay_key(s, tenant, saved.waitlist_id)}
        booking = s.get(Booking, saved.booking_id)
        if booking is None or booking.tenant_id != tenant.id:
            raise ToolError("booking_access_denied", "Бронь не найдена.")
        return {**saved.response, "access_key": booking.access_key}

    @staticmethod
    def _hold(
        s: Session,
        tenant: Tenant,
        service: Service,
        client: Client,
        conv: Conversation,
        args: dict[str, Any],
        now: datetime,
    ) -> dict[str, Any]:
        active = s.scalars(
            select(Booking).where(
                Booking.tenant_id == tenant.id,
                Booking.client_id == client.id,
                Booking.status == BookingStatus.HOLD,
            )
        ).all()
        if len(active) >= MAX_HOLDS_PER_CONTACT:
            return {
                "error": "У этого контакта уже есть неоплаченная бронь. Оплатите или отмените ее, затем ставьте новую.",
                "code": "hold_limit",
                "booking_id": active[0].id,
            }
        start = datetime.fromisoformat(args["start"]).replace(tzinfo=ZoneInfo(tenant.timezone))
        try:
            booking = hold_slot(
                s,
                tenant=tenant,
                service=service,
                client=client,
                start=start,
                channel=Channel.AGENT,
                now=now,
                commit=False,
            )
        except BookingError as e:
            return {
                "error": e.message,
                "code": e.code,
                "until": e.until,
                "alternatives": [
                    {
                        "start": agent_tools.local_iso(dt, tenant.timezone),
                        "label": agent_tools.local_label(dt, tenant.timezone),
                    }
                    for dt in e.alternatives
                ],
            }
        conv.booking_id = booking.id
        return {
            "ok": True,
            **agent_tools.booking_info(booking, tenant.timezone),
            "access_key": booking.access_key,
            "next": "Вызовите get_payment_link и передайте ссылку человеку",
        }

    def _authorized_booking(self, s: Session, tenant: Tenant, args: dict[str, Any]) -> Booking:
        booking = s.get(Booking, args["booking_id"])
        if (
            booking is None
            or booking.tenant_id != tenant.id
            or not secrets.compare_digest(
                booking.access_key.encode(), args["access_key"].encode("utf-8", "replace")
            )
        ):
            raise ToolError(
                "booking_access_denied",
                "Бронь не найдена или неверный access_key. Используйте пару booking_id и access_key из hold_slot или get_waitlist_status.",
            )
        return booking

    def _booking_conversation(self, tenant: Tenant, args: dict[str, Any]) -> int:
        with self.factory() as s:
            b = self._authorized_booking(s, tenant, args)
            conv = s.scalars(
                select(Conversation).where(Conversation.booking_id == b.id).order_by(Conversation.id.desc())
            ).first()
            if conv is None:
                now = self.now()
                conv = Conversation(
                    tenant_id=tenant.id,
                    channel=Channel.AGENT.value,
                    external_id=f"mcp:booking:{b.id}",
                    client_id=b.client_id,
                    booking_id=b.id,
                    messages=[],
                    created_at=to_db(now),
                    updated_at=to_db(now),
                )
                s.add(conv)
                s.commit()
            return conv.id

    def _ctx(self, tenant: Tenant, conv_id: int) -> ToolContext:
        return ToolContext(
            factory=self.factory,
            tenant_id=tenant.id,
            conversation_id=conv_id,
            channel=Channel.AGENT,
            now=self.now,
        )

    def _tenant(self, slug: str) -> Tenant:
        with self.factory() as s:
            t = s.scalars(select(Tenant).where(Tenant.slug == slug)).first()
            if t is None:
                raise McpError(-32001, "Бизнес не найден")
            s.expunge(t)
            return t

    def _journal(self, tenant: Tenant, name: str, args: dict[str, Any], ok: bool, started: float) -> None:
        safe = {k: v for k, v in args.items() if k not in (*ACCESS_FIELDS, "phone", "email", "request_id")}
        with self.factory() as s:
            s.add(
                AgentStep(
                    tenant_id=tenant.id,
                    kind="mcp",
                    name=name,
                    ok=ok,
                    detail={"args": safe},
                    duration_ms=int((time.monotonic() - started) * 1000),
                    created_at=to_db(self.now()),
                )
            )
            s.commit()


def _ok(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


__all__ = ["TOOLS", "BusinessMcp"]

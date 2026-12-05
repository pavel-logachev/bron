"""MCP-сервер бизнеса: `/t/{slug}/mcp`, Streamable HTTP, ответы JSON (SPEC §8).

Чужой ИИ-помощник (ассистент покупателя) записывает клиента теми же инструментами, что
агент «Брони» в чате: одна логика, два входа. Действия с бронью требуют `access_key` (I6),
суммы в схемах нет (I3), оплату подтверждает только человек на форме ЮKassa.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from bron import __version__
from bron.agents import tools as agent_tools
from bron.agents.payment_tools import payment_tools
from bron.agents.tools import ToolContext
from bron.core.booking import Booking, BookingStatus, Channel
from bron.core.journal import AgentStep, Conversation
from bron.core.models import Tenant
from bron.core.payments import Gateway
from bron.core.timeutil import to_db

log = logging.getLogger("bron.mcp")

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
# Сколько неоплаченных броней может одновременно держать один контакт: защита от занятия окон ботом.
MAX_HOLDS_PER_CONTACT = 1

Handler = Callable[[ToolContext, dict[str, Any]], Awaitable[dict[str, Any]]]


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


BOOKING_REF = {
    "booking_id": {"type": "integer", "description": "Номер брони из hold_slot"},
    "access_key": {"type": "string", "description": "Ключ брони из hold_slot"},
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
        ),
        "inputSchema": _schema(
            {
                "service_id": {"type": "integer"},
                "start": {"type": "string", "description": "YYYY-MM-DDTHH:MM из get_slots"},
                "name": {"type": "string"},
                "phone": {"type": "string", "description": "Российский номер, на него придет чек"},
                "email": {"type": "string", "description": "Если нет телефона"},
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
            "Оплачивает человек на форме ЮKassa."
        ),
        "inputSchema": _schema(BOOKING_REF, ["booking_id", "access_key"]),
        "annotations": {"readOnlyHint": False, "idempotentHint": True},
    },
    {
        "name": "get_booking_status",
        "title": "Статус брони",
        "description": "Статус брони и оплаты. Статус «paid» ставит только ЮKassa.",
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
            "Очередь на услугу и дату, когда подходящих окон нет. Если окно освободится, бизнес поставит "
            "бронь на этот контакт и сообщит срок оплаты; ссылку дает get_payment_link."
        ),
        "inputSchema": _schema(
            {
                "service_id": {"type": "integer"},
                "date": {"type": "string", "description": "YYYY-MM-DD"},
                "time_from": {"type": "string", "description": "HH:MM, не раньше"},
                "time_to": {"type": "string", "description": "HH:MM, не позже"},
                "name": {"type": "string"},
                "phone": {"type": "string"},
                "email": {"type": "string"},
            },
            ["service_id", "date", "name"],
        ),
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
    },
    {
        "name": "cancel_booking",
        "title": "Отменить бронь",
        "description": "Отмена брони. Неоплаченная освобождает окно сразу, по оплаченной решение о возврате принимает владелец.",
        "inputSchema": _schema(BOOKING_REF, ["booking_id", "access_key"]),
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
    },
]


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
    ) -> None:
        self.factory = factory
        self.now = now
        pay, _ = payment_tools(gw_for)
        self.handlers: dict[str, Handler] = {
            "find_services": agent_tools.find_services,
            "get_slots": agent_tools.get_slots,
            "get_booking_status": agent_tools.booking_status,
            "cancel_booking": agent_tools.cancel,
            "reschedule_booking": agent_tools.reschedule_booking,
            "join_waitlist": agent_tools.join_waitlist,
            "get_payment_link": pay["get_payment_link"],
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
                        f"{tenant.timezone}. Суммы считает бизнес, их нельзя изменить."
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
                    tenant, str(params.get("name")), params.get("arguments") or {}, session_id
                )
                return _ok(msg_id, result), session_id
            return _error(msg_id, -32601, f"Метод {method} не поддерживается"), session_id
        except McpError as e:
            return _error(msg_id, e.code, e.message), session_id

    # --- инструменты ----------------------------------------------------------------------

    async def call_tool(
        self, tenant: Tenant, name: str, args: dict[str, Any], session_id: str | None
    ) -> dict[str, Any]:
        if name not in {t["name"] for t in TOOLS}:
            raise McpError(-32602, f"Нет инструмента {name}")
        if not isinstance(args, dict):
            raise McpError(-32602, "arguments должен быть объектом")
        started = time.monotonic()
        try:
            if name == "hold_slot":
                data = await self._hold(tenant, args, session_id)
            elif name == "join_waitlist":
                conv_id, contact = await self._contact_conversation(tenant, args, session_id)
                data = (
                    contact
                    if "error" in contact
                    else await self.handlers[name](self._ctx(tenant, conv_id), args)
                )
            elif name in ("find_services", "get_slots"):
                data = await self.handlers[name](self._ctx(tenant, 0), args)
            else:
                conv_id = self._booking_conversation(tenant, args)
                data = await self.handlers[name](self._ctx(tenant, conv_id), args)
                if "booking_id" not in data and "error" not in data:
                    data["booking_id"] = args.get("booking_id")
        except McpError as e:
            data = {"error": e.message}
        is_error = "error" in data
        self._journal(tenant, name, args, not is_error, started)
        return {
            "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
            "structuredContent": data,
            "isError": is_error,
        }

    async def _contact_conversation(
        self, tenant: Tenant, args: dict[str, Any], session_id: str | None
    ) -> tuple[int, dict[str, Any]]:
        """Диалог от имени помощника покупателя с контактом его человека."""
        now = self.now()
        with self.factory() as s:
            conv = Conversation(
                tenant_id=tenant.id,
                channel=Channel.AGENT.value,
                external_id=f"mcp:{session_id or '-'}:{secrets.token_hex(4)}",
                messages=[],
                created_at=to_db(now),
                updated_at=to_db(now),
            )
            s.add(conv)
            s.commit()
            conv_id = conv.id
        ctx = self._ctx(tenant, conv_id)
        contact = await agent_tools.set_contact(ctx, {k: args.get(k) for k in ("name", "phone", "email")})
        return conv_id, contact

    async def _hold(self, tenant: Tenant, args: dict[str, Any], session_id: str | None) -> dict[str, Any]:
        conv_id, contact = await self._contact_conversation(tenant, args, session_id)
        if "error" in contact:
            return contact
        ctx = self._ctx(tenant, conv_id)
        with self.factory() as s:
            conv = s.get(Conversation, conv_id)
            active = s.scalars(
                select(Booking).where(
                    Booking.tenant_id == tenant.id,
                    Booking.client_id == conv.client_id,
                    Booking.status == BookingStatus.HOLD,
                )
            ).all()
            if len(active) >= MAX_HOLDS_PER_CONTACT:
                return {
                    "error": "У этого контакта уже есть неоплаченная бронь. Оплатите или отмените ее, затем ставьте новую.",
                    "code": "hold_limit",
                    "booking_id": active[0].id,
                }
        result = await agent_tools.hold(ctx, args)
        if result.get("ok"):
            with self.factory() as s:
                b = s.get(Booking, result["booking_id"])
                result["access_key"] = b.access_key
                result["next"] = "Вызовите get_payment_link и передайте ссылку человеку"
        return result

    def _booking_conversation(self, tenant: Tenant, args: dict[str, Any]) -> int:
        try:
            booking_id = int(args.get("booking_id"))
        except (TypeError, ValueError):
            raise McpError(-32602, "Нужен booking_id") from None
        key = str(args.get("access_key") or "")
        with self.factory() as s:
            b = s.get(Booking, booking_id)
            if (
                b is None
                or b.tenant_id != tenant.id
                or not key
                or not secrets.compare_digest(b.access_key.encode(), key.encode("utf-8", "replace"))
            ):
                raise McpError(-32602, "Бронь не найдена или неверный access_key")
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
        safe = {k: v for k, v in args.items() if k not in ("access_key", "phone", "email")}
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

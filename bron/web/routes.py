"""Страница бизнеса с веб-чатом и API чата."""

from __future__ import annotations

import secrets
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlalchemy import select

from bron.agents.client import ClientAgent, open_conversation
from bron.agents.payment_tools import payment_tools
from bron.agents.tools import ToolContext, booking_info, rub, service_info
from bron.core.booking import Booking, Channel
from bron.core.journal import Conversation
from bron.core.models import Tenant
from bron.core.payments import active_payment
from bron.core.timeutil import utcnow
from bron.services import Services

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
router = APIRouter()


class ChatIn(BaseModel):
    session: str = Field(min_length=8, max_length=64)
    text: str = Field(min_length=1, max_length=2000)


def services_of(request: Request) -> Services:
    return request.app.state.services


def tenant_by_slug(services: Services, slug: str) -> Tenant:
    with services.factory() as s:
        t = s.scalars(select(Tenant).where(Tenant.slug == slug)).first()
        if t is None:
            raise HTTPException(404, "Бизнес не найден")
        s.expunge(t)
        return t


def agent_of(services: Services) -> ClientAgent:
    tools, schemas = payment_tools(services.gateway)
    return ClientAgent(services.llm, None, tools, schemas)


def booking_state(services: Services, tenant: Tenant, conv_id: int) -> dict[str, Any] | None:
    with services.factory() as s:
        conv = s.get(Conversation, conv_id)
        if conv is None or conv.booking_id is None:
            return None
        b = s.get(Booking, conv.booking_id)
        if b is None:
            return None
        info = booking_info(b, tenant.timezone)
        rec = active_payment(s, b.id)
        if rec and rec.confirmation_url:
            info["payment_url"] = rec.confirmation_url
        return info


def visible_history(conv: Conversation | None) -> list[dict[str, str]]:
    """Реплики клиента и администратора без служебных сообщений инструментов."""
    return [
        {"role": m["role"], "text": m["content"]}
        for m in (conv.messages if conv else [])
        if m.get("role") in ("user", "assistant") and m.get("content")
    ]


@router.get("/", include_in_schema=False)
def index() -> RedirectResponse:
    return RedirectResponse("/t/yulia")


@router.get("/t/{slug}", response_class=HTMLResponse)
def business_page(request: Request, slug: str) -> HTMLResponse:
    services = services_of(request)
    t = tenant_by_slug(services, slug)
    with services.factory() as s:
        tenant = s.get(Tenant, t.id)
        groups: dict[str, list[dict]] = {}
        for svc in tenant.services:
            if svc.active:
                groups.setdefault(svc.category or "Услуги", []).append(service_info(svc))
    return templates.TemplateResponse(
        request,
        "business.html",
        {
            "t": t,
            "groups": groups,
            "chips": [x for items in groups.values() for x in items][:2],
            "session": secrets.token_urlsafe(16),
            "tz": ZoneInfo(t.timezone),
        },
    )


@router.post("/api/t/{slug}/chat")
async def chat(request: Request, slug: str, body: ChatIn) -> dict[str, Any]:
    services = services_of(request)
    t = tenant_by_slug(services, slug)
    conv_id = open_conversation(services.factory, t.id, Channel.CHAT, body.session, utcnow())
    ctx = ToolContext(
        factory=services.factory, tenant_id=t.id, conversation_id=conv_id, channel=Channel.CHAT, now=utcnow
    )
    reply = await agent_of(services).reply(ctx, body.text)
    with services.factory() as s:
        conv = s.get(Conversation, conv_id)
        history_len = len(visible_history(conv))
    return {"reply": reply.text, "booking": booking_state(services, t, conv_id), "history_len": history_len}


@router.get("/api/t/{slug}/booking")
def booking(request: Request, slug: str, session: str) -> dict[str, Any]:
    services = services_of(request)
    t = tenant_by_slug(services, slug)
    with services.factory() as s:
        conv = s.scalars(
            select(Conversation).where(
                Conversation.tenant_id == t.id,
                Conversation.channel == Channel.CHAT.value,
                Conversation.external_id == session,
            )
        ).first()
        conv_id = conv.id if conv else None
        history = visible_history(conv)
    return {"booking": booking_state(services, t, conv_id) if conv_id else None, "history": history}


__all__ = ["router", "rub"]

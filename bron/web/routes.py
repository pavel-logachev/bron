"""Страница бизнеса с веб-чатом и API чата."""

from __future__ import annotations

import re
import secrets
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from bron.agents.client import ClientAgent, open_conversation
from bron.agents.payment_tools import payment_tools
from bron.agents.tools import ToolContext, booking_info, rub, service_info
from bron.core.booking import Booking, BookingStatus, Channel
from bron.core.journal import Conversation
from bron.core.models import Tenant
from bron.core.payments import (
    PaymentError,
    PaymentPurpose,
    PaymentRecord,
    PaymentStatus,
    active_payment,
    balance_due,
    get_or_create_link,
)
from bron.core.timeutil import to_db, utcnow
from bron.services import Services

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
router = APIRouter()
URL_RE = re.compile(r"(?:\[[^\]\n]*\]\((https?://[^\s<>()]+)\))|(https?://[^\s<>()]+)")
URL_PUNCTUATION = ".,;!?]"
STALE_PAYMENT_LINK = "[Старая ссылка на оплату отключена]"


class ChatIn(BaseModel):
    session: str = Field(min_length=8, max_length=64)
    text: str = Field(min_length=1, max_length=2000)


class SessionIn(BaseModel):
    session: str = Field(min_length=8, max_length=64)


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


def booking_state(s: Session, tenant: Tenant, b: Booking) -> dict[str, Any]:
    info = booking_info(b, tenant.timezone)
    status = b.status
    if status is BookingStatus.HOLD and (b.hold_expires_at is None or b.hold_expires_at <= to_db(utcnow())):
        # Право на оплату не зависит от того, успел ли отработать фоновый опрос.
        status = BookingStatus.EXPIRED
        info.update(status=status.value)
        info.pop("hold_message", None)
        info.pop("hold_until", None)
    if status in (BookingStatus.CANCELLED, BookingStatus.EXPIRED):
        info["payment_note"] = "Оплачивать ничего не нужно"
    elif status in (BookingStatus.PAID, BookingStatus.DONE):
        info["pay_on_site"] = rub(balance_due(s, b))

    if status in (BookingStatus.HOLD, BookingStatus.PAID):
        purpose = PaymentPurpose.PREPAY if status is BookingStatus.HOLD else PaymentPurpose.BALANCE
        rec = active_payment(s, b.id, purpose)
        if rec and rec.status is PaymentStatus.PENDING and rec.confirmation_url:
            info.update(payment_url=rec.confirmation_url, payment_amount=rub(rec.amount_kop))
            if status is BookingStatus.HOLD:
                # Галочка в карточке: согласие на сохранение карты – отдельное действие клиента.
                if rec.save_card:
                    info["save_card"] = "on"
                elif b.client.saved_card_consent_at is None:
                    info["save_card"] = "available"
    return info


def visible_history(
    s: Session, conv: Conversation, current: Booking | None, payment_url: str | None
) -> list[dict[str, str]]:
    """Ссылки на оплату живут в карточке, не в старых репликах."""
    messages = [
        m for m in (conv.messages or []) if m.get("role") in ("user", "assistant") and m.get("content")
    ]
    candidates = set()
    for message in messages:
        if message["role"] == "assistant":
            for match in URL_RE.finditer(message["content"]):
                url = match[1] or match[2]
                candidates.update((url, url.rstrip(URL_PUNCTUATION)))
    rows = (
        s.execute(
            select(PaymentRecord.confirmation_url, PaymentRecord.status).where(
                PaymentRecord.tenant_id == conv.tenant_id,
                PaymentRecord.confirmation_url.in_(candidates),
            )
        ).all()
        if candidates
        else []
    )
    known_urls = {url for url, _ in rows}
    # По оплаченной ссылке платить больше нечего: это не «старая» ссылка, а исполненная.
    paid_urls = {url for url, status in rows if status is PaymentStatus.SUCCEEDED}
    history = []
    for message in messages:
        role, text = message["role"], message["content"]
        if role == "assistant" and known_urls:
            same_slot = (
                current is not None
                and message.get("booking_id") == current.id
                and message.get("booking_start") == current.start_at.isoformat()
            )

            def replace_link(match: re.Match[str], same_slot: bool = same_slot, text: str = text) -> str:
                url = match[1] or match[2]
                exact = url if url in known_urls else url.rstrip(URL_PUNCTUATION)
                if exact not in known_urls:
                    return match[0]
                live = same_slot and exact == payment_url
                if live or exact in paid_urls:
                    # Отдельную строку со ссылкой убираем, внутри фразы оставляем подсказку.
                    before = text[: match.start()].rsplit("\n", 1)[-1]
                    after = text[match.end() :].split("\n", 1)[0]
                    if not before.strip() and not after.strip():
                        return ""
                    hint = "кнопка оплаты в карточке" if live else "ссылка на оплату (оплачено)"
                    return hint + (url[len(exact) :] if not match[1] else "")
                return STALE_PAYMENT_LINK + (url[len(exact) :] if not match[1] else "")

            text = URL_RE.sub(replace_link, text).strip()
            if not text:
                text = "Оплата доступна по кнопке в карточке."
        item = {"role": role, "text": text}
        if role == "assistant" and message.get("offers"):
            item["offers"] = message["offers"]
        history.append(item)
    # Кнопки окон – только у последнего ответа: старые предложения могли устареть.
    for item in history[:-1]:
        item.pop("offers", None)
    return history


def chat_state(s: Session, tenant: Tenant, conv: Conversation | None) -> dict[str, Any]:
    if conv is None:
        return {"booking": None, "history": []}
    b = s.get(Booking, conv.booking_id) if conv.booking_id else None
    if b is not None and (b.tenant_id != tenant.id or b.client_id != conv.client_id):
        b = None
    info = booking_state(s, tenant, b) if b is not None else None
    return {
        "booking": info,
        "history": visible_history(s, conv, b, info.get("payment_url") if info else None),
    }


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
            "test_mode": services_of(request).test_mode(t),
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
        state = chat_state(s, t, s.get(Conversation, conv_id))
    history = state["history"]
    visible_reply = (
        history[-1]["text"] if reply.text and history and history[-1]["role"] == "assistant" else ""
    )
    return {**state, "reply": visible_reply, "history_len": len(history)}


@router.get("/api/t/{slug}/booking")
def booking(request: Request, slug: str, session: str) -> dict[str, Any]:
    services = services_of(request)
    t = tenant_by_slug(services, slug)
    with services.factory() as s:
        return chat_state(s, t, _conversation(s, t, session))


class SaveCardIn(SessionIn):
    on: bool = True


@router.post("/api/t/{slug}/save-card")
async def save_card(request: Request, slug: str, body: SaveCardIn) -> dict[str, Any]:
    """Клиент поставил или снял «Запомнить карту»: та же бронь, новая ссылка с нужным режимом карты."""
    services = services_of(request)
    t = tenant_by_slug(services, slug)
    with services.factory() as s:
        conv = _conversation(s, t, body.session)
        b = s.get(Booking, conv.booking_id) if conv and conv.booking_id else None
        if (
            b is None
            or b.tenant_id != t.id
            or b.client_id != conv.client_id
            or b.status is not BookingStatus.HOLD
            or b.client.saved_card_consent_at is not None
        ):
            raise HTTPException(409, "Нет брони, которая ждет оплаты")
        try:
            await get_or_create_link(
                s, services.gateway(t.id), b, utcnow(), save_card=body.on, conversation_id=conv.id
            )
        except PaymentError as e:
            raise HTTPException(409, e.message) from e
        return chat_state(s, t, conv)


def _conversation(s: Session, t: Tenant, session: str) -> Conversation | None:
    return s.scalars(
        select(Conversation).where(
            Conversation.tenant_id == t.id,
            Conversation.channel == Channel.CHAT.value,
            Conversation.external_id == session,
        )
    ).first()


__all__ = ["router", "rub"]

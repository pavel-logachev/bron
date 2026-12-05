"""Мастер подключения бизнеса: прайс → черновик → подтверждение → бизнес работает."""

from __future__ import annotations

import secrets
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from bron.onboarding import CatalogDraft, OnboardError, ServiceDraft, create_tenant, draft_from_text
from bron.services import Services
from bron.web.routes import templates

router = APIRouter()


class DraftIn(BaseModel):
    code: str = ""
    text: str = Field(min_length=1, max_length=12_000)


class CreateIn(BaseModel):
    code: str = ""
    name: str = Field(min_length=1, max_length=200)
    address: str = ""
    draft: dict[str, Any]


def _check_code(services: Services, code: str) -> None:
    expected = services.settings.onboard_code.get_secret_value()
    if expected and not secrets.compare_digest(expected, code):
        raise HTTPException(403, "Неверный код подключения")


@router.get("/onboard", response_class=HTMLResponse)
def onboard_page(request: Request) -> HTMLResponse:
    services: Services = request.app.state.services
    need_code = bool(services.settings.onboard_code.get_secret_value())
    return templates.TemplateResponse(request, "onboard.html", {"need_code": need_code})


@router.post("/api/onboard/draft")
async def onboard_draft(request: Request, body: DraftIn) -> dict[str, Any]:
    services: Services = request.app.state.services
    _check_code(services, body.code)
    try:
        draft = await draft_from_text(services.llm, body.text)
    except OnboardError as e:
        raise HTTPException(422, str(e)) from e
    return draft.to_json()


@router.post("/api/onboard/create")
def onboard_create(request: Request, body: CreateIn) -> dict[str, Any]:
    services: Services = request.app.state.services
    _check_code(services, body.code)
    raw = body.draft
    try:
        draft = CatalogDraft(
            business_name=str(raw.get("business_name") or ""),
            business_kind=str(raw.get("business_kind") or ""),
            address=str(raw.get("address") or ""),
            services=[ServiceDraft(**{**x, "notes": []}) for x in raw.get("services") or []],
            work_days=list(raw.get("work_days") or []),
            work_start=str(raw.get("work_start") or ""),
            work_end=str(raw.get("work_end") or ""),
            masters=int(raw.get("masters") or 1),
        )
        with services.factory() as s:
            t = create_tenant(s, draft, name=body.name, address=body.address)
            base = services.settings.public_url.rstrip("/")
            return {
                "slug": t.slug,
                "name": t.name,
                "services": len(t.services),
                "page": f"{base}/t/{t.slug}",
                "mcp": f"{base}/t/{t.slug}/mcp",
                "owner": f"{base}/owner/{t.slug}?key={t.owner_secret}",
            }
    except (OnboardError, TypeError, ValueError) as e:
        raise HTTPException(422, str(e) or "Проверьте поля каталога") from e

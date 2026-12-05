"""API диалога с помощником владельца."""

from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from bron.agents.owner import OwnerAgent, owner_conversation
from bron.agents.owner_actions import ProposalNotFound, decide_proposal, open_proposals
from bron.agents.tools import ToolContext
from bron.core.booking import Channel
from bron.core.journal import OwnerProposalKind, OwnerProposalStatus
from bron.core.timeutil import utcnow
from bron.services import Services
from bron.web.owner import _tenant

router = APIRouter(prefix="/api/owner/{slug}")
WEB_CONVERSATION = "web"


class OwnerMessage(BaseModel):
    text: str = Field(min_length=1, max_length=2000)

    @field_validator("text")
    @classmethod
    def strip_text(cls, value: str) -> str:
        if not (text := value.strip()):
            raise ValueError("Введите сообщение")
        return text


class ProposalView(BaseModel):
    id: int
    kind: OwnerProposalKind
    summary: str
    status: OwnerProposalStatus


class DecisionView(ProposalView):
    result: str | None


class AgentReplyView(BaseModel):
    reply: str
    proposals: list[ProposalView]


class MessageView(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class HistoryView(BaseModel):
    messages: list[MessageView]
    proposals: list[ProposalView]


@router.get("/agent", response_model=HistoryView)
def get_agent(request: Request, slug: str, x_owner_key: str = Header(default="")) -> dict:
    services: Services = request.app.state.services
    t = _tenant(services, slug, x_owner_key)
    with services.factory() as s:
        now = utcnow()
        conv = owner_conversation(s, t.id, WEB_CONVERSATION, now)
        return {"messages": conv.messages if conv else [], "proposals": open_proposals(s, t.id, now)}


@router.post("/agent", response_model=AgentReplyView)
async def post_agent(
    request: Request, slug: str, body: OwnerMessage, x_owner_key: str = Header(default="")
) -> dict:
    services: Services = request.app.state.services
    t = _tenant(services, slug, x_owner_key)
    with services.factory() as s:
        conv = owner_conversation(s, t.id, WEB_CONVERSATION, utcnow(), create=True)
        conversation_id = conv.id
        s.commit()
    ctx = ToolContext(services.factory, t.id, conversation_id, Channel.OWNER, utcnow)
    reply = await OwnerAgent(services.llm, services.gateway).reply(ctx, body.text)
    return {"reply": reply.text, "proposals": reply.proposals}


async def _decide(request: Request, slug: str, key: str, proposal_id: int, *, confirm: bool) -> dict:
    services: Services = request.app.state.services
    t = _tenant(services, slug, key)
    try:
        return await decide_proposal(
            services.factory, services.gateway, t.id, proposal_id, utcnow(), confirm=confirm
        )
    except ProposalNotFound as exc:
        raise HTTPException(404, "Предложение не найдено") from exc


@router.post("/proposals/{proposal_id}/confirm", response_model=DecisionView)
async def confirm_proposal(
    request: Request, slug: str, proposal_id: int, x_owner_key: str = Header(default="")
) -> dict:
    return await _decide(request, slug, x_owner_key, proposal_id, confirm=True)


@router.post("/proposals/{proposal_id}/reject", response_model=DecisionView)
async def reject_proposal(
    request: Request, slug: str, proposal_id: int, x_owner_key: str = Header(default="")
) -> dict:
    return await _decide(request, slug, x_owner_key, proposal_id, confirm=False)

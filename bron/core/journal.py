"""Диалоги, журнал шагов агента и задачи владельцу."""

from __future__ import annotations

import enum
from datetime import datetime

from sqlalchemy import JSON, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from bron.db import Base


class Conversation(Base):
    """Диалог клиента с агентом в одном канале. Хранит последние сообщения для контекста."""

    __tablename__ = "conversations"

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    channel: Mapped[str] = mapped_column(String(16))
    external_id: Mapped[str] = mapped_column(String(128), index=True)  # chat_id Telegram или id веб-сессии
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id"), default=None)
    booking_id: Mapped[int | None] = mapped_column(ForeignKey("bookings.id"), default=None)
    messages: Mapped[list[dict]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime]
    updated_at: Mapped[datetime]


class AgentStep(Base):
    """Шаг агента: вызов модели или инструмента. Из журнала считается цена диалога."""

    __tablename__ = "agent_steps"

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(index=True)
    conversation_id: Mapped[int | None] = mapped_column(index=True, default=None)
    kind: Mapped[str] = mapped_column(String(16))  # llm | tool
    name: Mapped[str] = mapped_column(String(64))
    ok: Mapped[bool] = mapped_column(default=True)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    prompt_tokens: Mapped[int] = mapped_column(default=0)
    completion_tokens: Mapped[int] = mapped_column(default=0)
    cost_rub: Mapped[float] = mapped_column(default=0.0)
    duration_ms: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime]


class OwnerTaskKind(enum.StrEnum):
    HANDOFF = "handoff"  # клиент просит человека или агент не справился
    LATE_PAYMENT = "late_payment"  # оплата пришла за окно, которое уже занято
    REFUND_REQUEST = "refund_request"  # отмена оплаченной брони
    SUPERSEDED_PAYMENT = "superseded_payment"  # оплатили старую ссылку после выдачи новой


class OwnerTask(Base):
    """Исключение, которое решает владелец (SPEC §1, §4)."""

    __tablename__ = "owner_tasks"

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    kind: Mapped[OwnerTaskKind]
    booking_id: Mapped[int | None] = mapped_column(ForeignKey("bookings.id"), default=None)
    payment_id: Mapped[int | None] = mapped_column(default=None)
    text: Mapped[str] = mapped_column(default="")
    status: Mapped[str] = mapped_column(String(16), default="open")  # open | done | dismissed
    created_at: Mapped[datetime]
    resolved_at: Mapped[datetime | None] = mapped_column(default=None)

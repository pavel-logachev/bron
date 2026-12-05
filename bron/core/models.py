"""Модели каталога: бизнес, услуга, мастер, рабочие часы, занятое время, клиент."""

from __future__ import annotations

import enum
from datetime import datetime, time

from sqlalchemy import JSON, CheckConstraint, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from bron.db import Base

DEFAULT_POLICY = (
    "Предоплата засчитывается в стоимость. Перенести запись можно бесплатно. "
    "При отмене за 24 часа и раньше предоплату вернем. При более поздней отмене или неявке "
    "предоплата не возвращается. Возврат оформляет владелец, деньги приходят на карту оплаты."
)


class PrepayKind(enum.StrEnum):
    FIXED = "fixed"  # фиксированная сумма, копейки
    PERCENT = "percent"  # процент от цены, 1..100
    FULL = "full"  # полная цена


class Tenant(Base):
    """Бизнес. Все остальные сущности привязаны к нему."""

    __tablename__ = "tenants"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(default="")
    address: Mapped[str] = mapped_column(default="")
    timezone: Mapped[str] = mapped_column(default="Europe/Moscow")
    hold_minutes: Mapped[int] = mapped_column(default=15)
    buffer_minutes: Mapped[int] = mapped_column(default=15)
    min_lead_minutes: Mapped[int] = mapped_column(default=60)
    horizon_days: Mapped[int] = mapped_column(default=30)
    slot_step_minutes: Mapped[int] = mapped_column(default=30)
    # Реквизиты чека: система налогообложения и ставка НДС по умолчанию (коды 54-ФЗ ЮKassa).
    tax_system_code: Mapped[int] = mapped_column(default=1)
    vat_code: Mapped[int] = mapped_column(default=1)
    owner_secret: Mapped[str] = mapped_column(String(64), default="")
    owner_chat_id: Mapped[int | None] = mapped_column(default=None)
    # MCP-токен ЮKassa, зашифрованный ключом сервера. Пусто – берется токен из настроек.
    yookassa_token_enc: Mapped[str] = mapped_column(default="")
    # Тон и дополнительные правила для агента («обращаться на вы», «без смайликов»).
    agent_notes: Mapped[str] = mapped_column(default="")
    policy: Mapped[str] = mapped_column(Text, server_default=DEFAULT_POLICY)

    services: Mapped[list[Service]] = relationship(back_populates="tenant", cascade="all, delete-orphan")
    staff: Mapped[list[Staff]] = relationship(back_populates="tenant", cascade="all, delete-orphan")


class Service(Base):
    __tablename__ = "services"
    __table_args__ = (
        CheckConstraint("price_kop > 0", name="price_positive"),
        CheckConstraint("duration_min > 0", name="duration_positive"),
        CheckConstraint("prepay_value >= 0", name="prepay_nonnegative"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    description: Mapped[str] = mapped_column(default="")
    category: Mapped[str] = mapped_column(default="")
    duration_min: Mapped[int]
    price_kop: Mapped[int]
    price_from: Mapped[bool] = mapped_column(default=False)  # «от 1 500 ₽»
    prepay_kind: Mapped[PrepayKind] = mapped_column(default=PrepayKind.PERCENT)
    prepay_value: Mapped[int] = mapped_column(default=30)
    vat_code: Mapped[int | None] = mapped_column(default=None)
    active: Mapped[bool] = mapped_column(default=True)

    tenant: Mapped[Tenant] = relationship(back_populates="services")


class Staff(Base):
    """Мастер. Пустой `service_ids` – мастер делает все услуги бизнеса."""

    __tablename__ = "staff"

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(128))
    service_ids: Mapped[list[int]] = mapped_column(JSON, default=list)
    active: Mapped[bool] = mapped_column(default=True)

    tenant: Mapped[Tenant] = relationship(back_populates="staff")
    hours: Mapped[list[WorkingHours]] = relationship(back_populates="staff", cascade="all, delete-orphan")

    def does(self, service_id: int) -> bool:
        return not self.service_ids or service_id in self.service_ids


class WorkingHours(Base):
    """Рабочий интервал мастера в день недели (0 – понедельник), местное время бизнеса."""

    __tablename__ = "working_hours"
    __table_args__ = (
        CheckConstraint("weekday BETWEEN 0 AND 6", name="weekday_range"),
        CheckConstraint("start < end", name="hours_order"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    staff_id: Mapped[int] = mapped_column(ForeignKey("staff.id", ondelete="CASCADE"), index=True)
    weekday: Mapped[int]
    start: Mapped[time]
    end: Mapped[time]

    staff: Mapped[Staff] = relationship(back_populates="hours")


class TimeOff(Base):
    """Время мастера, занятое вне «Брони»: выходной, отпуск, запись по телефону. Время в UTC."""

    __tablename__ = "time_off"
    __table_args__ = (CheckConstraint("start_at < end_at", name="time_off_order"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    staff_id: Mapped[int] = mapped_column(ForeignKey("staff.id", ondelete="CASCADE"), index=True)
    start_at: Mapped[datetime]
    end_at: Mapped[datetime]
    reason: Mapped[str] = mapped_column(default="")


class Client(Base):
    """Клиент бизнеса. Телефон или email нужен для чека."""

    __tablename__ = "clients"
    __table_args__ = (UniqueConstraint("tenant_id", "phone", name="client_phone_unique"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(default="")
    phone: Mapped[str | None] = mapped_column(String(16), default=None)
    email: Mapped[str | None] = mapped_column(String(254), default=None)
    telegram_chat_id: Mapped[int | None] = mapped_column(default=None, index=True)
    # Сохраненный способ оплаты ЮKassa и момент согласия клиента на его использование (I8).
    payment_method_id: Mapped[str | None] = mapped_column(default=None)
    saved_card_consent_at: Mapped[datetime | None] = mapped_column(default=None)

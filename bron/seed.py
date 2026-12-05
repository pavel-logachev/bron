"""Данные первого бизнеса – студия «Реснички от Юли» (используются с согласия Юли).

Прайс – с resnichki.moscow на 05.12.2026. Размер предоплаты и часы работы заданы для демо:
наращивание – 30% цены, коррекция – 500 ₽, уголки – полная оплата, курс – 1 000 ₽, как сейчас
у Юли.

Запуск: `uv run python -m bron.seed`
"""

from __future__ import annotations

import secrets
from datetime import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from bron.config import get_settings
from bron.core.models import DEFAULT_POLICY, PrepayKind, Service, Staff, Tenant, WorkingHours
from bron.db import init_db, make_engine, make_session_factory, session_scope

RUB = 100

YULIA_SERVICES: list[dict] = [
    # name, minutes, price ₽, prepay kind, prepay value, category, description
    dict(
        name="Классика",
        duration_min=90,
        price=3000,
        category="Наращивание",
        description="Одна искусственная ресница на одну свою, самый естественный результат",
    ),
    dict(
        name="1,5D",
        duration_min=120,
        price=3200,
        category="Наращивание",
        description="Чуть гуще классики, без лишней нагрузки",
    ),
    dict(
        name="2D",
        duration_min=120,
        price=3500,
        category="Наращивание",
        description="Пучок из двух ресниц на одну свою, гуще и пушистее",
    ),
    dict(
        name="2,5D", duration_min=120, price=3700, category="Наращивание", description="Густота между 2D и 3D"
    ),
    dict(
        name="3D",
        duration_min=150,
        price=3900,
        category="Наращивание",
        description="Пучок из трех, максимальная густота и выразительность",
    ),
    dict(
        name="Мокрый эффект 2D",
        duration_min=120,
        price=3500,
        category="Наращивание",
        description="Лучики, взгляд «как после душа»",
    ),
    dict(
        name="Мокрый эффект 3D",
        duration_min=120,
        price=3900,
        category="Наращивание",
        description="Плотные выразительные лучики",
    ),
    dict(
        name="Мокрый эффект 4D",
        duration_min=120,
        price=4500,
        category="Наращивание",
        description="Лучики с максимальной плотностью, только LED",
    ),
    dict(
        name="Уголки",
        duration_min=60,
        price=2500,
        category="Наращивание",
        description="Акцент на внешние уголки глаз",
        prepay_kind=PrepayKind.FULL,
        prepay_value=0,
    ),
    dict(
        name="Коррекция",
        duration_min=60,
        price=1500,
        category="Коррекция",
        price_from=True,
        description="Цена зависит от объема работы",
        prepay_kind=PrepayKind.FIXED,
        prepay_value=500 * RUB,
    ),
    dict(
        name="Базовый курс наращивания",
        duration_min=300,
        price=19900,
        category="Обучение",
        description="Обучение с нуля один на один, первый день 5 часов, второй согласуем лично",
        prepay_kind=PrepayKind.FIXED,
        prepay_value=1000 * RUB,
    ),
]


def seed_yulia(s: Session) -> Tenant:
    """Создает студию, если ее еще нет. Повторный запуск ничего не меняет."""
    existing = s.scalars(select(Tenant).where(Tenant.slug == "yulia")).first()
    if existing:
        return existing
    t = Tenant(
        slug="yulia",
        name="Реснички от Юли",
        description="Наращивание ресниц в Солнцево. Мастер с опытом 10+ лет, работает один на один.",
        address="Москва, Солнцевский пр-т, 13, каб. 406, 15 минут от метро Солнцево",
        timezone="Europe/Moscow",
        hold_minutes=15,
        buffer_minutes=15,
        min_lead_minutes=120,
        horizon_days=30,
        slot_step_minutes=30,
        tax_system_code=1,
        vat_code=1,
        owner_secret=secrets.token_urlsafe(16),
        agent_notes="Обращайся на «вы», тепло и коротко. Мастер – Юля.",
        policy=DEFAULT_POLICY,
    )
    for row in YULIA_SERVICES:
        row = dict(row)
        price = row.pop("price") * RUB
        row.setdefault("prepay_kind", PrepayKind.PERCENT)
        row.setdefault("prepay_value", 30)
        t.services.append(Service(price_kop=price, **row))
    master = Staff(name="Юля")
    # Часы работы для демо: вторник – воскресенье, 10:00–20:00.
    master.hours = [WorkingHours(weekday=d, start=time(10), end=time(20)) for d in range(1, 7)]
    t.staff.append(master)
    s.add(t)
    s.flush()
    return t


def main() -> None:
    settings = get_settings()
    engine = make_engine(settings.database_path)
    init_db(engine)
    with session_scope(make_session_factory(engine)) as s:
        t = seed_yulia(s)
        print(f"{t.name}: {len(t.services)} услуг, slug={t.slug}")


if __name__ == "__main__":
    main()

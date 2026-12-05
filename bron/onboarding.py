"""Подключение бизнеса из текстового прайса (SPEC S5).

Модель читает прайс как есть и раскладывает его в черновик каталога через вызов инструмента.
Код проверяет и нормализует каждое поле: цены положительные, длительность кратна 5 минутам,
предоплата не больше цены. Все, что модель угадала, помечается для владельца.
Бизнес появляется только после подтверждения владельцем.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import asdict, dataclass, field
from datetime import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from bron.core.models import PrepayKind, Service, Staff, Tenant, WorkingHours
from bron.llm.gateway import LLM, LLMError

MAX_SERVICES = 40
RUB = 100

DRAFT_TOOL = {
    "type": "function",
    "function": {
        "name": "save_catalog",
        "description": "Сохранить черновик каталога бизнеса, разобранный из прайса",
        "parameters": {
            "type": "object",
            "properties": {
                "business_name": {"type": "string", "description": "Название бизнеса, если есть в тексте"},
                "business_kind": {"type": "string", "description": "Чем занимается бизнес, 2–5 слов"},
                "address": {"type": "string"},
                "services": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "description": "Короткое название услуги"},
                            "category": {"type": "string"},
                            "description": {
                                "type": "string",
                                "description": "Пояснение из прайса, если есть",
                            },
                            "price_rub": {"type": "number", "description": "Цена в рублях"},
                            "price_from": {"type": "boolean", "description": "Цена указана как «от»"},
                            "duration_min": {"type": "integer", "description": "Длительность в минутах"},
                            "duration_guessed": {
                                "type": "boolean",
                                "description": "Длительности нет в прайсе, оценка",
                            },
                            "prepay_percent": {
                                "type": "integer",
                                "description": "Предоплата в процентах, если указана",
                            },
                            "prepay_rub": {
                                "type": "number",
                                "description": "Предоплата в рублях, если указана",
                            },
                        },
                        "required": ["name", "price_rub", "duration_min"],
                    },
                },
                "work_days": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Рабочие дни, 0 – понедельник. Если не указано – пустой список",
                },
                "work_start": {"type": "string", "description": "HH:MM"},
                "work_end": {"type": "string", "description": "HH:MM"},
                "masters": {"type": "integer", "description": "Сколько мастеров работает одновременно"},
            },
            "required": ["services"],
        },
    },
}

SYSTEM = (
    "Вы помогаете владельцу малого бизнеса подключить онлайн-запись. Владелец вставил прайс как есть. "
    "Разберите его и вызовите save_catalog. Берите только то, что есть в тексте. Цены не меняйте. "
    "Если длительности нет – оцените по смыслу услуги и поставьте duration_guessed=true. "
    "Товары без визита (запчасти, доставка) не включайте. Один вызов save_catalog, без текста."
)


@dataclass
class ServiceDraft:
    name: str
    category: str
    description: str
    price_kop: int
    price_from: bool
    duration_min: int
    prepay_kind: str
    prepay_value: int
    notes: list[str] = field(default_factory=list)


@dataclass
class CatalogDraft:
    business_name: str
    business_kind: str
    address: str
    services: list[ServiceDraft]
    work_days: list[int]
    work_start: str
    work_end: str
    masters: int
    notes: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


class OnboardError(Exception):
    pass


def _hhmm(value: Any, default: str) -> str:
    m = re.fullmatch(r"(\d{1,2})[:.](\d{2})", str(value or "").strip())
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        return default
    return f"{int(m[1]):02d}:{m[2]}"


MIN_DURATION = 5
MAX_DURATION = 600
DURATION_STEP = 5


def _draft_duration(minutes: int) -> int:
    return max(MIN_DURATION, min(MAX_DURATION, round(minutes / DURATION_STEP) * DURATION_STEP))


def normalize(raw: dict[str, Any], default_prepay_percent: int = 30) -> CatalogDraft:
    """Проверка ответа модели кодом. Ничего из ответа не попадает в каталог без проверки."""
    services: list[ServiceDraft] = []
    seen: set[str] = set()
    for item in (raw.get("services") or [])[:MAX_SERVICES]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()[:128]
        try:
            price_kop = round(float(item.get("price_rub") or 0) * RUB)
            duration = int(item.get("duration_min") or 0)
        except (TypeError, ValueError):
            continue
        if not name or price_kop <= 0 or name.lower() in seen:
            continue
        seen.add(name.lower())
        notes = []
        if item.get("duration_guessed") or duration <= 0:
            notes.append("длительность оценена, проверьте")
        if duration <= 0:
            duration = 60
        rounded = _draft_duration(duration)
        if rounded != duration:
            notes.append(f"длительность округлена до {rounded} мин")
        duration = rounded
        prepay_kind, prepay_value = PrepayKind.PERCENT.value, default_prepay_percent
        if item.get("prepay_rub"):
            fixed = round(float(item["prepay_rub"]) * RUB)
            if 0 < fixed < price_kop:
                prepay_kind, prepay_value = PrepayKind.FIXED.value, fixed
            elif fixed >= price_kop:
                prepay_kind, prepay_value = PrepayKind.FULL.value, 0
        elif item.get("prepay_percent"):
            pct = int(item["prepay_percent"])
            if 1 <= pct < 100:
                prepay_value = pct
            elif pct >= 100:
                prepay_kind, prepay_value = PrepayKind.FULL.value, 0
        else:
            notes.append(f"предоплата {default_prepay_percent}% по умолчанию")
        services.append(
            ServiceDraft(
                name=name,
                category=str(item.get("category") or "Услуги").strip()[:64],
                description=str(item.get("description") or "").strip()[:300],
                price_kop=price_kop,
                price_from=bool(item.get("price_from")),
                duration_min=duration,
                prepay_kind=prepay_kind,
                prepay_value=prepay_value,
                notes=notes,
            )
        )
    if not services:
        raise OnboardError("В тексте не нашлось услуг с ценой")
    days = sorted(
        {int(d) for d in raw.get("work_days") or [] if str(d).lstrip("-").isdigit() and 0 <= int(d) <= 6}
    )
    notes = []
    if not days:
        days = [0, 1, 2, 3, 4, 5]
        notes.append("рабочие дни не указаны, поставлены пн–сб")
    start, end = _hhmm(raw.get("work_start"), "10:00"), _hhmm(raw.get("work_end"), "20:00")
    if start >= end:
        start, end = "10:00", "20:00"
        notes.append("часы работы не распознаны, поставлены 10:00–20:00")
    masters = int(raw.get("masters") or 1)
    return CatalogDraft(
        business_name=str(raw.get("business_name") or "").strip()[:200],
        business_kind=str(raw.get("business_kind") or "").strip()[:100],
        address=str(raw.get("address") or "").strip()[:300],
        services=services,
        work_days=days,
        work_start=start,
        work_end=end,
        masters=max(1, min(masters, 10)),
        notes=notes,
    )


async def draft_from_text(llm: LLM, text: str) -> CatalogDraft:
    text = text.strip()
    if len(text) < 10:
        raise OnboardError("Вставьте прайс: названия услуг и цены")
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": text[:12_000]}]
    try:
        resp = await llm.chat(messages, [DRAFT_TOOL], temperature=0.0, max_tokens=4000)
    except LLMError as e:
        raise OnboardError("Модель недоступна, попробуйте еще раз") from e
    call = next((c for c in resp.tool_calls if c.name == "save_catalog"), None)
    if call is None:
        raise OnboardError("Не получилось разобрать прайс, проверьте, что в нем есть цены")
    return normalize(call.arguments)


_RU = "абвгдеёжзийклмнопрстуфхцчшщъыьэюя"
_LAT = [
    "a",
    "b",
    "v",
    "g",
    "d",
    "e",
    "e",
    "zh",
    "z",
    "i",
    "y",
    "k",
    "l",
    "m",
    "n",
    "o",
    "p",
    "r",
    "s",
    "t",
    "u",
    "f",
    "h",
    "ts",
    "ch",
    "sh",
    "sch",
    "",
    "y",
    "",
    "e",
    "yu",
    "ya",
]
TRANSLIT = dict(zip(_RU, _LAT, strict=True))


def make_slug(s: Session, name: str) -> str:
    base = "".join(TRANSLIT.get(ch, ch) for ch in name.lower())
    base = re.sub(r"[^a-z0-9]+", "-", base).strip("-")[:40].strip("-") or "biz"
    slug, n = base, 2
    while s.scalars(select(Tenant.id).where(Tenant.slug == slug)).first() is not None:
        slug, n = f"{base}-{n}", n + 1
    return slug


def create_tenant(
    s: Session, draft: CatalogDraft, *, name: str, address: str = "", yookassa_token_enc: str = ""
) -> Tenant:
    """Создает бизнес из подтвержденного владельцем черновика. Повторно проверяет все поля."""
    if type(draft.masters) is not int or not 1 <= draft.masters <= 10:
        raise OnboardError("Укажите число мастеров от 1 до 10")
    for service in draft.services:
        minutes = service.duration_min
        if type(minutes) is not int or not MIN_DURATION <= minutes <= MAX_DURATION or minutes % DURATION_STEP:
            raise OnboardError(f"Укажите число минут, кратное 5, от 5 до 600: «{service.name}»")
    checked = normalize(
        {
            "services": [
                {
                    "name": x.name,
                    "category": x.category,
                    "description": x.description,
                    "price_rub": x.price_kop / RUB,
                    "price_from": x.price_from,
                    "duration_min": x.duration_min,
                    **(
                        {"prepay_rub": x.prepay_value / RUB}
                        if x.prepay_kind == PrepayKind.FIXED.value
                        else {
                            "prepay_percent": 100
                            if x.prepay_kind == PrepayKind.FULL.value
                            else x.prepay_value
                        }
                    ),
                }
                for x in draft.services
            ],
            "work_days": draft.work_days,
            "work_start": draft.work_start,
            "work_end": draft.work_end,
            "masters": draft.masters,
        }
    )
    name = name.strip()[:200]
    if not name:
        raise OnboardError("Укажите название бизнеса")
    t = Tenant(
        slug=make_slug(s, name),
        name=name,
        description=draft.business_kind,
        address=address.strip()[:300],
        owner_secret=secrets.token_urlsafe(16),
        yookassa_token_enc=yookassa_token_enc,
        agent_notes="Обращайся на «вы», коротко и по делу.",
    )
    for x in checked.services:
        t.services.append(
            Service(
                name=x.name,
                category=x.category,
                description=x.description,
                price_kop=x.price_kop,
                price_from=x.price_from,
                duration_min=x.duration_min,
                prepay_kind=PrepayKind(x.prepay_kind),
                prepay_value=x.prepay_value,
            )
        )
    h1, m1 = map(int, checked.work_start.split(":"))
    h2, m2 = map(int, checked.work_end.split(":"))
    for i in range(checked.masters):
        master = Staff(name="Мастер" if checked.masters == 1 else f"Мастер {i + 1}")
        master.hours = [
            WorkingHours(weekday=d, start=time(h1, m1), end=time(h2, m2)) for d in checked.work_days
        ]
        t.staff.append(master)
    s.add(t)
    s.commit()
    return t

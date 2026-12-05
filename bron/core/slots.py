"""Свободные окна мастера (SPEC §3).

Чистая функция без базы: на вход рабочие часы, занятые интервалы и правила бизнеса,
на выход список начал окон в UTC. Окно свободно, если:
- целиком внутри рабочего интервала мастера в этот день;
- не пересекается с занятыми интервалами (брони в hold/paid, занятое время),
  расширенными на перерыв между клиентами;
- начинается не раньше `now + min_lead` и не позже `now + horizon`.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Interval:
    start: datetime  # UTC, aware
    end: datetime

    def overlaps(self, other: Interval) -> bool:
        return self.start < other.end and other.start < self.end


@dataclass(frozen=True)
class DayHours:
    weekday: int  # 0 – понедельник
    start: time
    end: time


@dataclass(frozen=True)
class SlotRules:
    timezone: str
    buffer_minutes: int
    min_lead_minutes: int
    horizon_days: int
    step_minutes: int


def to_utc(local: datetime, tz: str) -> datetime:
    return local.replace(tzinfo=ZoneInfo(tz)).astimezone(UTC)


def is_free(candidate: Interval, busy: Iterable[Interval], buffer: timedelta) -> bool:
    """Окно не пересекается ни с одним занятым интервалом с учетом перерыва."""
    return all(not candidate.overlaps(Interval(b.start - buffer, b.end + buffer)) for b in busy)


def free_slots(
    *,
    hours: Sequence[DayHours],
    busy: Sequence[Interval],
    duration_minutes: int,
    rules: SlotRules,
    now: datetime,
    date_from: date,
    date_to: date,
) -> list[datetime]:
    """Начала свободных окон в UTC, по возрастанию, для дат `date_from..date_to` включительно."""
    if duration_minutes <= 0:
        raise ValueError("Длительность услуги должна быть больше нуля")
    if now.tzinfo is None:
        raise ValueError("now должен быть с часовым поясом")
    tz = ZoneInfo(rules.timezone)
    duration = timedelta(minutes=duration_minutes)
    step = timedelta(minutes=rules.step_minutes)
    buffer = timedelta(minutes=rules.buffer_minutes)
    earliest = now + timedelta(minutes=rules.min_lead_minutes)
    latest = now + timedelta(days=rules.horizon_days)

    result: list[datetime] = []
    day = date_from
    while day <= date_to:
        for h in (h for h in hours if h.weekday == day.weekday()):
            cursor = datetime.combine(day, h.start, tzinfo=tz)
            day_end = datetime.combine(day, h.end, tzinfo=tz)
            while cursor + duration <= day_end:
                start_utc = cursor.astimezone(UTC)
                if start_utc > latest:
                    break
                cand = Interval(start_utc, start_utc + duration)
                if start_utc >= earliest and is_free(cand, busy, buffer):
                    result.append(start_utc)
                cursor += step
        day += timedelta(days=1)
    return sorted(set(result))

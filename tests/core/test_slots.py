from datetime import UTC, date, datetime, time

import pytest

from bron.core.slots import DayHours, Interval, SlotRules, free_slots, to_utc

TZ = "Europe/Moscow"
RULES = SlotRules(timezone=TZ, buffer_minutes=15, min_lead_minutes=60, horizon_days=30, step_minutes=30)
# Воскресенье 06.12.2026, мастер работает 10:00–20:00 по Москве.
SAT = date(2026, 12, 6)
HOURS = [DayHours(weekday=SAT.weekday(), start=time(10), end=time(20))]
NOW = to_utc(datetime(2026, 12, 5, 12, 0), TZ)


def local(h: int, m: int = 0, day: date = SAT) -> datetime:
    return to_utc(datetime(day.year, day.month, day.day, h, m), TZ)


def slots(duration: int = 120, busy=(), rules=RULES, now=NOW, hours=HOURS) -> list[datetime]:
    return free_slots(
        hours=hours,
        busy=list(busy),
        duration_minutes=duration,
        rules=rules,
        now=now,
        date_from=SAT,
        date_to=SAT,
    )


def test_empty_day_fits_service_inside_hours() -> None:
    result = slots(120)
    assert result[0] == local(10)
    assert result[-1] == local(18)  # 18:00 + 2 ч = 20:00, ровно конец дня
    assert local(18, 30) not in result


def test_slots_are_utc_aware() -> None:
    assert all(s.tzinfo == UTC for s in slots())


def test_busy_booking_blocks_overlap_and_buffer() -> None:
    busy = [Interval(local(14), local(16))]
    result = slots(120, busy)
    assert local(12) not in result  # 12:00–14:00 упирается в перерыв перед 14:00
    assert local(11, 30) in result  # 11:30–13:30 + 15 мин перерыва = 13:45 < 14:00
    assert local(16) not in result  # сразу после брони нужен перерыв
    assert local(16, 30) in result


def test_time_off_blocks_like_booking() -> None:
    busy = [Interval(local(12), local(15))]  # «в субботу с 12 до 15 занята»
    result = slots(60, busy)
    assert all(not (local(11, 0) < s < local(15, 15)) for s in result)
    assert local(15, 30) in result


def test_services_of_different_length() -> None:
    busy = [Interval(local(13), local(14))]
    short = slots(60, busy)
    long = slots(150, busy)
    assert local(11, 30) in short
    assert local(11, 30) not in long  # 11:30–14:00 пересекает бронь


def test_min_lead_time() -> None:
    now = local(9, 30)
    result = slots(60, now=now)
    assert local(10) not in result  # меньше часа до начала
    assert local(10, 30) in result


def test_horizon() -> None:
    rules = SlotRules(timezone=TZ, buffer_minutes=0, min_lead_minutes=0, horizon_days=1, step_minutes=30)
    near = slots(60, rules=rules, now=local(9, 0))
    assert near and near[-1] <= local(19)
    far_now = to_utc(datetime(2026, 12, 1, 9, 0), TZ)
    assert slots(60, rules=rules, now=far_now) == []


def test_day_off_has_no_slots() -> None:
    hours = [DayHours(weekday=(SAT.weekday() + 1) % 7, start=time(10), end=time(20))]
    assert slots(60, hours=hours) == []


def test_two_intervals_in_one_day() -> None:
    hours = [
        DayHours(weekday=SAT.weekday(), start=time(10), end=time(13)),
        DayHours(weekday=SAT.weekday(), start=time(15), end=time(18)),
    ]
    result = slots(120, hours=hours)
    assert local(11) in result
    assert local(11, 30) not in result  # не помещается до 13:00
    assert local(15) in result


def test_rejects_naive_now_and_bad_duration() -> None:
    with pytest.raises(ValueError):
        slots(0)
    with pytest.raises(ValueError):
        free_slots(
            hours=HOURS,
            busy=[],
            duration_minutes=60,
            rules=RULES,
            now=datetime(2026, 12, 5),
            date_from=SAT,
            date_to=SAT,
        )

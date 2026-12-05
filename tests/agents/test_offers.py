from bron.agents.client import offered_slots


def _slots(*times: str) -> dict:
    return {
        "service": "Классика",
        "slots": [
            {"start": f"2026-12-10T{t}", "label": f"четверг, 10 декабря, {t}", "master": "Юля"} for t in times
        ],
        "more": 0,
    }


def test_only_slots_named_in_reply_become_buttons() -> None:
    results = [{"services": []}, _slots("10:00", "10:30", "15:00", "16:00")]
    offers = offered_slots(results, "Есть окна: 10:30 и 15:00. Какое удобнее?")
    assert [o["start"] for o in offers] == ["2026-12-10T10:30", "2026-12-10T15:00"]
    assert offers[0] == {
        "start": "2026-12-10T10:30",
        "label": "четверг, 10 декабря, 10:30",
        "service": "Классика",
    }


def test_no_buttons_without_slots_or_named_times() -> None:
    assert offered_slots([{"ok": True}], "Записала") == []
    assert offered_slots([_slots("10:00")], "Свободного времени нет") == []


def test_buttons_are_limited() -> None:
    times = [f"{h}:00" for h in range(10, 20)]
    assert len(offered_slots([_slots(*times)], " ".join(times))) == 6


def test_several_days_need_day_in_reply() -> None:
    found = {
        "service": "Классика",
        "slots": [
            {"start": "2026-12-15T10:00", "label": "вторник, 15 декабря, 10:00"},
            {"start": "2026-12-16T10:00", "label": "среда, 16 декабря, 10:00"},
        ],
    }
    assert offered_slots([found], "Есть вторник, 15 декабря, 10:00") == []  # одно окно – не выбор
    found["slots"].append({"start": "2026-12-15T12:00", "label": "вторник, 15 декабря, 12:00"})
    offers = offered_slots([found], "Есть вторник, 15 декабря, 10:00 и 12:00")
    assert [o["start"] for o in offers] == ["2026-12-15T10:00", "2026-12-15T12:00"]

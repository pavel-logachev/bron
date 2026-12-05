from bron.core.models import PrepayKind
from bron.core.pricing import prepay_amount
from bron.seed import seed_yulia


def test_seed_matches_site_and_has_all_prepay_kinds(s) -> None:
    t = seed_yulia(s)
    assert "При отмене за 24 часа" in t.policy
    by_name = {x.name: x for x in t.services}
    assert by_name["Классика"].price_kop == 300_000
    assert by_name["2D"].price_kop == 350_000
    assert by_name["3D"].duration_min == 150
    assert by_name["Мокрый эффект 4D"].price_kop == 450_000
    assert by_name["Коррекция"].price_from is True
    assert by_name["Базовый курс наращивания"].price_kop == 1_990_000
    assert {x.prepay_kind for x in t.services} == set(PrepayKind)
    course = by_name["Базовый курс наращивания"]
    assert prepay_amount(course.price_kop, course.prepay_kind, course.prepay_value) == 100_000
    assert len(t.staff) == 1 and len(t.staff[0].hours) == 6


def test_seed_is_idempotent(s) -> None:
    first = seed_yulia(s)
    s.commit()
    assert seed_yulia(s).id == first.id

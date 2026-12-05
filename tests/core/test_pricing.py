import pytest

from bron.core.models import PrepayKind
from bron.core.pricing import PricingError, prepay_amount, receipt_payment_mode


@pytest.mark.parametrize(
    ("price", "kind", "value", "expected"),
    [
        (350_000, PrepayKind.PERCENT, 30, 105_000),  # 2D 3 500 ₽, 30% = 1 050 ₽
        (390_000, PrepayKind.PERCENT, 30, 117_000),
        (320_050, PrepayKind.PERCENT, 33, 105_700),  # 1 056,17 ₽ → вверх до рубля = 1 057 ₽
        (150_000, PrepayKind.FIXED, 50_000, 50_000),  # коррекция, 500 ₽
        (1_990_000, PrepayKind.FIXED, 100_000, 100_000),  # курс, 1 000 ₽ как сейчас
        (250_000, PrepayKind.FULL, 0, 250_000),  # уголки, полная оплата
        (40_000, PrepayKind.FIXED, 50_000, 40_000),  # фиксированная не больше цены
        (100_050, PrepayKind.PERCENT, 100, 100_050),  # 100% не больше цены
    ],
)
def test_prepay_amount(price: int, kind: PrepayKind, value: int, expected: int) -> None:
    assert prepay_amount(price, kind, value) == expected


def test_percent_rounds_up_to_ruble() -> None:
    assert prepay_amount(333_300, PrepayKind.PERCENT, 10) == 33_400


@pytest.mark.parametrize(
    ("price", "kind", "value"),
    [
        (0, PrepayKind.FULL, 0),
        (100_000, PrepayKind.PERCENT, 0),
        (100_000, PrepayKind.PERCENT, 101),
        (100_000, PrepayKind.FIXED, 0),
    ],
)
def test_prepay_rejects_bad_values(price: int, kind: PrepayKind, value: int) -> None:
    with pytest.raises(PricingError):
        prepay_amount(price, kind, value)


def test_receipt_payment_mode() -> None:
    assert receipt_payment_mode(250_000, 250_000) == "full_prepayment"
    assert receipt_payment_mode(105_000, 350_000) == "prepayment"

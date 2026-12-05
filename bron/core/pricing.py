"""Расчет предоплаты. Сумма всегда считается кодом из каталога (правило I3)."""

from bron.core.models import PrepayKind


class PricingError(ValueError):
    pass


def prepay_amount(price_kop: int, kind: PrepayKind, value: int) -> int:
    """Сумма предоплаты в копейках.

    `fixed` – `value` копеек, но не больше цены; `percent` – процент от цены, округление
    до рубля вверх; `full` – вся цена.
    """
    if price_kop <= 0:
        raise PricingError("Цена услуги должна быть больше нуля")
    match kind:
        case PrepayKind.FULL:
            return price_kop
        case PrepayKind.FIXED:
            if value <= 0:
                raise PricingError("Фиксированная предоплата должна быть больше нуля")
            return min(value, price_kop)
        case PrepayKind.PERCENT:
            if not 1 <= value <= 100:
                raise PricingError("Процент предоплаты – от 1 до 100")
            raw = price_kop * value
            rub = -(-raw // (100 * 100))  # копейки → рубли с округлением вверх
            return min(rub * 100, price_kop)
    raise PricingError(f"Неизвестный вид предоплаты: {kind}")


def receipt_payment_mode(prepay_kop: int, price_kop: int) -> str:
    """Признак способа расчета для чека предоплаты (SPEC §5)."""
    return "full_prepayment" if prepay_kop >= price_kop else "prepayment"

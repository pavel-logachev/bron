"""Точные суммы в копейках и строках ЮKassa."""

import re
from decimal import Decimal

_AMOUNT = re.compile(r"[0-9]+\.[0-9]{2}")


def format_kopecks(amount_kop: int) -> str:
    """Преобразует копейки в рубли с двумя знаками."""
    if type(amount_kop) is not int or amount_kop < 0:
        raise ValueError("Сумма должна быть целым неотрицательным числом копеек")
    rubles, kopecks = divmod(amount_kop, 100)
    return f"{rubles}.{kopecks:02d}"


def parse_kopecks(value: object) -> int:
    """Преобразует строку в копейки без округления."""
    if not isinstance(value, str) or _AMOUNT.fullmatch(value) is None:
        raise ValueError("Сумма должна быть строкой с двумя десятичными знаками")
    numerator, denominator = Decimal(value).as_integer_ratio()
    return numerator * 100 // denominator


def rub_amount(amount_kop: int) -> dict[str, str]:
    """Собирает объект суммы в рублях для MCP."""
    return {"value": format_kopecks(amount_kop), "currency": "RUB"}

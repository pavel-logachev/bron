"""Сборка чеков за услуги без участия модели."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from bron.yookassa.money import format_kopecks, parse_kopecks, rub_amount

PaymentMode = Literal["full_prepayment", "prepayment", "full_payment"]
_MODES = ("full_prepayment", "prepayment", "full_payment")
_EMAIL_LOCAL = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*")
_DOMAIN_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def normalize_phone(phone: str) -> str:
    """Приводит номер к E.164 без знака плюс."""
    value = phone.strip()
    if not re.fullmatch(r"\+?[0-9][0-9 ()-]*", value):
        raise ValueError("Некорректный телефон для чека")
    digits = re.sub(r"[ ()+-]", "", value)
    if not value.startswith("+") and len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    if not re.fullmatch(r"[1-9][0-9]{6,14}", digits) or (digits.startswith("7") and len(digits) != 11):
        raise ValueError("Некорректный телефон для чека")
    return digits


def _customer(contact: str) -> dict[str, str]:
    contact = contact.strip()
    if "@" not in contact:
        return {"phone": normalize_phone(contact)}
    local, _, domain = contact.rpartition("@")
    labels = domain.split(".")
    if (
        len(contact) > 254
        or len(local) > 64
        or not _EMAIL_LOCAL.fullmatch(local)
        or len(labels) < 2
        or not all(_DOMAIN_LABEL.fullmatch(label) for label in labels)
    ):
        raise ValueError("Некорректная почта для чека")
    return {"email": contact}


@dataclass(frozen=True, slots=True)
class ReceiptItem:
    """Позиция чека на одну услугу."""

    description: str
    amount_kop: int
    vat_code: int

    def __post_init__(self) -> None:
        if not 1 <= len(self.description) <= 128 or not self.description.strip():
            raise ValueError("Описание позиции должно содержать от 1 до 128 символов")
        format_kopecks(self.amount_kop)
        if type(self.vat_code) is not int or not 1 <= self.vat_code <= 12:
            raise ValueError("Код НДС должен быть целым от 1 до 12")

    def to_mcp(self, payment_mode: PaymentMode) -> dict[str, Any]:
        """Собирает одну позицию для MCP."""
        return {
            "description": self.description,
            "amount": rub_amount(self.amount_kop),
            "vat_code": self.vat_code,
            "quantity": 1,
            "measure": "piece",
            "payment_subject": "service",
            "payment_mode": payment_mode,
        }


@dataclass(frozen=True, slots=True)
class Receipt:
    """Данные для чека платежа или возврата."""

    contact: str
    items: Sequence[ReceiptItem]
    tax_system_code: int
    payment_mode: PaymentMode

    def to_mcp(self) -> dict[str, Any]:
        """Проверяет поля и собирает данные для MCP."""
        if not 1 <= len(self.items) <= 100:
            raise ValueError("В чеке должно быть от 1 до 100 позиций")
        if type(self.tax_system_code) is not int or not 1 <= self.tax_system_code <= 6:
            raise ValueError("Код системы налогообложения должен быть целым от 1 до 6")
        if self.payment_mode not in _MODES:
            raise ValueError("Некорректный признак способа расчета")
        return {
            "customer": _customer(self.contact),
            "items": [item.to_mcp(self.payment_mode) for item in self.items],
            "tax_system_code": self.tax_system_code,
            "internet": True,
        }


def build_receipt(
    contact: str,
    items: Sequence[ReceiptItem],
    tax_system_code: int,
    payment_mode: PaymentMode,
    *,
    amount_kop: int | None = None,
) -> dict[str, Any]:
    """Собирает чек и, если задана сумма операции, сверяет ее."""
    receipt = Receipt(contact, items, tax_system_code, payment_mode).to_mcp()
    if amount_kop is not None:
        validate_receipt_amount(receipt, amount_kop)
    return receipt


def validate_receipt_amount(receipt: Mapping[str, Any], amount_kop: int) -> None:
    """Проверяет, что позиции чека покрывают сумму операции."""
    format_kopecks(amount_kop)
    if amount_kop == 0:
        raise ValueError("Сумма операции должна быть положительной")
    items = receipt.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise ValueError("В чеке должно быть от 1 до 100 позиций")
    total = 0
    for item in items:
        if not isinstance(item, Mapping) or type(item.get("quantity")) is not int or item["quantity"] != 1:
            raise ValueError("Количество в каждой позиции должно быть равно 1")
        amount = item.get("amount")
        if not isinstance(amount, Mapping) or amount.get("currency") != "RUB":
            raise ValueError("Сумма позиции должна быть в RUB")
        total += parse_kopecks(amount.get("value"))
    if total != amount_kop:
        raise ValueError("Сумма чека не совпадает с суммой операции")

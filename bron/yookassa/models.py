"""Результаты операций MCP ЮKassa."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import overload


@dataclass(frozen=True, slots=True)
class Payment:
    """Платеж и данные для его подтверждения."""

    id: str
    status: str
    amount_kop: int
    description: str | None = None
    confirmation_url: str | None = None
    payment_method_id: str | None = None
    created_at: datetime | None = None
    payment_method_saved: bool | None = None


@dataclass(frozen=True, slots=True)
class Refund:
    """Возврат с привязкой к платежу."""

    id: str
    status: str
    amount_kop: int
    payment_id: str
    description: str | None = None
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ReceiptInfo:
    """Статус чека и доступные фискальные данные."""

    id: str
    type: str
    status: str
    payment_id: str | None = None
    refund_id: str | None = None
    fiscal_document_number: str | None = None
    fiscal_storage_number: str | None = None
    fiscal_attribute: str | None = None
    registered_at: datetime | None = None
    fiscal_provider_id: str | None = None
    tax_system_code: int | None = None


@dataclass(frozen=True, slots=True)
class Page[T](Sequence[T]):
    """Страница результатов и курсор для следующего запроса."""

    items: tuple[T, ...]
    next_cursor: str | None = None

    def __len__(self) -> int:
        return len(self.items)

    @overload
    def __getitem__(self, index: int) -> T: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[T, ...]: ...

    def __getitem__(self, index: int | slice) -> T | tuple[T, ...]:
        return self.items[index]

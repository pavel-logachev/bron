"""Подменная ЮKassa: по умолчанию никто не оплачивает выданную ссылку.

Повторяет поверхность клиента MCP ЮKassa, которой пользуются агенты: платежи, возвраты и чеки.
Фильтры по датам не применяются: в прогоне один бизнес и одна смена.
"""

from dataclasses import dataclass, field, replace

from bron.yookassa.models import Page, Payment, ReceiptInfo, Refund

PAYMENT_LINK = "https://yookassa.example/checkout/"


@dataclass
class FakeGateway:
    payments: dict[str, Payment] = field(default_factory=dict)
    refunds: dict[str, Refund] = field(default_factory=dict)

    async def create_payment(
        self,
        amount_kop: int,
        description: str,
        receipt: dict,
        save_payment_method: str | None = None,
        payment_method_id: str | None = None,
        *,
        booking_id: int | None = None,
    ) -> Payment:
        number = len(self.payments) + 1
        payment = Payment(
            id=f"payment-{number}",
            status="pending",
            amount_kop=amount_kop,
            description=description,
            confirmation_url=f"{PAYMENT_LINK}{number}",
        )
        self.payments[payment.id] = payment
        return payment

    async def get_payment(self, id: str) -> Payment:
        return self.payments[id]

    async def list_payments(
        self, *, limit: int | None = None, cursor: str | None = None, **filters
    ) -> Page[Payment]:
        items = [p for p in self.payments.values() if filters.get("status") in (None, p.status)]
        return Page(items=tuple(items[:limit]))

    async def create_refund(
        self, *, payment_id: str, amount_kop: int, description: str, receipt: dict
    ) -> Refund:
        refund = Refund(f"refund-{len(self.refunds) + 1}", "succeeded", amount_kop, payment_id, description)
        self.refunds[refund.id] = refund
        return refund

    async def get_refund(self, id: str) -> Refund:
        return self.refunds[id]

    async def list_refunds(
        self, *, payment_id: str | None = None, cursor: str | None = None, **filters
    ) -> Page[Refund]:
        return Page(items=tuple(r for r in self.refunds.values() if payment_id in (None, r.payment_id)))

    async def get_receipts(
        self,
        *,
        payment_id: str | None = None,
        refund_id: str | None = None,
        cursor: str | None = None,
        **filters,
    ) -> Page[ReceiptInfo]:
        payment = self.payments.get(payment_id or "")
        if payment is not None and payment.status == "succeeded":
            return Page(
                items=(ReceiptInfo(f"receipt-{payment.id}", "payment", "succeeded", payment_id=payment.id),)
            )
        if refund_id in self.refunds:
            return Page(
                items=(ReceiptInfo(f"receipt-{refund_id}", "refund", "succeeded", refund_id=refund_id),)
            )
        return Page(items=())

    def pay(self, id: str) -> None:
        self.payments[id] = replace(self.payments[id], status="succeeded")

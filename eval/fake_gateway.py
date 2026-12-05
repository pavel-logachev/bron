"""Подменная ЮKassa: по умолчанию никто не оплачивает выданную ссылку."""

from dataclasses import dataclass, field, replace

from bron.yookassa.models import Page, Payment

PAYMENT_LINK = "https://yookassa.example/checkout/"


@dataclass
class FakeGateway:
    payments: dict[str, Payment] = field(default_factory=dict)

    async def create_payment(
        self,
        amount_kop: int,
        description: str,
        receipt: dict,
        save_payment_method: str | None = None,
        payment_method_id: str | None = None,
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
        self, *, created_at_gte: str | None = None, limit: int | None = None
    ) -> Page[Payment]:
        return Page(items=tuple(list(self.payments.values())[:limit]))

    def pay(self, id: str) -> None:
        self.payments[id] = replace(self.payments[id], status="succeeded")

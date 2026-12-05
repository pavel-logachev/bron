"""Создает один неоплаченный платеж 10.00 RUB в тестовом магазине хакатона."""

import asyncio
import os
import sys

from bron.yookassa.client import YooKassaMCP
from bron.yookassa.errors import YooKassaError
from bron.yookassa.models import Payment
from bron.yookassa.receipt import ReceiptItem, build_receipt

URL = "https://mcp.yookassa.ru/hackathon"
AMOUNT_KOP = 1000
DESCRIPTION = "Bron smoke"


def _show_payment(operation: str, payment: Payment) -> None:
    print(
        f"{operation}: id={payment.id} status={payment.status} "
        f"confirmation_url={bool(payment.confirmation_url)}"
    )


async def smoke(client: YooKassaMCP) -> None:
    """Проверяет инструменты и одну запись без проведения оплаты."""
    await client.initialize()
    names = sorted(tool["name"] for tool in await client.list_tools())
    print("tools/list:", ", ".join(names))
    required = {"create_payment", "get_payment", "get_receipts", "get_payments"}
    if missing := required.difference(names):
        raise YooKassaError("missing_tools", ", ".join(sorted(missing)))

    receipt = build_receipt(
        "smoke@example.com",
        [ReceiptItem(DESCRIPTION, AMOUNT_KOP, 1)],
        1,
        "full_prepayment",
        amount_kop=AMOUNT_KOP,
    )
    payment = await client.create_payment(AMOUNT_KOP, DESCRIPTION, receipt)
    _show_payment("create_payment", payment)
    saved = await client.get_payment(payment.id)
    _show_payment("get_payment", saved)
    if saved.id != payment.id or payment.amount_kop != AMOUNT_KOP or saved.amount_kop != AMOUNT_KOP:
        raise YooKassaError("payment_mismatch", "Платеж не совпал с записью на 10.00 RUB")
    if not payment.confirmation_url:
        raise YooKassaError("missing_confirmation_url", "Нет ссылки на форму оплаты")
    receipts = await client.get_receipts(payment_id=payment.id)
    print(f"get_receipts: count={len(receipts)}")
    for item in receipts:
        print(f"  id={item.id} type={item.type} status={item.status}")
    payments = await client.list_payments(limit=3)
    print(f"get_payments: count={len(payments)}")
    for item in payments:
        _show_payment("  payment", item)


async def _main() -> int:
    token = os.environ.get("BRON_YOOKASSA_MCP_TOKEN")
    if not token:
        print("Укажите BRON_YOOKASSA_MCP_TOKEN для тестового магазина", file=sys.stderr)
        return 2
    async with YooKassaMCP(URL, token) as client:
        try:
            await smoke(client)
        except YooKassaError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))

"""Фоновые задачи: истечение броней и проверка оплат (вебхуков у MCP ЮKassa нет)."""

from __future__ import annotations

import asyncio
import logging

from bron.core.payments import poll_payments
from bron.core.refunds import poll_refunds
from bron.core.timeutil import utcnow
from bron.core.waitlist import expire_and_offer
from bron.services import Services

log = logging.getLogger("bron.workers")


async def tick(services: Services) -> dict[str, int]:
    now = utcnow()
    with services.factory() as s:
        expired = expire_and_offer(s, now)
        counts = await poll_payments(s, services.gateway, now)
        refunds = await poll_refunds(s, services.gateway, now)
        counts.update({f"refund_{status}": count for status, count in refunds.items()})
    if expired:
        counts["expired"] = len(expired)
    return counts


async def run_forever(services: Services, interval: float = 5.0) -> None:
    while True:
        try:
            counts = await tick(services)
            if set(counts) - {"pending"}:
                log.info("tick %s", counts)
        except Exception:
            log.exception("Ошибка фоновой задачи")
        await asyncio.sleep(interval)

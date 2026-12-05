"""Фоновые задачи: истечение броней и проверка оплат (вебхуков у MCP ЮKassa нет)."""

from __future__ import annotations

import asyncio
import logging

from bron.core.booking import expire_holds
from bron.core.payments import poll_payments
from bron.core.timeutil import utcnow
from bron.services import Services

log = logging.getLogger("bron.workers")


async def tick(services: Services) -> dict[str, int]:
    now = utcnow()
    with services.factory() as s:
        expired = expire_holds(s, now)
        s.commit()
        counts = await poll_payments(s, services.gateway, now)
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

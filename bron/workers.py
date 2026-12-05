"""Фоновые задачи: истечение броней, проверка оплат, напоминания о визите."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from bron.core.payments import poll_payments
from bron.core.refunds import poll_refunds
from bron.core.reminders import send_due_reminders
from bron.core.timeutil import utcnow
from bron.core.waitlist import expire_and_offer
from bron.services import Services

log = logging.getLogger("bron.workers")


async def tick(services: Services, *, now: datetime | None = None) -> dict[str, int]:
    now = now if now is not None else utcnow()
    with services.factory() as s:
        expired = expire_and_offer(s, now)
        counts = await poll_payments(s, services.gateway, now)
        refunds = await poll_refunds(s, services.gateway, now)
        counts.update({f"refund_{status}": count for status, count in refunds.items()})
        reminded = send_due_reminders(s, now, services.settings.reminder_hours)
    if reminded:
        counts["reminded"] = reminded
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

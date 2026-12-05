"""Живой диалог владельца на временной базе. ЮKassa доступна только для чтения.

uv run python scripts/owner_chat.py
Или передайте свои фразы аргументами.
"""

import asyncio
import sys
import tempfile
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import select

from bron.agents.owner import OwnerAgent, owner_conversation
from bron.agents.tools import ToolContext
from bron.config import get_settings
from bron.core.booking import BookingStatus, Channel, available_slots, hold_slot
from bron.core.journal import AgentStep
from bron.core.models import Client
from bron.core.payments import PaymentRecord, PaymentStatus
from bron.core.timeutil import to_db, utcnow
from bron.seed import seed_yulia
from bron.services import Services

DEMO = [
    "что у меня завтра",
    "в субботу с 12 до 15 занята",
    "сколько пришло за неделю",
    "верни Ане предоплату",
]


class ReadOnlyShop:
    def __init__(self, gateway) -> None:
        self.gateway = gateway
        self.reads = []

    async def list_payments(self, **filters):
        result = await self.gateway.list_payments(**filters)
        self.reads.append("get_payments")
        return result

    async def list_refunds(self, **filters):
        result = await self.gateway.list_refunds(**filters)
        self.reads.append("get_refunds")
        return result

    async def get_receipts(self, **filters):
        result = await self.gateway.get_receipts(**filters)
        self.reads.append("get_receipts")
        return result


def fixtures(services: Services, now: datetime) -> int:
    with services.factory() as s:
        t = seed_yulia(s)
        svc = next(x for x in t.services if x.name == "2D")
        zone = ZoneInfo(t.timezone)
        local = now.astimezone(zone)
        tomorrow = local.date() + timedelta(days=1)
        saturday = local.date() + timedelta(days=(5 - local.weekday()) % 7)
        if datetime.combine(saturday, time(12), zone) <= local:
            saturday += timedelta(days=7)
        for n, (name, first, last) in enumerate(
            (
                ("Аня", tomorrow, tomorrow + timedelta(days=2)),
                ("Ольга", saturday, saturday + timedelta(days=7)),
            ),
            start=1,
        ):
            slots = available_slots(s, t, svc, first, last, now)
            slot = next(slot for slot in slots if slot.start.astimezone(zone).hour == (14 if n == 1 else 13))
            client = Client(tenant_id=t.id, name=name, email=f"demo{n}@example.com")
            s.add(client)
            s.flush()
            b = hold_slot(
                s, tenant=t, client=client, service=svc, start=slot.start, channel=Channel.CHAT, now=now
            )
            if n == 1:
                # Локальная синтетическая предоплата. В выданном магазине такого платежа нет.
                b.status = BookingStatus.PAID
                b.hold_expires_at = None
                s.add(
                    PaymentRecord(
                        tenant_id=t.id,
                        booking_id=b.id,
                        yk_payment_id="local-demo-only",
                        amount_kop=b.prepay_kop,
                        payment_mode="prepayment",
                        status=PaymentStatus.SUCCEEDED,
                        created_at=to_db(now),
                    )
                )
                s.commit()
        return t.id


async def main(lines: list[str]) -> None:
    st = get_settings()
    if not st.yandex_auth() or not st.yandex_folder_id or not st.yookassa_mcp_token.get_secret_value():
        raise SystemExit("Нужны учетные данные Yandex AI Studio и тестового магазина ЮKassa")
    now = utcnow()
    with tempfile.TemporaryDirectory(prefix="bron-owner-") as tmp:
        services = Services(st.model_copy(update={"database_path": str(Path(tmp) / "owner.db")}))
        try:
            tenant_id = fixtures(services, now)
            gw = ReadOnlyShop(services.gateway(tenant_id))
            with services.factory() as s:
                conversation_id = owner_conversation(s, tenant_id, "cli", now, create=True).id
                s.commit()
            ctx = ToolContext(services.factory, tenant_id, conversation_id, Channel.OWNER, lambda: now)
            agent = OwnerAgent(services.llm, lambda _tenant_id: gw)
            last_id = 0
            llm_failed = False
            for line in lines:
                n = len(gw.reads)
                r = await agent.reply(ctx, line)
                with services.factory() as s:
                    steps = list(
                        s.scalars(select(AgentStep).where(AgentStep.id > last_id).order_by(AgentStep.id))
                    )
                if steps:
                    last_id = steps[-1].id
                llm_failed |= any(step.kind == "llm" and not step.ok for step in steps)
                calls = [
                    step.name + ("" if step.ok else " (ошибка)") for step in steps if step.kind == "tool"
                ]
                print(f"> {line}\n< {r.text}")
                print(f"  Инструменты: {', '.join(calls) or 'нет'}; MCP: {', '.join(gw.reads[n:]) or 'нет'}")
                for p in r.proposals:
                    print(f"  Предложение №{p['id']}: {p['kind']}, {p['status']}")
                print()
            if llm_failed:
                raise SystemExit("Один или несколько вызовов модели завершились ошибкой")
            if lines == DEMO and not {"get_payments", "get_refunds"}.issubset(gw.reads):
                raise SystemExit("Контрольный прогон не прочитал оба списка ЮKassa")
        finally:
            services.factory.kw["bind"].dispose()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:] or DEMO))

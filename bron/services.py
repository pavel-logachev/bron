"""Сборка зависимостей: база, модель, клиенты ЮKassa по бизнесам."""

from __future__ import annotations

import threading
from collections import OrderedDict
from contextlib import suppress
from functools import cached_property, partial
from time import monotonic

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from bron.config import Settings
from bron.core.journal import AgentStep
from bron.core.models import Tenant
from bron.core.payments import PaymentRecord
from bron.core.refunds import RefundRecord
from bron.core.timeutil import to_db, utcnow
from bron.core.vault import seal, unseal
from bron.db import init_db, make_engine, make_session_factory
from bron.llm.gateway import LLM
from bron.mcp.server import BusinessMcp
from bron.yookassa.client import YooKassaMCP


class Services:
    """Один экземпляр на процесс. Клиенты ЮKassa кешируются по бизнесу."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._gateways: dict[int, YooKassaMCP] = {}
        self._journal_reads: OrderedDict[tuple[int, str, str | None], float] = OrderedDict()
        self._journal_lock = threading.Lock()

    @cached_property
    def factory(self) -> sessionmaker[Session]:
        engine = make_engine(self.settings.database_path)
        init_db(engine)
        return make_session_factory(engine)

    @cached_property
    def llm(self) -> LLM:
        s = self.settings
        return LLM(
            auth=s.yandex_auth(),
            folder_id=s.yandex_folder_id,
            model=s.llm_model,
            fallback_model=s.llm_fallback_model,
        )

    @cached_property
    def mcp(self) -> BusinessMcp:
        return BusinessMcp(
            self.factory, self.gateway, utcnow, secret_key=self.settings.secret_key.get_secret_value()
        )

    def tenant_token(self, tenant: Tenant) -> str:
        # Свой магазин бизнеса (токен зашифрован в базе), иначе магазин из настроек.
        if tenant.yookassa_token_enc:
            return unseal(self.settings.secret_key.get_secret_value(), tenant.yookassa_token_enc)
        return self.settings.yookassa_mcp_token.get_secret_value()

    def test_mode(self, tenant: Tenant) -> bool:
        """Бизнес без своего токена работает на магазине стенда; если тот тестовый – оплата тестовая."""
        return not tenant.yookassa_token_enc and self.settings.yookassa_test_shop

    def seal_token(self, token: str) -> str:
        return seal(self.settings.secret_key.get_secret_value(), token)

    async def check_shop_token(self, token: str) -> None:
        """Проверяет токен MCP магазина живым запросом к ЮKassa. Ошибки – YooKassaError."""
        async with YooKassaMCP(self.settings.yookassa_mcp_url, token) as yk:
            await yk.list_payments(limit=1)

    def gateway(self, tenant_id: int) -> YooKassaMCP:
        if tenant_id not in self._gateways:
            with self.factory() as s:
                t = s.get(Tenant, tenant_id)
                if t is None:
                    raise ValueError("Бизнес не найден")
                token = self.tenant_token(t)
            self._gateways[tenant_id] = YooKassaMCP(
                self.settings.yookassa_mcp_url, token, journal=partial(self._yookassa_journal, tenant_id)
            )
        return self._gateways[tenant_id]

    def _yookassa_journal(
        self,
        tenant_id: int,
        name: str,
        payment_id: str | None,
        refund_id: str | None,
        booking_id: int | None,
        duration_ms: int,
        ok: bool,
        error: str | None,
    ) -> None:
        # Вызов MCP ЮKassa может идти внутри открытой транзакции брони: пишем журнал из потока,
        # он дождется освобождения базы и не задержит сам платеж. Аргументы не храним – там чек.
        # Фоновая проверка оплат читает статус каждые несколько секунд: успешные чтения пишем
        # не чаще раза в минуту, иначе они вытеснят из журнала все остальное.
        if ok and name.startswith("get_"):
            with self._journal_lock:
                now = monotonic()
                while self._journal_reads and now - next(iter(self._journal_reads.values())) >= 60:
                    self._journal_reads.popitem(last=False)
                key = (tenant_id, name, payment_id)
                if key in self._journal_reads:
                    return
                self._journal_reads[key] = now
        step = {
            "tenant_id": tenant_id,
            "kind": "yookassa",
            "name": name,
            "ok": ok,
            "detail": {"error": error} if error else {},
            "duration_ms": duration_ms,
            "created_at": to_db(utcnow()),
        }
        threading.Thread(
            target=self._write_yookassa_step, args=(step, payment_id, refund_id, booking_id), daemon=True
        ).start()

    def _write_yookassa_step(
        self, step: dict, payment_id: str | None, refund_id: str | None, booking_id: int | None
    ) -> None:
        # Запрос по полному id выполняем только в потоке журнала; в detail идет лишь его начало.
        with suppress(Exception), self.factory() as s:
            if (booking_id is None and payment_id) or (payment_id is None and refund_id):
                query = select(PaymentRecord.booking_id, PaymentRecord.yk_payment_id).where(
                    PaymentRecord.tenant_id == step["tenant_id"]
                )
                if payment_id:
                    query = query.where(PaymentRecord.yk_payment_id == payment_id)
                else:
                    query = query.join(RefundRecord, RefundRecord.payment_id == PaymentRecord.id).where(
                        RefundRecord.yk_refund_id == refund_id
                    )
                match = s.execute(query).first()
                if match is not None:
                    booking_id, payment_id = match
        if payment_id:
            step["detail"]["payment_id"] = payment_id[:8]
        if booking_id is not None:
            step["detail"]["booking_id"] = booking_id
        self.write_journal_step(step)

    def write_journal_step(self, step: dict) -> None:
        with suppress(Exception), self.factory() as s:
            s.add(AgentStep(**step))
            s.commit()

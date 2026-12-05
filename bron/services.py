"""Сборка зависимостей: база, модель, клиенты ЮKassa по бизнесам."""

from __future__ import annotations

from functools import cached_property

from sqlalchemy.orm import Session, sessionmaker

from bron.config import Settings
from bron.core.models import Tenant
from bron.core.timeutil import utcnow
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
            self._gateways[tenant_id] = YooKassaMCP(self.settings.yookassa_mcp_url, token)
        return self._gateways[tenant_id]

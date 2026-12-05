"""Сборка зависимостей: база, модель, клиенты ЮKassa по бизнесам."""

from __future__ import annotations

from functools import cached_property

from sqlalchemy.orm import Session, sessionmaker

from bron.config import Settings
from bron.core.models import Tenant
from bron.core.timeutil import utcnow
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
        return BusinessMcp(self.factory, self.gateway, utcnow)

    def tenant_token(self, tenant: Tenant) -> str:
        # Токен бизнеса из базы (шифрование – задача #19), иначе токен первого бизнеса из настроек.
        return tenant.yookassa_token_enc or self.settings.yookassa_mcp_token.get_secret_value()

    def gateway(self, tenant_id: int) -> YooKassaMCP:
        if tenant_id not in self._gateways:
            with self.factory() as s:
                t = s.get(Tenant, tenant_id)
                if t is None:
                    raise ValueError("Бизнес не найден")
                token = self.tenant_token(t)
            self._gateways[tenant_id] = YooKassaMCP(self.settings.yookassa_mcp_url, token)
        return self._gateways[tenant_id]

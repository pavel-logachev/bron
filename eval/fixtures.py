"""Каталог и исходные данные из контекста кейса."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, TypeVar

from sqlalchemy.orm import Session

from bron.core.models import Tenant
from bron.llm.gateway import LLM
from bron.onboarding import CatalogDraft, ServiceDraft, create_tenant, draft_from_text
from bron.seed import seed_yulia
from eval.cases import Case

T = TypeVar("T")


class FixtureModelMissing(Exception):
    """На промахе кэша для разбора контекста нужна модель."""


def _digest(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as stream:
        tmp = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=False)
            stream.close()
            tmp.replace(path)
        finally:
            stream.close()
            tmp.unlink(missing_ok=True)


class FixtureCache:
    def __init__(self, root: Path | None):
        self.root = root
        self.locks: dict[Path, asyncio.Lock] = {}

    async def get(
        self,
        namespace: str,
        text: str,
        parse: Callable[[], Awaitable[T]],
        load: Callable[[dict], T],
        dump: Callable[[T], dict],
    ) -> T:
        if self.root is None:
            return await parse()
        path = self.root / namespace / f"{_digest(text)}.json"
        async with self.locks.setdefault(path, asyncio.Lock()):
            try:
                return load(json.loads(path.read_text(encoding="utf-8")))
            except (FileNotFoundError, TypeError, ValueError, KeyError):
                pass
            result = await parse()
            _write_json(path, dump(result))
            return result


def _catalog_from_json(raw: dict) -> CatalogDraft:
    fields: dict[str, Any] = {**raw, "services": [ServiceDraft(**item) for item in raw["services"]]}
    return CatalogDraft(**fields)


async def build_tenant(db: Session, case: Case, llm: LLM | None, cache: FixtureCache) -> Tenant:
    if not case.price_list.strip() or (case.shop == "yulia" and case.price_list.strip() == "yulia"):
        return seed_yulia(db)

    async def parse() -> CatalogDraft:
        if llm is None:
            raise FixtureModelMissing
        return await draft_from_text(llm, case.price_list)

    draft = await cache.get("catalog-v1", case.price_list, parse, _catalog_from_json, CatalogDraft.to_json)
    return create_tenant(db, draft, name=draft.business_name or case.shop or "Бизнес", address=draft.address)

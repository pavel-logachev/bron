"""Точка входа веб-приложения."""

import asyncio
import contextlib
import logging
import re
from collections.abc import AsyncIterator
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from bron import __version__
from bron.config import Settings, get_settings
from bron.mcp.http import router as mcp_router
from bron.services import Services
from bron.web.onboard import router as onboard_router
from bron.web.owner import router as owner_router
from bron.web.owner_agent import router as owner_agent_router
from bron.web.routes import router


class _RedactKeys(logging.Filter):
    """Ключ кабинета владельца в адресе не попадает в журнал доступа."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                re.sub(r"key=[^&\s\"]+", "key=***", a) if isinstance(a, str) else a for a in record.args
            )
        return True


def create_app(settings: Settings | None = None, *, workers: bool = True) -> FastAPI:
    settings = settings or get_settings()
    services = Services(settings)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        task = None
        if workers:
            from bron.workers import run_forever

            task = asyncio.create_task(run_forever(services))
        yield
        if task:
            task.cancel()

    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").addFilter(_RedactKeys())
    app = FastAPI(title="Бронь", version=__version__, lifespan=lifespan)
    app.state.services = services
    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "web" / "static")), name="static")
    app.include_router(router)
    app.include_router(mcp_router)
    app.include_router(onboard_router)
    app.include_router(owner_router)
    app.include_router(owner_agent_router)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    return app


app = create_app()

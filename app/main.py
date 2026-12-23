"""Application entrypoint: startup reconciliation, graceful shutdown, and FastAPI app."""

from __future__ import annotations

from contextlib import asynccontextmanager
import logging
from typing import AsyncIterator

from fastapi import FastAPI

from app.api import build_api_router, load_or_create_admin_token
from app.config import AppConfig, load_config
from app.jobs import HostController

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)


def create_app(cfg: AppConfig | None = None) -> FastAPI:
    config = cfg or load_config()
    controller = HostController(config)
    admin_token = load_or_create_admin_token(config.host.admin_token_file)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        controller.startup()
        try:
            yield
        finally:
            controller.shutdown()

    app = FastAPI(
        title="UNO Q Minecraft Host",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.controller = controller
    app.include_router(build_api_router(controller, config, admin_token))
    return app


app = create_app()

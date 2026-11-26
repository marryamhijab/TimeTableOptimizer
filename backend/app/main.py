"""FastAPI application factory and ASGI entry point."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes.health import router as health_router
from app.core.config import Settings, get_settings
from app.core.exceptions import (
    DatabaseConnectionError,
    register_exception_handlers,
)
from app.core.logging import configure_logging
from app.database.connection import DatabaseManager

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    database_manager: DatabaseManager | None = None,
) -> FastAPI:
    """Create the application, allowing settings and database injection in tests."""
    app_settings = settings or get_settings()
    configure_logging(app_settings.log_level)
    db_manager = database_manager or DatabaseManager(app_settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            await db_manager.connect()
        except DatabaseConnectionError as exc:
            logger.warning("MongoDB is unavailable during startup: %s", exc)
        try:
            yield
        finally:
            await db_manager.close()

    application = FastAPI(
        title=app_settings.app_name,
        version=app_settings.app_version,
        debug=app_settings.debug,
        lifespan=lifespan,
    )
    application.state.settings = app_settings
    application.state.database_manager = db_manager

    application.add_middleware(
        CORSMiddleware,
        allow_origins=app_settings.cors_origins,
        allow_credentials="*" not in app_settings.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    application.include_router(
        health_router, prefix=app_settings.api_v1_prefix.rstrip("/")
    )
    register_exception_handlers(application)
    return application


app = create_app()

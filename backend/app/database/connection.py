"""Asynchronous MongoDB connection and Beanie initialization."""

import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from beanie import init_beanie
from pymongo import AsyncMongoClient

from app.core.config import Settings
from app.core.exceptions import DatabaseConnectionError
from app.models import DOCUMENT_MODELS

logger = logging.getLogger(__name__)


def _safe_error_detail(exc: Exception) -> str:
    """Return only the diagnostic category, never driver-supplied details."""
    return type(exc).__name__


class DatabaseManager:
    """Owns the MongoDB client for one application lifecycle."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client: AsyncMongoClient[Any] | None = None

    @property
    def client(self) -> AsyncMongoClient[Any]:
        """Return the connected client without exposing its configuration."""
        if self._client is None:
            raise DatabaseConnectionError("MongoDB client is not connected.")
        return self._client

    async def connect(
        self,
        *,
        client_options: Mapping[str, Any] | None = None,
        before_beanie: Callable[[AsyncMongoClient[Any]], Awaitable[None]]
        | None = None,
    ) -> None:
        """Ping MongoDB, optionally check before Beanie, then initialize models."""
        if self._client is not None:
            await self.ping()
            return

        client: AsyncMongoClient[Any] | None = None
        try:
            options: dict[str, Any] = {
                "serverSelectionTimeoutMS": 5000,
                "connectTimeoutMS": 5000,
                "tz_aware": True,
            }
            if client_options is not None:
                options.update(client_options)
            client = AsyncMongoClient(
                self._settings.database_url,
                **options,
            )
            await client.admin.command("ping")
            if before_beanie is not None:
                await before_beanie(client)
            database = client.get_database(self._settings.database_name)
            await init_beanie(
                database=database,
                document_models=DOCUMENT_MODELS,
            )
        except Exception as exc:
            if client is not None:
                try:
                    await client.close()
                except Exception as close_exc:
                    logger.error(
                        "MongoDB client cleanup failed (%s).",
                        _safe_error_detail(close_exc),
                    )
                    raise DatabaseConnectionError(
                        "MongoDB setup failed "
                        f"({type(exc).__name__}) and client cleanup failed "
                        f"({type(close_exc).__name__}). Check DATABASE_URL, "
                        "DATABASE_NAME, and MongoDB availability."
                    ) from None
            logger.error(
                "MongoDB connection or Beanie initialization failed (%s).",
                _safe_error_detail(exc),
            )
            raise DatabaseConnectionError(
                "MongoDB connection or initialization failed "
                f"({type(exc).__name__}). Check DATABASE_URL, DATABASE_NAME, "
                "and MongoDB availability."
            ) from None

        self._client = client

    async def ping(self) -> None:
        """Verify connectivity, establishing the connection if necessary."""
        if self._client is None:
            await self.connect()
            return

        try:
            await self._client.admin.command("ping")
        except Exception as exc:
            logger.error(
                "MongoDB readiness ping failed (%s).",
                _safe_error_detail(exc),
            )
            raise DatabaseConnectionError(
                "MongoDB readiness check failed "
                f"({type(exc).__name__}). Check DATABASE_URL and availability."
            ) from None

    async def close(self) -> None:
        """Close the asynchronous client when the application shuts down."""
        if self._client is not None:
            client = self._client
            self._client = None
            await client.close()

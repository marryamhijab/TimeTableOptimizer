"""Asynchronous MongoDB connection and Beanie initialization."""

import logging
import re
from typing import Any

from beanie import init_beanie
from pymongo import AsyncMongoClient

from app.core.config import Settings
from app.core.exceptions import DatabaseConnectionError

logger = logging.getLogger(__name__)
_MONGODB_URI_PATTERN = re.compile(
    r"mongodb(?:\+srv)?://[^\s\"'<>]+", re.IGNORECASE
)
_SENSITIVE_VALUE_PATTERN = re.compile(
    r"(?i)\b(password|passwd|pwd|token|secret)\b"
    r"(\s*[:=]\s*)('[^']*'|\"[^\"]*\"|[^,\s;]+)"
)


def _safe_error_detail(exc: Exception) -> str:
    """Keep useful driver diagnostics while removing URIs and credential values."""
    detail = _MONGODB_URI_PATTERN.sub("<MongoDB URI redacted>", str(exc))
    detail = _SENSITIVE_VALUE_PATTERN.sub(r"\1\2<redacted>", detail)
    return detail[:1000]


class DatabaseManager:
    """Owns the MongoDB client for one application lifecycle."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client: AsyncMongoClient[Any] | None = None

    async def connect(self) -> None:
        """Ping MongoDB and initialize Beanie without application documents."""
        if self._client is not None:
            await self.ping()
            return

        client: AsyncMongoClient[Any] | None = None
        try:
            client = AsyncMongoClient(
                self._settings.database_url,
                serverSelectionTimeoutMS=5000,
                connectTimeoutMS=5000,
            )
            await client.admin.command("ping")
            database = client.get_database(self._settings.database_name)
            await init_beanie(database=database, document_models=[])
        except Exception as exc:
            if client is not None:
                try:
                    await client.close()
                except Exception as close_exc:
                    logger.error(
                        "MongoDB client cleanup failed (%s): %s",
                        type(close_exc).__name__,
                        _safe_error_detail(close_exc),
                    )
                    raise DatabaseConnectionError(
                        "MongoDB setup failed "
                        f"({type(exc).__name__}) and client cleanup failed "
                        f"({type(close_exc).__name__}). Check DATABASE_URL, "
                        "DATABASE_NAME, and MongoDB availability."
                    ) from exc
            logger.error(
                "MongoDB connection or Beanie initialization failed (%s): %s",
                type(exc).__name__,
                _safe_error_detail(exc),
            )
            raise DatabaseConnectionError(
                "MongoDB connection or initialization failed "
                f"({type(exc).__name__}). Check DATABASE_URL, DATABASE_NAME, "
                "and MongoDB availability."
            ) from exc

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
                "MongoDB readiness ping failed (%s): %s",
                type(exc).__name__,
                _safe_error_detail(exc),
            )
            raise DatabaseConnectionError(
                "MongoDB readiness check failed "
                f"({type(exc).__name__}). Check DATABASE_URL and availability."
            ) from exc

    async def close(self) -> None:
        """Close the asynchronous client when the application shuts down."""
        if self._client is not None:
            client = self._client
            self._client = None
            await client.close()

"""Application exceptions and centralized HTTP exception handlers."""

import logging

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)


class DatabaseConnectionError(RuntimeError):
    """Raised when MongoDB cannot be initialized or reached."""


class CatalogServiceError(Exception):
    """Expected catalog API error with a safe HTTP status and message."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class GenerationServiceError(Exception):
    """Expected timetable-generation API error with a safe HTTP status and message."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class AllocationImportServiceError(Exception):
    """Expected allocation-import API error with a safe HTTP status and message."""

    def __init__(
        self,
        status_code: int,
        detail: str,
        *,
        errors: list[dict[str, object]] | None = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.errors = errors


async def _validation_exception_handler(
    _: Request, exc: RequestValidationError
) -> JSONResponse:
    errors = [
        {
            "location": error.get("loc"),
            "message": error.get("msg"),
            "type": error.get("type"),
        }
        for error in exc.errors()
    ]
    return JSONResponse(
        status_code=422,
        content={"detail": "Request validation failed.", "errors": errors},
    )


async def _http_exception_handler(
    _: Request, exc: StarletteHTTPException
) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=exc.headers,
    )


async def _unexpected_exception_handler(
    _: Request, exc: Exception
) -> JSONResponse:
    logger.exception("Unhandled application error", exc_info=exc)
    return JSONResponse(
        status_code=500,
        content={"detail": "An unexpected error occurred."},
    )


async def _catalog_exception_handler(
    _: Request, exc: CatalogServiceError
) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
    )


async def _database_connection_exception_handler(
    _: Request, __: DatabaseConnectionError
) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"detail": "The database service is unavailable."},
    )


async def _generation_exception_handler(
    _: Request, exc: GenerationServiceError
) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
    )


async def _allocation_import_exception_handler(
    _: Request, exc: AllocationImportServiceError
) -> JSONResponse:
    content: dict[str, object] = {"detail": exc.detail}
    if exc.errors is not None:
        content["errors"] = jsonable_encoder(exc.errors)
    return JSONResponse(
        status_code=exc.status_code,
        content=content,
    )


def register_exception_handlers(app: FastAPI) -> None:
    """Register consistent, non-sensitive API error responses."""
    app.add_exception_handler(
        RequestValidationError, _validation_exception_handler
    )
    app.add_exception_handler(
        StarletteHTTPException, _http_exception_handler
    )
    app.add_exception_handler(
        DatabaseConnectionError,
        _database_connection_exception_handler,
    )
    app.add_exception_handler(CatalogServiceError, _catalog_exception_handler)
    app.add_exception_handler(
        GenerationServiceError,
        _generation_exception_handler,
    )
    app.add_exception_handler(
        AllocationImportServiceError,
        _allocation_import_exception_handler,
    )
    app.add_exception_handler(Exception, _unexpected_exception_handler)

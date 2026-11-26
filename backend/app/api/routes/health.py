"""Liveness and database readiness endpoints."""

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.core.exceptions import DatabaseConnectionError

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/health", tags=["health"])


@router.get("/live", summary="Check API liveness")
async def live() -> dict[str, str]:
    """Report that the API process is serving requests."""
    return {"status": "ok"}


@router.get(
    "/ready",
    summary="Check API and database readiness",
    response_model=None,
)
async def ready(request: Request) -> dict[str, str] | JSONResponse:
    """Report readiness only after verifying the MongoDB connection."""
    database_manager = request.app.state.database_manager
    try:
        await database_manager.ping()
    except DatabaseConnectionError as exc:
        logger.warning("Database readiness check failed: %s", exc)
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "database": "disconnected"},
        )

    return {"status": "ready", "database": "connected"}

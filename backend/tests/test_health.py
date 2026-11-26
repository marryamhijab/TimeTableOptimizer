"""Health endpoint and application initialization tests."""

import asyncio

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response

from app.core.config import Settings
from app.core.exceptions import DatabaseConnectionError
from app.main import create_app


class AvailableDatabase:
    async def connect(self) -> None:
        return None

    async def ping(self) -> None:
        return None

    async def close(self) -> None:
        return None


class UnavailableDatabase:
    async def connect(self) -> None:
        raise DatabaseConnectionError("MongoDB is unavailable.")

    async def ping(self) -> None:
        raise DatabaseConnectionError("MongoDB is unavailable.")

    async def close(self) -> None:
        return None


def make_settings() -> Settings:
    return Settings(_env_file=None, debug=True)


async def get_response(app: FastAPI, path: str) -> Response:
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            return await client.get(path)


def test_live_endpoint_does_not_require_database() -> None:
    app = create_app(make_settings(), UnavailableDatabase())

    response = asyncio.run(get_response(app, "/api/v1/health/live"))

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_ready_endpoint_verifies_database() -> None:
    app = create_app(make_settings(), AvailableDatabase())

    response = asyncio.run(get_response(app, "/api/v1/health/ready"))

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "database": "connected"}


def test_ready_endpoint_returns_503_when_database_is_unavailable() -> None:
    app = create_app(make_settings(), UnavailableDatabase())

    response = asyncio.run(get_response(app, "/api/v1/health/ready"))

    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "database": "disconnected",
    }


def test_application_initialization_and_http_error_response() -> None:
    app = create_app(make_settings(), AvailableDatabase())

    assert app.title == "TimeTableOptimizer API"
    assert app.version == "1.0.0"
    assert app.openapi_url == "/openapi.json"
    assert app.docs_url == "/docs"
    assert app.redoc_url == "/redoc"

    response = asyncio.run(get_response(app, "/not-found"))

    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}


def test_validation_error_response_does_not_echo_input() -> None:
    app = create_app(make_settings(), AvailableDatabase())

    async def validation_route(value: int) -> dict[str, int]:
        return {"value": value}

    app.add_api_route("/validation-test", validation_route, methods=["GET"])
    response = asyncio.run(
        get_response(app, "/validation-test?value=not-an-integer")
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "Request validation failed."
    assert response.json()["errors"][0]["location"] == ["query", "value"]
    assert "input" not in response.json()["errors"][0]

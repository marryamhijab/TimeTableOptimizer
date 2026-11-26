"""Database lifecycle tests using an isolated MongoDB client."""

import asyncio

from app.core.config import Settings
from app.database import connection
from app.database.connection import DatabaseManager


def test_safe_error_detail_redacts_uri_and_secret_values() -> None:
    error = Exception(
        "could not connect to "
        "mongodb+srv://cluster.example/db?retryWrites=true "
        "password=synthetic-test-value"
    )

    detail = connection._safe_error_detail(error)

    assert "mongodb+srv://cluster.example" not in detail
    assert "cluster.example" not in detail
    assert "synthetic-test-value" not in detail
    assert "MongoDB URI redacted" in detail
    assert "password=<redacted>" in detail


class FakeAdmin:
    def __init__(self) -> None:
        self.commands: list[str] = []

    async def command(self, name: str) -> dict[str, int]:
        self.commands.append(name)
        return {"ok": 1}


class FakeMongoClient:
    def __init__(self, *_: object, **__: object) -> None:
        self.admin = FakeAdmin()
        self.closed = False
        self.database_name: str | None = None

    def get_database(self, name: str) -> object:
        self.database_name = name
        return object()

    async def close(self) -> None:
        self.closed = True


def test_database_lifecycle_pings_initializes_and_closes(monkeypatch) -> None:
    async def run_lifecycle() -> None:
        client = FakeMongoClient()
        initialized: dict[str, object] = {}

        def make_client(*args: object, **kwargs: object) -> FakeMongoClient:
            initialized["url"] = args[0]
            initialized["options"] = kwargs
            return client

        async def initialize_beanie(
            *, database: object, document_models: list[object]
        ) -> None:
            initialized["database"] = database
            initialized["models"] = document_models

        monkeypatch.setattr(connection, "AsyncMongoClient", make_client)
        monkeypatch.setattr(connection, "init_beanie", initialize_beanie)
        manager = DatabaseManager(
            Settings(_env_file=None, database_name="isolated_test_db")
        )

        await manager.connect()
        await manager.ping()

        assert client.admin.commands == ["ping", "ping"]
        assert client.database_name == "isolated_test_db"
        assert initialized["models"] == []

        await manager.close()

        assert client.closed is True

    asyncio.run(run_lifecycle())

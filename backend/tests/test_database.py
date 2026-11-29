"""Database lifecycle tests using an isolated MongoDB client."""

import asyncio
import traceback

from app.core.config import Settings
from app.database import connection
from app.database.connection import DatabaseManager
from app.core.exceptions import DatabaseConnectionError
from app.models import DOCUMENT_MODELS


def test_safe_error_detail_redacts_uri_and_secret_values() -> None:
    error = Exception(
        "could not connect to "
        "mongodb+srv://cluster.example/db?retryWrites=true "
        "password=synthetic-test-value"
    )

    detail = connection._safe_error_detail(error)

    assert detail == "Exception"
    assert "mongodb+srv://" not in detail
    assert "cluster.example" not in detail
    assert "synthetic-test-value" not in detail


def test_database_connection_errors_suppress_sensitive_driver_tracebacks(
    monkeypatch,
    caplog,
) -> None:
    sensitive_uri = "mongodb://private-user:very-secret@cluster.example:27017/db"

    def fail_client(uri: str, **kwargs: object) -> object:
        raise RuntimeError(
            f"connection failed for {uri} password=very-secret"
        )

    monkeypatch.setattr(connection, "AsyncMongoClient", fail_client)
    manager = DatabaseManager(
        Settings(_env_file=None, database_url=sensitive_uri)
    )

    with caplog.at_level("ERROR"):
        try:
            asyncio.run(manager.connect())
        except DatabaseConnectionError as exc:
            rendered_traceback = "".join(traceback.format_exception(exc))
            assert exc.__cause__ is None
            assert exc.__suppress_context__
            assert "RuntimeError" in str(exc)
            assert sensitive_uri not in str(exc)
        else:
            raise AssertionError("Expected a sanitized database connection error.")

    assert sensitive_uri not in caplog.text
    assert "very-secret" not in caplog.text
    assert "cluster.example" not in caplog.text
    assert "private-user" not in rendered_traceback
    assert "very-secret" not in rendered_traceback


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

        await manager.connect(client_options={"tls": True})
        await manager.ping()

        assert manager.client is client
        assert client.admin.commands == ["ping", "ping"]
        assert client.database_name == "isolated_test_db"
        assert initialized["models"] == DOCUMENT_MODELS
        assert initialized["options"]["tz_aware"] is True
        assert initialized["options"]["tls"] is True
        assert len(DOCUMENT_MODELS) == 46

        await manager.close()

        assert client.closed is True

    asyncio.run(run_lifecycle())


def test_database_manager_runs_staging_check_after_ping_before_beanie(
    monkeypatch,
) -> None:
    async def run_check() -> None:
        events: list[str] = []

        class OrderedAdmin:
            async def command(self, name: str) -> dict[str, int]:
                events.append(name)
                return {"ok": 1}

        class OrderedClient(FakeMongoClient):
            def __init__(self) -> None:
                super().__init__()
                self.admin = OrderedAdmin()

        client = OrderedClient()

        async def initialize_beanie(
            *, database: object, document_models: list[object]
        ) -> None:
            events.append("beanie")

        async def before_beanie(_: object) -> None:
            events.append("staging_authentication_check")

        monkeypatch.setattr(
            connection,
            "AsyncMongoClient",
            lambda *args, **kwargs: client,
        )
        monkeypatch.setattr(connection, "init_beanie", initialize_beanie)
        manager = DatabaseManager(Settings(_env_file=None))

        await manager.connect(before_beanie=before_beanie)

        assert events == ["ping", "staging_authentication_check", "beanie"]
        await manager.close()

    asyncio.run(run_check())


def test_database_manager_closes_client_when_pre_beanie_check_fails(
    monkeypatch,
    caplog,
) -> None:
    async def run_check() -> None:
        client = FakeMongoClient()
        initialized = False

        async def initialize_beanie(
            *, database: object, document_models: list[object]
        ) -> None:
            nonlocal initialized
            initialized = True

        async def fail_pre_beanie(_: object) -> None:
            raise RuntimeError("synthetic private diagnostic detail")

        monkeypatch.setattr(
            connection,
            "AsyncMongoClient",
            lambda *args, **kwargs: client,
        )
        monkeypatch.setattr(connection, "init_beanie", initialize_beanie)
        manager = DatabaseManager(Settings(_env_file=None))

        try:
            await manager.connect(before_beanie=fail_pre_beanie)
        except DatabaseConnectionError as exc:
            assert exc.__cause__ is None
            assert exc.__suppress_context__
            assert "synthetic private diagnostic detail" not in str(exc)
        else:
            raise AssertionError("Expected the pre-Beanie check to fail.")

        assert client.closed
        assert not initialized

    with caplog.at_level("ERROR"):
        asyncio.run(run_check())
    assert "synthetic private diagnostic detail" not in caplog.text

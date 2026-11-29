"""Unit tests for staging fixture ownership and transaction safeguards."""

import asyncio
import ipaddress
import logging
import subprocess
import sys
import traceback
from types import SimpleNamespace
from typing import Any

import pytest
from bson import ObjectId
from pymongo.common import _CaseInsensitiveDictionary
from pymongo.errors import DuplicateKeyError
from pymongo.uri_parser_shared import _handle_security_options, _validate_uri

from app.models import DOCUMENT_MODELS
from app.models.generation import GenerationAlternative, GenerationRun
from app.models.validation import ValidationScopeRevision
from tests import conftest
from tests import staging_config
from tests.staging_config import (
    INTEGRATION_ENABLE_ENV,
    STAGING_DATABASE_ENV,
    STAGING_DATABASE_PREFIX,
    STAGING_RUN_ID_ENV,
    STAGING_URI_ENV,
    StagingTestConfigurationError,
)


def test_pymongo_logging_is_suppressed_and_restored() -> None:
    loggers = [
        logging.getLogger(name)
        for name in conftest._PYMONGO_LOGGER_NAMES
    ]
    original_states = [logger.disabled for logger in loggers]
    expected_states = [index % 2 == 0 for index in range(len(loggers))]
    try:
        for logger, expected_state in zip(loggers, expected_states):
            logger.disabled = expected_state
        restore = conftest._suppress_pymongo_logging()
        assert all(logger.disabled for logger in loggers)
        restore()
        assert [logger.disabled for logger in loggers] == expected_states
    finally:
        for logger, was_disabled in zip(loggers, original_states):
            logger.disabled = was_disabled


def test_safe_command_listener_records_only_authorization_diagnostics(
    caplog,
) -> None:
    listener = conftest._SafeStagingCommandListener()
    event = SimpleNamespace(
        command_name="createIndexes",
        failure={
            "code": 13,
            "codeName": "Unauthorized",
            "errmsg": "private error text",
            "database": "private database",
            "hostname": "private host",
            "username": "private user",
        },
    )

    with caplog.at_level(logging.ERROR, logger="tests.conftest"):
        listener.failed(event)

    assert listener.failures == [
        conftest._CommandFailureRecord(
            command="createIndexes",
            phase="beanie_index_creation",
            code=13,
            code_name="Unauthorized",
            authentication_related=False,
            authorization_related=True,
        )
    ]
    assert "private" not in caplog.text
    assert "command=createIndexes" in caplog.text
    assert "code=13" in caplog.text
    assert "codeName=Unauthorized" in caplog.text
    assert "authorization_related=True" in caplog.text


def test_safe_command_listener_classifies_authentication_failure(caplog) -> None:
    listener = conftest._SafeStagingCommandListener()
    event = SimpleNamespace(
        command_name="saslStart",
        failure={"code": 18, "codeName": "AuthenticationFailed"},
    )

    with caplog.at_level(logging.ERROR, logger="tests.conftest"):
        listener.failed(event)

    assert listener.failures == [
        conftest._CommandFailureRecord(
            command="saslStart",
            phase="authentication",
            code=18,
            code_name="AuthenticationFailed",
            authentication_related=True,
            authorization_related=False,
        )
    ]


@pytest.mark.parametrize(
    ("command", "phase"),
    [
        ("ping", "initial_ping"),
        ("buildInfo", "beanie_build_info"),
        ("listCollections", "beanie_collection_discovery"),
        ("listIndexes", "beanie_index_inspection"),
        ("createIndexes", "beanie_index_creation"),
    ],
)
def test_safe_command_listener_covers_initialization_phases(
    command: str,
    phase: str,
) -> None:
    listener = conftest._SafeStagingCommandListener()
    listener.failed(
        SimpleNamespace(
            command_name=command,
            failure={"code": 2, "codeName": "BadValue"},
        )
    )

    assert len(listener.failures) == 1
    assert listener.failures[0].command == command
    assert listener.failures[0].phase == phase


def test_safe_command_listener_ignores_unknown_commands_and_sanitizes_names(
    caplog,
) -> None:
    listener = conftest._SafeStagingCommandListener()
    with caplog.at_level(logging.ERROR, logger="tests.conftest"):
        listener.failed(
            SimpleNamespace(
                command_name="privateCommand",
                failure={"code": 13, "codeName": "Unauthorized"},
            )
        )
        listener.failed(
            SimpleNamespace(
                command_name="buildInfo",
                failure={
                    "code": True,
                    "codeName": "Unauthorized-private-data",
                },
            )
        )

    assert listener.failures == [
        conftest._CommandFailureRecord(
            command="buildInfo",
            phase="beanie_build_info",
            code=None,
            code_name=None,
            authentication_related=False,
            authorization_related=False,
        )
    ]
    assert "privateCommand" not in caplog.text
    assert "Unauthorized-private-data" not in caplog.text
    assert "code=unavailable" in caplog.text
    assert "codeName=unavailable" in caplog.text


def test_build_info_atlas_error_logs_only_sanitized_message_category(
    caplog,
) -> None:
    listener = conftest._SafeStagingCommandListener()
    failure = {
        "code": 8000,
        "codeName": "AtlasError",
        "errmsg": (
            "Command not supported for user private-user with role "
            "private-role on database private-db at private-host.example; "
            "mongodb+srv://private-user:private-password@private-host.example"
        ),
        "command": {"buildInfo": 1},
        "username": "private-user",
        "roles": ["private-role"],
    }

    with caplog.at_level(logging.ERROR, logger="tests.conftest"):
        listener.failed(
            SimpleNamespace(command_name="buildInfo", failure=failure)
        )

    assert "Sanitized staging buildInfo error:" in caplog.text
    assert (
        "The server indicated a command restriction."
        in caplog.text
    )
    for sensitive_value in (
        "private-user",
        "private-role",
        "private-db",
        "private-host.example",
        "private-password",
        "mongodb+srv://",
        "buildInfo': 1",
    ):
        assert sensitive_value not in caplog.text


def test_build_info_message_is_not_logged_for_other_failures(caplog) -> None:
    listener = conftest._SafeStagingCommandListener()

    with caplog.at_level(logging.ERROR, logger="tests.conftest"):
        listener.failed(
            SimpleNamespace(
                command_name="buildInfo",
                failure={
                    "code": 2,
                    "codeName": "BadValue",
                    "errmsg": "private server message",
                },
            )
        )

    assert "Sanitized staging buildInfo error:" not in caplog.text
    assert "private server message" not in caplog.text


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (None, "Atlas returned an error; message unavailable."),
        (
            "not authenticated for user private-user",
            "The server indicated an authentication requirement.",
        ),
        (
            "SCRAM failure: bad auth : authentication failed for private-user",
            "The server indicated an authentication failure.",
        ),
        (
            "authentication failed for private-user",
            "The server indicated an authentication failure.",
        ),
        (
            "authentication required for private-user",
            "The server indicated an authentication requirement.",
        ),
        (
            "not authorized for role private-role",
            "The server indicated an authorization restriction.",
        ),
        (
            "version compatibility mismatch in private-db",
            "The server indicated a compatibility restriction.",
        ),
        (
            "unrecognized private diagnostic",
            "Atlas returned an unclassified error; details withheld.",
        ),
    ],
)
def test_build_info_error_sanitizer_returns_only_fixed_messages(
    message: Any,
    expected: str,
) -> None:
    sanitized = conftest._safe_build_info_error_message(message)
    assert sanitized == expected
    assert "private-user" not in sanitized
    assert "private-role" not in sanitized
    assert "private-db" not in sanitized


@pytest.mark.parametrize(
    ("authenticated_users", "expected"),
    [
        ([{"user": "private-user", "db": "private-db"}], True),
        ([], False),
    ],
)
def test_staging_authentication_diagnostic_logs_only_verified_state(
    authenticated_users: list[dict[str, str]],
    expected: bool,
    caplog,
) -> None:
    class FakeAdmin:
        def __init__(self) -> None:
            self.commands: list[dict[str, object]] = []

        async def command(
            self, command: dict[str, object]
        ) -> dict[str, object]:
            self.commands.append(command)
            return {
                "ok": 1,
                "authInfo": {"authenticatedUsers": authenticated_users},
            }

    class FakeClient:
        def __init__(self) -> None:
            self.admin = FakeAdmin()

    client = FakeClient()
    with caplog.at_level(logging.INFO, logger="tests.conftest"):
        if expected:
            asyncio.run(conftest._verify_staging_authentication(client))
        else:
            with pytest.raises(
                StagingTestConfigurationError,
                match="not authenticated",
            ):
                asyncio.run(conftest._verify_staging_authentication(client))

    assert client.admin.commands == [
        {"connectionStatus": 1, "showPrivileges": False}
    ]
    assert (
        f"staging_authentication_verified={expected}" in caplog.text
    )
    assert "private-user" not in caplog.text
    assert "private-db" not in caplog.text


class _FakeCollection:
    def __init__(
        self,
        *,
        persist_committed_transactions: bool = True,
        persist_aborted_transactions: bool = False,
        indexes: list[dict[str, Any]] | None = None,
    ) -> None:
        self.documents: dict[ObjectId, dict[str, Any]] = {}
        self.delete_many_filters: list[dict[str, Any]] = []
        self.delete_one_filters: list[dict[str, Any]] = []
        self.transaction_outcomes: list[str] = []
        self.indexes = (
            indexes
            if indexes is not None
            else [
                {
                    "name": "uq_validation_scope_key",
                    "key": {"scope_key": 1},
                    "unique": True,
                }
            ]
        )
        self.persist_committed_transactions = persist_committed_transactions
        self.persist_aborted_transactions = persist_aborted_transactions

    async def list_indexes(self) -> "_FakeIndexCursor":
        return _FakeIndexCursor(self.indexes)

    async def insert_one(self, document: dict[str, Any], session: Any = None) -> None:
        if session is None:
            scope_key = document.get("scope_key")
            if scope_key is not None and any(
                existing.get("scope_key") == scope_key
                for existing in self.documents.values()
            ):
                raise DuplicateKeyError("duplicate scope key")
            self.documents[document["_id"]] = dict(document)
        else:
            session.pending[document["_id"]] = dict(document)

    async def find_one(
        self,
        query: dict[str, Any],
        projection: dict[str, int] | None = None,
    ) -> dict[str, Any] | None:
        def matches(document: dict[str, Any], expression: dict[str, Any]) -> bool:
            if "$or" in expression:
                return any(
                    matches(document, clause)
                    for clause in expression["$or"]
                )
            for key, expected in expression.items():
                if key == "_id" and isinstance(expected, dict) and "$ne" in expected:
                    if document.get(key) == expected["$ne"]:
                        return False
                elif document.get(key) != expected:
                    return False
            return True

        for document in self.documents.values():
            if matches(document, query):
                return dict(document)
        return None

    async def delete_one(self, query: dict[str, Any]) -> SimpleNamespace:
        self.delete_one_filters.append(query)
        document = self.documents.get(query["_id"])
        if document is not None and document.get("scope_key") == query.get("scope_key"):
            if "staging_owner_token" in query and (
                document.get("staging_owner_token")
                != query["staging_owner_token"]
            ):
                return SimpleNamespace(deleted_count=0)
            del self.documents[query["_id"]]
            return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)

    async def delete_many(self, query: dict[str, Any]) -> None:
        self.delete_many_filters.append(query)
        requested_ids = set(query["_id"]["$in"])
        for document_id in requested_ids:
            document = self.documents.get(document_id)
            if document is not None and document.get(
                conftest._STAGING_OWNER_FIELD
            ) == query.get(conftest._STAGING_OWNER_FIELD):
                del self.documents[document_id]

    async def update_one(
        self,
        query: dict[str, Any],
        update: dict[str, Any],
    ) -> SimpleNamespace:
        for document in self.documents.values():
            if all(document.get(key) == value for key, value in query.items()):
                document.update(update.get("$set", {}))
                return SimpleNamespace(matched_count=1)
        return SimpleNamespace(matched_count=0)

    async def update_many(
        self,
        query: dict[str, Any],
        update: dict[str, Any],
    ) -> SimpleNamespace:
        matched_count = 0
        for document in self.documents.values():
            if all(document.get(key) == value for key, value in query.items()):
                document.update(update.get("$set", {}))
                matched_count += 1
        return SimpleNamespace(matched_count=matched_count)

    def commit(self, pending: dict[ObjectId, dict[str, Any]], aborted: bool) -> None:
        outcome = "abort" if aborted else "commit"
        self.transaction_outcomes.append(outcome)
        should_persist = (
            self.persist_aborted_transactions
            if aborted
            else self.persist_committed_transactions
        )
        if should_persist:
            self.documents.update(pending)


class _FakeIndexCursor:
    def __init__(self, indexes: list[dict[str, Any]]) -> None:
        self.indexes = indexes

    async def to_list(self, length: int | None = None) -> list[dict[str, Any]]:
        return self.indexes


class _FakeTransaction:
    def __init__(self, session: "_FakeSession") -> None:
        self.session = session

    async def __aenter__(self) -> None:
        self.session.pending = {}

    async def __aexit__(self, exception_type, exception, traceback) -> bool:
        self.session.collection.commit(
            self.session.pending,
            aborted=exception_type is not None,
        )
        return False


class _FakeSession:
    def __init__(self, collection: _FakeCollection) -> None:
        self.collection = collection
        self.pending: dict[ObjectId, dict[str, Any]] = {}

    async def __aenter__(self) -> "_FakeSession":
        return self

    async def __aexit__(self, exception_type, exception, traceback) -> bool:
        return False

    async def start_transaction(self) -> _FakeTransaction:
        return _FakeTransaction(self)


class _FakeClient:
    def __init__(self, collection: _FakeCollection) -> None:
        self.collection = collection

    def start_session(self) -> _FakeSession:
        return _FakeSession(self.collection)


class _FakeDatabase:
    def __init__(self, collections: dict[str, _FakeCollection] | None = None) -> None:
        self.collections = collections or {}

    def __getitem__(self, collection_name: str) -> _FakeCollection:
        return self.collections.setdefault(collection_name, _FakeCollection())


def test_cleanup_deletes_only_explicitly_owned_ids() -> None:
    collection_name = DOCUMENT_MODELS[0].Settings.name
    collection = _FakeCollection()
    existing_id = ObjectId()
    collection.documents[existing_id] = {"_id": existing_id, "owner": "other"}
    database = _FakeDatabase({collection_name: collection})
    loop = asyncio.new_event_loop()
    staging, cleanup = conftest._create_staging_api(
        database,
        loop,
        STAGING_DATABASE_PREFIX + "a" * 32,
    )

    try:
        created_id = staging.insert_document(collection_name, {"owner": "this-run"})
        assert created_id != existing_id
        assert staging.get_document(collection_name, created_id)["owner"] == "this-run"
        owner_token = collection.documents[created_id][
            conftest._STAGING_OWNER_FIELD
        ]
        untracked_id = ObjectId()
        collection.documents[untracked_id] = {"_id": untracked_id, "owner": "external"}

        loop.run_until_complete(cleanup())

        assert set(collection.documents) == {existing_id, untracked_id}
        assert collection.delete_many_filters == [
            {
                "_id": {"$in": [created_id]},
                conftest._STAGING_OWNER_FIELD: owner_token,
            }
        ]
    finally:
        loop.close()


def test_ambiguous_insert_acknowledgement_is_owned_and_cleaned_exactly() -> None:
    class _CommitThenTimeoutCollection(_FakeCollection):
        async def insert_one(
            self,
            document: dict[str, Any],
            session: Any = None,
        ) -> None:
            await super().insert_one(document, session=session)
            raise TimeoutError("synthetic acknowledgement timeout")

    collection_name = DOCUMENT_MODELS[0].Settings.name
    collection = _CommitThenTimeoutCollection()
    loop = asyncio.new_event_loop()
    staging, cleanup = conftest._create_staging_api(
        _FakeDatabase({collection_name: collection}),
        loop,
        STAGING_DATABASE_PREFIX + "c" * 32,
        owner_token="fixture-owner",
    )
    try:
        with pytest.raises(
            StagingTestConfigurationError,
            match="Staging document insert failed",
        ):
            staging.insert_document(collection_name, {"owner": "ambiguous"})
        inserted_id = next(iter(collection.documents))
        assert collection.documents[inserted_id][
            conftest._STAGING_OWNER_FIELD
        ] == "fixture-owner"

        loop.run_until_complete(cleanup())

        assert not collection.documents
        assert collection.delete_many_filters == [
            {
                "_id": {"$in": [inserted_id]},
                conftest._STAGING_OWNER_FIELD: "fixture-owner",
            }
        ]
    finally:
        loop.close()


def test_staging_api_exposes_no_raw_handles_or_ownership_registry() -> None:
    loop = asyncio.new_event_loop()
    staging, cleanup = conftest._create_staging_api(
        _FakeDatabase(),
        loop,
        STAGING_DATABASE_PREFIX + "f" * 32,
    )
    try:
        assert not hasattr(staging, "database")
        assert not hasattr(staging, "client")
        assert not hasattr(staging, "_owned_ids")
        assert callable(staging.insert_document)
        assert callable(staging.get_document)
        with pytest.raises(ValueError, match="assigns document IDs"):
            staging.insert_document(
                DOCUMENT_MODELS[0].Settings.name,
                {"_id": ObjectId()},
            )
        with pytest.raises(ValueError, match="reserves its ownership marker"):
            staging.insert_document(
                DOCUMENT_MODELS[0].Settings.name,
                {conftest._STAGING_OWNER_FIELD: "forged"},
            )
        with pytest.raises(ValueError, match="does not allow"):
            staging.run_off_day_adjustment_service("delete_all")
        with pytest.raises(
            StagingTestConfigurationError,
            match="service access is not configured",
        ):
            staging.run_off_day_adjustment_service("get_version")
    finally:
        loop.run_until_complete(cleanup())
        loop.close()


def test_staging_fixture_blocks_direct_beanie_model_access() -> None:
    model = DOCUMENT_MODELS[0]
    original = model.__dict__.get("get_settings", conftest._MISSING_ATTRIBUTE)
    restore = conftest._block_direct_beanie_model_access()
    try:
        with pytest.raises(
            StagingTestConfigurationError,
            match="use the mongo_staging fixture API",
        ):
            model.get_pymongo_collection()
    finally:
        restore()
    if original is conftest._MISSING_ATTRIBUTE:
        assert "get_settings" not in model.__dict__
    else:
        assert model.__dict__["get_settings"] is original


def test_temporary_beanie_access_restores_block_after_service_exception() -> None:
    controller = conftest._block_direct_beanie_model_access()
    try:
        with pytest.raises(RuntimeError, match="synthetic service failure"):
            with controller.temporarily_allow(DOCUMENT_MODELS):
                assert all(callable(model.get_settings) for model in DOCUMENT_MODELS)
                raise RuntimeError("synthetic service failure")

        for model in DOCUMENT_MODELS:
            with pytest.raises(
                StagingTestConfigurationError,
                match="use the mongo_staging fixture API",
            ):
                model.get_pymongo_collection()
    finally:
        controller.restore()


def test_tracked_generation_collection_enforces_owner_on_writes() -> None:
    class _TrackingCollection(_FakeCollection):
        def __init__(self) -> None:
            super().__init__()
            self.update_many_filters: list[dict[str, Any]] = []
            self.update_one_filters: list[dict[str, Any]] = []

        def find(self, query: dict[str, Any]) -> _FakeIndexCursor:
            return _FakeIndexCursor(
                [
                    dict(document)
                    for document in self.documents.values()
                    if all(document.get(key) == value for key, value in query.items())
                ]
            )

        @staticmethod
        def _matches(
            document: dict[str, Any],
            query: dict[str, Any],
        ) -> bool:
            return all(document.get(key) == value for key, value in query.items())

        async def update_many(
            self,
            query: dict[str, Any],
            update: dict[str, Any],
        ) -> SimpleNamespace:
            self.update_many_filters.append(query)
            matched = 0
            for document in self.documents.values():
                if self._matches(document, query):
                    document.update(update.get("$set", {}))
                    matched += 1
            return SimpleNamespace(matched_count=matched)

        async def update_one(
            self,
            query: dict[str, Any],
            update: dict[str, Any],
        ) -> SimpleNamespace:
            self.update_one_filters.append(query)
            for document in self.documents.values():
                if self._matches(document, query):
                    document.update(update.get("$set", {}))
                    return SimpleNamespace(matched_count=1)
            return SimpleNamespace(matched_count=0)

    collection = _TrackingCollection()
    owned_ids: dict[str, set[ObjectId]] = {}
    service_owned_ids: dict[str, set[ObjectId]] = {}
    owner_token = "fixture-owner"
    document_id = ObjectId()
    tracked = conftest._StagingOwnedCollection(
        collection,
        "generation_runs",
        owned_ids,
        service_owned_ids,
        owner_token,
        allow_writes=True,
        track_service_cleanup=True,
    )

    asyncio.run(
        tracked.insert_one(
            {"_id": document_id, "status": "succeeded"},
        )
    )
    external_id = ObjectId()
    collection.documents[external_id] = {
        "_id": external_id,
        "status": "stored",
        conftest._STAGING_OWNER_FIELD: "another-fixture",
    }

    assert collection.documents[document_id][
        conftest._STAGING_OWNER_FIELD
    ] == owner_token
    assert owned_ids["generation_runs"] == {document_id}
    assert service_owned_ids["generation_runs"] == {document_id}
    assert asyncio.run(
        tracked.find_one({"_id": document_id})
    )["status"] == "succeeded"
    assert asyncio.run(
        tracked.find({"status": "stored"}).to_list(length=None)
    ) == []
    assert asyncio.run(
        tracked.find({"status": "succeeded"}).to_list(length=None)
    ) == [
        {
            "_id": document_id,
            "status": "succeeded",
            conftest._STAGING_OWNER_FIELD: owner_token,
        }
    ]

    asyncio.run(
        tracked.update_many(
            {"status": "stored"},
            {"$set": {"status": "stored"}},
        )
    )
    asyncio.run(
        tracked.update_one(
            {"_id": document_id},
            {"$set": {"status": "selected"}},
        )
    )
    assert collection.update_many_filters == [
        {"status": "stored", conftest._STAGING_OWNER_FIELD: owner_token}
    ]
    assert collection.update_one_filters == [
        {"_id": document_id, conftest._STAGING_OWNER_FIELD: owner_token}
    ]
    assert collection.documents[document_id]["status"] == "selected"
    assert collection.documents[document_id][
        conftest._STAGING_OWNER_FIELD
    ] == owner_token
    assert collection.documents[external_id]["status"] == "stored"


@pytest.mark.parametrize(
    "operation",
    [
        "delete_one",
        "delete_many",
        "replace_one",
        "find_one_and_update",
        "find_one_and_replace",
        "find_one_and_delete",
        "aggregate",
        "aggregate_raw_batches",
        "bulk_write",
        "drop",
        "drop_index",
        "drop_indexes",
        "rename",
        "create_index",
        "create_indexes",
        "create_search_index",
        "create_search_indexes",
        "drop_search_index",
        "update_search_index",
        "map_reduce",
        "reindex",
    ],
)
def test_staging_owned_collection_blocks_untracked_write_operations(
    operation: str,
) -> None:
    tracked = conftest._StagingOwnedCollection(
        _FakeCollection(),
        "generation_runs",
        {},
        {},
        "fixture-owner",
    )

    with pytest.raises(
        StagingTestConfigurationError,
        match="collection write operation is not allowed",
    ):
        getattr(tracked, operation)


def test_staging_owned_collection_blocks_batch_insert_without_write_access() -> None:
    tracked = conftest._StagingOwnedCollection(
        _FakeCollection(),
        "timetable_entries",
        {},
        {},
        "fixture-owner",
    )

    with pytest.raises(
        StagingTestConfigurationError,
        match="Writes are not allowed",
    ):
        asyncio.run(
            tracked.insert_many([{"_id": ObjectId(), "entry_key": "entry"}])
        )


def test_staging_owned_collection_tracks_batch_insert_with_owner_token() -> None:
    class _BatchCollection(_FakeCollection):
        async def insert_many(
            self,
            documents: list[dict[str, Any]],
            *args: Any,
            **kwargs: Any,
        ) -> SimpleNamespace:
            for document in documents:
                self.documents[document["_id"]] = dict(document)
            return SimpleNamespace(
                inserted_ids=[document["_id"] for document in documents]
            )

    collection = _BatchCollection()
    owned_ids: dict[str, set[ObjectId]] = {}
    service_owned_ids: dict[str, set[ObjectId]] = {}
    owner_token = "fixture-owner"
    ids = [ObjectId(), ObjectId()]
    tracked = conftest._StagingOwnedCollection(
        collection,
        "timetable_entries",
        owned_ids,
        service_owned_ids,
        owner_token,
        allow_writes=True,
    )

    result = asyncio.run(
        tracked.insert_many(
            [
                {"_id": document_id, "entry_key": str(index)}
                for index, document_id in enumerate(ids)
            ]
        )
    )

    assert result.inserted_ids == ids
    assert owned_ids == {"timetable_entries": set(ids)}
    assert service_owned_ids == {}
    assert all(
        collection.documents[document_id][conftest._STAGING_OWNER_FIELD]
        == owner_token
        for document_id in ids
    )


@pytest.mark.parametrize(
    "documents",
    [
        [{"_id": ObjectId(), conftest._STAGING_OWNER_FIELD: "forged"}],
        [{"_id": "not-an-object-id"}],
        [{"_id": ObjectId()}, {"_id": ObjectId()}],
    ],
)
def test_staging_owned_collection_rejects_unsafe_batch_insert(documents) -> None:
    collection = _FakeCollection()
    tracked = conftest._StagingOwnedCollection(
        collection,
        "timetable_entries",
        {},
        {},
        "fixture-owner",
        allow_writes=True,
    )

    if len(documents) == 2:
        documents[1]["_id"] = documents[0]["_id"]
    with pytest.raises(StagingTestConfigurationError):
        asyncio.run(tracked.insert_many(documents))
    assert not collection.documents


@pytest.mark.parametrize(
    "update",
    [
        {"$set": {conftest._STAGING_OWNER_FIELD: "forged"}},
        {"$unset": {conftest._STAGING_OWNER_FIELD: ""}},
        {"$inc": {f"nested.{conftest._STAGING_OWNER_FIELD}": 1}},
        {"$rename": {"status": conftest._STAGING_OWNER_FIELD}},
        [{"$set": {"status": "selected"}}],
        {"status": "replacement"},
    ],
)
def test_staging_owned_collection_rejects_unsafe_updates(update: Any) -> None:
    collection = _FakeCollection()
    tracked = conftest._StagingOwnedCollection(
        collection,
        "generation_runs",
        {},
        {},
        "fixture-owner",
        allow_writes=True,
    )

    with pytest.raises(StagingTestConfigurationError):
        asyncio.run(
            tracked.update_one(
                {"_id": ObjectId()},
                update,
            )
        )

    assert not collection.documents


def test_staging_owned_collection_rejects_forged_owner_filter() -> None:
    collection = _FakeCollection()
    tracked = conftest._StagingOwnedCollection(
        collection,
        "generation_runs",
        {},
        {},
        "fixture-owner",
        allow_writes=True,
    )

    with pytest.raises(
        StagingTestConfigurationError,
        match="cannot supply or override",
    ):
        asyncio.run(
            tracked.update_many(
                {
                    "$or": [
                        {
                            conftest._STAGING_OWNER_FIELD: "forged",
                        }
                    ]
                },
                {"$set": {"status": "selected"}},
            )
        )


def test_staging_owned_collection_rejects_forged_owner_insert() -> None:
    collection = _FakeCollection()
    tracked = conftest._StagingOwnedCollection(
        collection,
        "generation_runs",
        {},
        {},
        "fixture-owner",
        allow_writes=True,
    )

    with pytest.raises(
        StagingTestConfigurationError,
        match="supply its reserved ownership marker",
    ):
        asyncio.run(
            tracked.insert_one(
                {
                    "_id": ObjectId(),
                    conftest._STAGING_OWNER_FIELD: "forged",
                }
            )
        )
    assert not collection.documents


def test_staging_owned_collection_rejects_upsert() -> None:
    collection = _FakeCollection()
    tracked = conftest._StagingOwnedCollection(
        collection,
        "generation_runs",
        {},
        {},
        "fixture-owner",
        allow_writes=True,
    )

    with pytest.raises(
        StagingTestConfigurationError,
        match="Upsert is not allowed",
    ):
        asyncio.run(
            tracked.update_one(
                {"status": "succeeded"},
                {"$set": {"status": "selected"}},
                upsert=True,
            )
        )
    assert not collection.documents


def test_staging_owned_collection_rejects_positional_upsert() -> None:
    tracked = conftest._StagingOwnedCollection(
        _FakeCollection(),
        "generation_runs",
        {},
        {},
        "fixture-owner",
        allow_writes=True,
    )

    with pytest.raises(
        StagingTestConfigurationError,
        match="Upsert is not allowed",
    ):
        asyncio.run(
            tracked.update_one(
                {"status": "succeeded"},
                {"$set": {"status": "selected"}},
                True,
            )
        )


def test_beanie_model_bindings_restore_prior_database_settings() -> None:
    model = DOCUMENT_MODELS[0]
    original = model.__dict__.get(
        "_document_settings",
        conftest._MISSING_ATTRIBUTE,
    )
    bindings = conftest._snapshot_beanie_model_bindings()
    replacement = object()
    setattr(model, "_document_settings", replacement)

    conftest._restore_beanie_model_bindings(bindings)

    if original is conftest._MISSING_ATTRIBUTE:
        assert "_document_settings" not in model.__dict__
    else:
        assert model.__dict__["_document_settings"] is original


def test_staging_api_suppresses_driver_error_details_and_chains() -> None:
    secret = "mongodb+srv://user:password@private-host.example.com"

    class _FailingCollection(_FakeCollection):
        async def insert_one(self, document: dict[str, Any], session: Any = None) -> None:
            raise RuntimeError(secret)

        async def find_one(
            self,
            query: dict[str, Any],
            projection: dict[str, int] | None = None,
        ) -> dict[str, Any] | None:
            raise RuntimeError(secret)

    collection_name = DOCUMENT_MODELS[0].Settings.name
    loop = asyncio.new_event_loop()
    staging, cleanup = conftest._create_staging_api(
        _FakeDatabase({collection_name: _FailingCollection()}),
        loop,
        STAGING_DATABASE_PREFIX + "b" * 32,
    )
    try:
        for operation in (
            lambda: staging.insert_document(collection_name, {"name": "probe"}),
            lambda: staging.get_document(collection_name, ObjectId()),
        ):
            with pytest.raises(StagingTestConfigurationError) as error:
                operation()
            rendered = "".join(
                traceback.format_exception(error.type, error.value, error.tb)
            )
            assert secret not in rendered
            assert error.value.__cause__ is None
            assert error.value.__suppress_context__
    finally:
        loop.run_until_complete(cleanup())
        loop.close()


def test_snapshot_difference_cleanup_is_not_present() -> None:
    assert not hasattr(conftest, "_snapshot_model_ids")
    assert not hasattr(conftest, "_cleanup_new_model_records")


def test_staging_mode_rejects_mixed_pytest_invocations(monkeypatch) -> None:
    monkeypatch.setenv(INTEGRATION_ENABLE_ENV, "1")

    class _IntegrationItem:
        def get_closest_marker(self, name: str) -> object | None:
            return object() if name == "mongodb_integration" else None

    config = SimpleNamespace(
        option=SimpleNamespace(markexpr=""),
    )
    with pytest.raises(pytest.UsageError, match="run only"):
        conftest.pytest_collection_modifyitems(config, [_IntegrationItem()])


def test_local_parallel_process_lock_rejects_same_database() -> None:
    database_name = STAGING_DATABASE_PREFIX + "d" * 32
    lock = conftest._acquire_database_lock(database_name)
    try:
        with pytest.raises(StagingTestConfigurationError, match="Another test process"):
            conftest._acquire_database_lock(database_name)
    finally:
        lock.release()


def test_database_lock_rejects_another_os_process() -> None:
    database_name = STAGING_DATABASE_PREFIX + "e" * 32
    lock = conftest._acquire_database_lock(database_name)
    script = (
        "from tests.conftest import _acquire_database_lock\n"
        "from tests.staging_config import StagingTestConfigurationError\n"
        "try:\n"
        "    _acquire_database_lock('"
        + database_name
        + "')\n"
        "except StagingTestConfigurationError:\n"
        "    raise SystemExit(0)\n"
        "raise SystemExit(1)\n"
    )
    try:
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            check=False,
            timeout=20,
        )
        assert result.returncode == 0, result.stderr.decode(errors="replace")
    finally:
        lock.release()


def test_distributed_lock_rejects_another_owner() -> None:
    collection_name = ValidationScopeRevision.Settings.name
    collection = _FakeCollection()
    database = _FakeDatabase({collection_name: collection})
    first_lock = asyncio.run(conftest._acquire_distributed_lock(database))

    with pytest.raises(
        StagingTestConfigurationError,
        match="lock could not be acquired",
    ):
        asyncio.run(conftest._acquire_distributed_lock(database))

    assert len(collection.documents) == 1
    asyncio.run(first_lock.release())
    assert not collection.documents


def test_ambiguous_distributed_lock_acknowledgement_recovers_ownership() -> None:
    class _CommitThenTimeoutCollection(_FakeCollection):
        async def insert_one(
            self,
            document: dict[str, Any],
            session: Any = None,
        ) -> None:
            await super().insert_one(document, session=session)
            raise TimeoutError("synthetic acknowledgement timeout")

    collection = _CommitThenTimeoutCollection()
    database = _FakeDatabase(
        {ValidationScopeRevision.Settings.name: collection}
    )

    lock = asyncio.run(conftest._acquire_distributed_lock(database))

    assert len(collection.documents) == 1
    asyncio.run(lock.release())
    assert not collection.documents


@pytest.mark.parametrize(
    "index",
    [
        {"name": "uq_validation_scope_key", "key": {"scope_key": 1}},
        {
            "name": "uq_validation_scope_key",
            "key": {"scope_key": 1},
            "unique": True,
            "partialFilterExpression": {"scope_key": {"$exists": True}},
        },
        {
            "name": "uq_validation_scope_key",
            "key": {"scope_key": 1},
            "unique": True,
            "expireAfterSeconds": 60,
        },
        {
            "name": "uq_validation_scope_key",
            "key": {"scope_key": 1},
            "unique": True,
            "sparse": True,
        },
        {
            "name": "uq_validation_scope_key",
            "key": {"scope_key": 1, "revision": 1},
            "unique": True,
        },
    ],
)
def test_distributed_lock_fails_closed_without_exact_unique_index(
    index: dict[str, Any],
) -> None:
    collection = _FakeCollection(indexes=[index])
    database = _FakeDatabase(
        {ValidationScopeRevision.Settings.name: collection}
    )

    with pytest.raises(
        StagingTestConfigurationError,
        match="exact unique validation scope index",
    ):
        asyncio.run(conftest._verify_distributed_lock_index(database))


def test_distributed_lock_requires_exact_unique_index_before_insert() -> None:
    collection = _FakeCollection(
        indexes=[
            {
                "name": "uq_validation_scope_key",
                "key": {"scope_key": 1},
                "unique": True,
            }
        ]
    )
    database = _FakeDatabase(
        {ValidationScopeRevision.Settings.name: collection}
    )

    lock = asyncio.run(conftest._acquire_distributed_lock(database))

    assert len(collection.documents) == 1
    asyncio.run(lock.release())


def test_distributed_lock_does_not_insert_when_unique_index_is_missing() -> None:
    collection = _FakeCollection(indexes=[])
    database = _FakeDatabase(
        {ValidationScopeRevision.Settings.name: collection}
    )

    with pytest.raises(
        StagingTestConfigurationError,
        match="exact unique validation scope index",
    ):
        asyncio.run(conftest._acquire_distributed_lock(database))

    assert not collection.documents


def test_staging_lock_scope_cannot_match_catalog_revision_scopes() -> None:
    from app.services.scope_keys import (
        catalog_collection_scope_key,
        catalog_entity_scope_key,
        faculty_availability_default_scope_key,
        faculty_availability_scope_key,
        room_allocation_scope_key,
        section_membership_scope_key,
        timetable_head_scope_key,
    )

    identifier = ObjectId()
    normal_scope_keys = {
        catalog_collection_scope_key("departments"),
        catalog_entity_scope_key("departments", identifier),
        faculty_availability_default_scope_key(),
        faculty_availability_scope_key(identifier, identifier),
        room_allocation_scope_key(identifier, identifier),
        section_membership_scope_key(identifier, identifier),
        timetable_head_scope_key(identifier),
    }

    assert conftest._DISTRIBUTED_LOCK_SCOPE_KEY not in normal_scope_keys


def test_distributed_lock_release_requires_exact_owner_token() -> None:
    collection_name = ValidationScopeRevision.Settings.name
    collection = _FakeCollection()
    database = _FakeDatabase({collection_name: collection})
    lock = asyncio.run(conftest._acquire_distributed_lock(database))
    lock_document = next(iter(collection.documents.values()))
    original_token = lock_document["staging_owner_token"]
    lock_document["staging_owner_token"] = "different-owner"

    with pytest.raises(
        StagingTestConfigurationError,
        match="ownership check failed",
    ):
        asyncio.run(lock.release())

    assert collection.delete_one_filters[-1]["staging_owner_token"] == original_token
    assert len(collection.documents) == 1


def test_existing_distributed_lock_requires_manual_recovery() -> None:
    collection = _FakeCollection()
    lock_id = ObjectId()
    collection.documents[lock_id] = {
        "_id": lock_id,
        "scope_key": conftest._DISTRIBUTED_LOCK_SCOPE_KEY,
    }
    database = _FakeDatabase(
        {ValidationScopeRevision.Settings.name: collection}
    )

    with pytest.raises(
        StagingTestConfigurationError,
        match="manual lock recovery procedure",
    ):
        asyncio.run(conftest._ensure_no_distributed_lock(database))

    assert not collection.delete_one_filters


def test_transaction_probe_commits_and_rolls_back_distinct_documents() -> None:
    collection = _FakeCollection()
    database = _FakeDatabase(
        {ValidationScopeRevision.Settings.name: collection}
    )

    asyncio.run(
        conftest._verify_transaction_support(_FakeClient(collection), database)
    )

    assert collection.transaction_outcomes == ["commit", "abort"]
    assert collection.delete_one_filters[0]["_id"] != collection.delete_one_filters[1]["_id"]
    assert not collection.documents


def test_transaction_probe_fails_when_commit_is_not_visible() -> None:
    collection = _FakeCollection(persist_committed_transactions=False)
    database = _FakeDatabase(
        {ValidationScopeRevision.Settings.name: collection}
    )

    with pytest.raises(
        StagingTestConfigurationError,
        match="transaction support could not be verified",
    ):
        asyncio.run(
            conftest._verify_transaction_support(_FakeClient(collection), database)
        )

    assert len(collection.delete_one_filters) == 1
    assert not collection.documents


def test_transaction_probe_fails_when_rollback_does_not_remove_document() -> None:
    collection = _FakeCollection(persist_aborted_transactions=True)
    database = _FakeDatabase(
        {ValidationScopeRevision.Settings.name: collection}
    )

    with pytest.raises(
        StagingTestConfigurationError,
        match="transaction rollback support could not be verified",
    ):
        asyncio.run(
            conftest._verify_transaction_support(_FakeClient(collection), database)
        )

    assert len(collection.delete_one_filters) == 2
    assert not collection.documents


def test_failed_fixture_setup_closes_client_and_releases_both_locks(
    monkeypatch,
) -> None:
    model = DOCUMENT_MODELS[0]
    original_model_settings = model.__dict__.get(
        "_document_settings",
        conftest._MISSING_ATTRIBUTE,
    )
    run_id = "1" * 32
    monkeypatch.setenv(INTEGRATION_ENABLE_ENV, "1")
    monkeypatch.setenv(STAGING_RUN_ID_ENV, run_id)
    monkeypatch.setenv(
        STAGING_DATABASE_ENV,
        f"{STAGING_DATABASE_PREFIX}{run_id}",
    )
    monkeypatch.setenv(STAGING_URI_ENV, "mongodb+srv://cluster.example.com")
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.setattr(
        staging_config,
        "_resolve_mongodb_endpoints",
        lambda scheme, hostnames, seed_ports: (
            {
                "node-a.cluster.example.com": {
                    ipaddress.ip_address("8.8.8.8")
                }
            },
            {"node-a.cluster.example.com": {27017}},
        ),
    )

    class FakeAdmin:
        async def command(self, name: Any) -> dict[str, Any]:
            if isinstance(name, dict) and "connectionStatus" in name:
                return {
                    "ok": 1,
                    "authInfo": {
                        "authenticatedUsers": [
                            {"user": "synthetic", "db": "synthetic"}
                        ]
                    },
                }
            return {"ok": 1}

    class FakeClient:
        admin = FakeAdmin()

        def get_database(self, name: str) -> _FakeDatabase:
            return _FakeDatabase()

    class FakeManager:
        def __init__(self, settings: Any) -> None:
            self.client = FakeClient()
            self.closed = False
            self.client_options: dict[str, Any] | None = None

        async def connect(
            self,
            *,
            client_options: dict[str, Any] | None = None,
            before_beanie: Any = None,
        ) -> None:
            self.client_options = client_options
            model._document_settings = object()
            if before_beanie is not None:
                await before_beanie(self.client)
            return None

        async def close(self) -> None:
            self.closed = True

    class FakeLock:
        def __init__(self) -> None:
            self.released = False

        def release(self) -> None:
            self.released = True

    class FakeDistributedLock:
        def __init__(self) -> None:
            self.released = False
            self._record_id = ObjectId()

        async def release(self) -> None:
            self.released = True

    manager = FakeManager(None)
    local_lock = FakeLock()
    distributed_lock = FakeDistributedLock()

    async def fail_transaction_probe(client: Any, database: Any) -> None:
        raise StagingTestConfigurationError("synthetic transaction failure")

    monkeypatch.setattr(conftest, "DatabaseManager", lambda settings: manager)
    monkeypatch.setattr(conftest, "_acquire_database_lock", lambda name: local_lock)
    monkeypatch.setattr(
        conftest,
        "_ensure_no_distributed_lock",
        lambda database: asyncio.sleep(0),
    )
    monkeypatch.setattr(
        conftest,
        "_verify_model_collections_empty",
        lambda database, allowed_lock_id=None: asyncio.sleep(0),
    )
    monkeypatch.setattr(
        conftest,
        "_acquire_distributed_lock",
        lambda database: asyncio.sleep(0, result=distributed_lock),
    )
    monkeypatch.setattr(
        conftest,
        "_verify_transaction_support",
        fail_transaction_probe,
    )

    fixture_generator = conftest.mongo_staging.__wrapped__()
    with pytest.raises(pytest.UsageError, match="transaction"):
        next(fixture_generator)

    assert manager.closed
    assert local_lock.released
    assert distributed_lock.released
    assert manager.client_options is not None
    assert manager.client_options["tls"] is True
    assert "tlsInsecure" not in manager.client_options
    assert manager.client_options["tlsAllowInvalidCertificates"] is False
    assert manager.client_options["tlsAllowInvalidHostnames"] is False
    assert callable(manager.client_options["srv_host_validator"])
    assert len(manager.client_options["event_listeners"]) == 1
    assert isinstance(
        manager.client_options["event_listeners"][0],
        conftest._SafeStagingCommandListener,
    )

    parsed_uri = _validate_uri(
        "mongodb+srv://staging.example.com",
        validate=True,
        warn=False,
        normalize=False,
    )
    merged_options = _CaseInsensitiveDictionary()
    merged_options.update(parsed_uri["options"])
    merged_options.update(manager.client_options)
    _handle_security_options(merged_options)

    if original_model_settings is conftest._MISSING_ATTRIBUTE:
        assert "_document_settings" not in model.__dict__
    else:
        assert model.__dict__["_document_settings"] is original_model_settings

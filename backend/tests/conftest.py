"""Opt-in fixtures for isolated MongoDB integration tests."""

import asyncio
from collections.abc import Awaitable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from decimal import Decimal
import hashlib
import logging
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any, Callable, Iterator
from uuid import UUID, uuid4

import pytest
from bson import ObjectId
from bson.decimal128 import Decimal128
from beanie import PydanticObjectId
from pymongo.monitoring import (
    CommandFailedEvent,
    CommandListener,
    CommandStartedEvent,
    CommandSucceededEvent,
)

from app.core.config import Settings
from app.database.connection import DatabaseManager
from app.models import DOCUMENT_MODELS
from app.models.generation import GenerationAlternative, GenerationRun
from app.models.imports import ConfirmedAllocationSnapshot
from app.models.timetable import (
    Timetable,
    TimetableAuditEvent,
    TimetableEntry,
    TimetableGenerationRun,
    TimetableVersion,
    TimetableVersionPolicySnapshot,
)
from app.models.validation import ValidationScopeRevision
from tests.staging_config import (
    INTEGRATION_ENABLE_ENV,
    StagingTestConfigurationError,
    create_staging_event_loop,
    ensure_single_worker,
    load_staging_mongo_settings,
    make_srv_host_validator,
)


_LOCAL_DATABASE_LOCKS: dict[str, threading.Lock] = {}
_LOCAL_DATABASE_LOCKS_GUARD = threading.Lock()
_DISTRIBUTED_LOCK_SCOPE_KEY = "__tto_mongodb_staging_lock__"
_DISTRIBUTED_LOCK_RECORD_ID = ObjectId("000000000000000000000001")
_STAGING_OWNER_FIELD = "_tto_staging_owner_token"
_MISSING_ATTRIBUTE = object()
_GENERATION_SERVICE_MODELS = (GenerationRun, GenerationAlternative)
_OFF_DAY_SERVICE_WRITE_MODELS = frozenset(
    {
        Timetable,
        TimetableGenerationRun,
        TimetableVersion,
        TimetableEntry,
        TimetableVersionPolicySnapshot,
        TimetableAuditEvent,
    }
)
_OFF_DAY_SERVICE_OPERATIONS = frozenset(
    {"adjust", "get_semesters", "get_version"}
)
_GENERATION_SERVICE_OPERATIONS = frozenset(
    {
        "persist_alternatives",
        "persist_generation_result",
        "get_run",
        "select_alternative",
    }
)
_BLOCKED_STAGING_COLLECTION_WRITES = frozenset(
    {
        "aggregate",
        "aggregate_raw_batches",
        "bulk_write",
        "create_index",
        "create_indexes",
        "create_search_index",
        "create_search_indexes",
        "delete_many",
        "delete_one",
        "drop",
        "drop_index",
        "drop_indexes",
        "drop_search_index",
        "find_one_and_delete",
        "find_one_and_replace",
        "find_one_and_update",
        "map_reduce",
        "reindex",
        "rename",
        "replace_one",
        "update_search_index",
        "with_options",
        "client",
        "database",
        "database_name",
    }
)
_COMMAND_PHASES = {
    "ping": "initial_ping",
    "buildInfo": "beanie_build_info",
    "listCollections": "beanie_collection_discovery",
    "listIndexes": "beanie_index_inspection",
    "createIndexes": "beanie_index_creation",
    "saslStart": "authentication",
    "saslContinue": "authentication",
}
_PYMONGO_LOGGER_NAMES = (
    "pymongo",
    "pymongo.client",
    "pymongo.command",
    "pymongo.connection",
    "pymongo.ocsp_support",
    "pymongo.serverSelection",
    "pymongo.topology",
)


@dataclass(frozen=True)
class _CommandFailureRecord:
    command: str
    phase: str
    code: int | None
    code_name: str | None
    authentication_related: bool
    authorization_related: bool


def _safe_build_info_error_message(message: Any) -> str:
    """Map server text to fixed categories without retaining dynamic values."""
    if not isinstance(message, str):
        return "Atlas returned an error; message unavailable."

    normalized = message.casefold()
    if "bad auth" in normalized or "authentication failed" in normalized:
        return "The server indicated an authentication failure."
    if any(
        phrase in normalized
        for phrase in (
            "not authenticated",
            "authentication required",
            "requires authentication",
        )
    ):
        return "The server indicated an authentication requirement."
    if any(
        phrase in normalized
        for phrase in (
            "not authorized",
            "unauthorized",
            "authorization",
            "privilege",
            "permission denied",
        )
    ):
        return "The server indicated an authorization restriction."
    if any(
        phrase in normalized
        for phrase in ("unsupported", "not supported", "not allowed")
    ):
        return "The server indicated a command restriction."
    if "compatibility" in normalized or "version" in normalized:
        return "The server indicated a compatibility restriction."
    return "Atlas returned an unclassified error; details withheld."


class _SafeStagingCommandListener(CommandListener):
    """Record only whitelisted command names and sanitized server error fields."""

    def __init__(self) -> None:
        self.failures: list[_CommandFailureRecord] = []

    def started(self, event: CommandStartedEvent) -> None:
        pass

    def succeeded(self, event: CommandSucceededEvent) -> None:
        pass

    def failed(self, event: CommandFailedEvent) -> None:
        phase = _COMMAND_PHASES.get(event.command_name)
        if phase is None:
            return

        failure = event.failure
        code_value = failure.get("code") if isinstance(failure, Mapping) else None
        code = code_value if type(code_value) is int else None
        raw_code_name = (
            failure.get("codeName") if isinstance(failure, Mapping) else None
        )
        code_name = (
            raw_code_name
            if isinstance(raw_code_name, str)
            and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", raw_code_name)
            else None
        )
        record = _CommandFailureRecord(
            command=event.command_name,
            phase=phase,
            code=code,
            code_name=code_name,
            authentication_related=(
                code in {11, 18}
                or code_name in {
                    "AuthenticationFailed",
                    "MechanismUnavailable",
                    "UserNotFound",
                }
            ),
            authorization_related=(
                code == 13 or code_name == "Unauthorized"
            ),
        )
        self.failures.append(record)
        logging.getLogger(__name__).error(
            "Staging MongoDB command failed: phase=%s command=%s code=%s "
            "codeName=%s authentication_related=%s authorization_related=%s",
            record.phase,
            record.command,
            record.code if record.code is not None else "unavailable",
            record.code_name or "unavailable",
            record.authentication_related,
            record.authorization_related,
        )
        if (
            event.command_name == "buildInfo"
            and code == 8000
            and code_name == "AtlasError"
        ):
            raw_message = (
                failure.get("errmsg")
                if isinstance(failure, Mapping)
                else None
            )
            logging.getLogger(__name__).error(
                "Sanitized staging buildInfo error: %s",
                _safe_build_info_error_message(raw_message),
            )


async def _verify_staging_authentication(client: Any) -> None:
    response = await client.admin.command(
        {"connectionStatus": 1, "showPrivileges": False}
    )
    auth_info = (
        response.get("authInfo") if isinstance(response, Mapping) else None
    )
    authenticated_users = (
        auth_info.get("authenticatedUsers")
        if isinstance(auth_info, Mapping)
        else None
    )
    verified = isinstance(authenticated_users, list) and bool(
        authenticated_users
    )
    logging.getLogger(__name__).info(
        "staging_authentication_verified=%s",
        verified,
    )
    if not verified:
        raise StagingTestConfigurationError(
            "The staging MongoDB client is not authenticated."
        )


def _suppress_pymongo_logging() -> Callable[[], None]:
    """Prevent driver telemetry from logging staging endpoint details."""
    logger_states = []
    for name in _PYMONGO_LOGGER_NAMES:
        logger = logging.getLogger(name)
        logger_states.append((logger, logger.disabled))
    for logger, _ in logger_states:
        logger.disabled = True

    def restore() -> None:
        for logger, was_disabled in logger_states:
            logger.disabled = was_disabled

    return restore


@dataclass(frozen=True)
class MongoStaging:
    database_name: str
    registered_model_count: int
    _insert_document_impl: Callable[[str, dict[str, Any]], ObjectId] = field(
        repr=False
    )
    _get_document_impl: Callable[[str, ObjectId], dict[str, Any] | None] = field(
        repr=False
    )
    _insert_model_document_impl: (
        Callable[[type, dict[str, Any], str], Any] | None
    ) = field(default=None, repr=False)
    _run_generation_service_impl: (
        Callable[[str, dict[str, Any]], Any] | None
    ) = field(default=None, repr=False)
    _run_off_day_service_impl: (
        Callable[[str, dict[str, Any]], Any] | None
    ) = field(default=None, repr=False)
    _cleanup_generation_records_impl: Callable[[], None] | None = field(
        default=None,
        repr=False,
    )
    _cleanup_owned_documents_impl: Callable[[], None] | None = field(
        default=None,
        repr=False,
    )

    def insert_document(
        self,
        collection_name: str,
        document: dict[str, Any],
    ) -> ObjectId:
        """Insert a registered-model test document and register its generated ID."""
        return self._insert_document_impl(collection_name, document)

    def insert_model_document(
        self,
        model: type,
        fields: dict[str, Any],
        *,
        builder: str = "model_validate",
    ) -> Any:
        """Validate, insert, and track a registered model through the fixture."""
        if self._insert_model_document_impl is None:
            raise StagingTestConfigurationError(
                "Validated model insertion is not available."
            )
        return self._insert_model_document_impl(model, fields, builder)

    def get_document(
        self,
        collection_name: str,
        document_id: ObjectId,
    ) -> dict[str, Any] | None:
        """Read one registered-model document by its exact ID."""
        return self._get_document_impl(collection_name, document_id)

    def run_generation_alternative_service(
        self,
        operation: str,
        **kwargs: Any,
    ) -> Any:
        """Invoke an allowlisted service operation with tracked Mongo writes."""
        if operation not in _GENERATION_SERVICE_OPERATIONS:
            raise ValueError("The staging fixture does not allow this service operation.")
        if self._run_generation_service_impl is None:
            raise StagingTestConfigurationError(
                "Generation persistence service access is not available."
            )
        return self._run_generation_service_impl(operation, kwargs)

    def run_off_day_adjustment_service(
        self,
        operation: str,
        **kwargs: Any,
    ) -> Any:
        """Run the production adjustment route/services with owned collection access."""
        if operation not in _OFF_DAY_SERVICE_OPERATIONS:
            raise ValueError("The staging fixture does not allow this service operation.")
        if self._run_off_day_service_impl is None:
            raise StagingTestConfigurationError(
                "Off-day adjustment service access is not available."
            )
        return self._run_off_day_service_impl(operation, kwargs)

    def cleanup_generation_alternative_records(self) -> None:
        """Remove only service-created generation records owned by this fixture."""
        if self._cleanup_generation_records_impl is None:
            raise StagingTestConfigurationError(
                "Generation persistence cleanup is not available."
            )
        self._cleanup_generation_records_impl()

    def cleanup_owned_documents(self) -> None:
        """Remove only documents created through this fixture's owned APIs."""
        if self._cleanup_owned_documents_impl is None:
            raise StagingTestConfigurationError(
                "Staging document cleanup is not available."
            )
        self._cleanup_owned_documents_impl()


class _AbortTransactionProbe(Exception):
    pass


def _reject_direct_beanie_access(
    cls: type,
    *args: Any,
    **kwargs: Any,
) -> None:
    raise StagingTestConfigurationError(
        "Direct Beanie model access is disabled during staging tests; "
        "use the mongo_staging fixture API."
    )


class _BeanieModelAccessController:
    def __init__(self) -> None:
        self._originals = {
            model: model.__dict__.get("get_settings", _MISSING_ATTRIBUTE)
            for model in DOCUMENT_MODELS
        }
        self._blocked: set[type] = set()
        try:
            for model in DOCUMENT_MODELS:
                self._block_model(model)
        except Exception:
            self.restore()
            raise StagingTestConfigurationError(
                "Direct Beanie model access could not be disabled safely."
            ) from None

    def _block_model(self, model: type) -> None:
        setattr(
            model,
            "get_settings",
            classmethod(_reject_direct_beanie_access),
        )
        self._blocked.add(model)

    def _restore_model(self, model: type) -> None:
        if model not in self._blocked:
            return
        original = self._originals[model]
        if original is _MISSING_ATTRIBUTE:
            delattr(model, "get_settings")
        else:
            setattr(model, "get_settings", original)
        self._blocked.discard(model)

    @contextmanager
    def temporarily_allow(
        self,
        models: tuple[type, ...],
    ) -> Iterator[None]:
        requested = tuple(dict.fromkeys(models))
        if (
            not requested
            or any(model not in self._originals for model in requested)
            or any(model not in self._blocked for model in requested)
        ):
            raise StagingTestConfigurationError(
                "Temporary Beanie access is restricted to blocked registered models."
            )

        enabled: list[type] = []
        try:
            for model in requested:
                self._restore_model(model)
                enabled.append(model)
            yield
        finally:
            restore_failed = False
            for model in reversed(enabled):
                try:
                    self._block_model(model)
                except Exception:
                    restore_failed = True
            if restore_failed:
                raise StagingTestConfigurationError(
                    "Temporary Beanie model access could not be blocked again."
                ) from None

    def restore(self) -> None:
        restore_failed = False
        for model in reversed(tuple(self._originals)):
            try:
                self._restore_model(model)
            except Exception:
                restore_failed = True
        if restore_failed:
            raise StagingTestConfigurationError(
                "Direct Beanie model access could not be restored safely."
            ) from None

    def __call__(self) -> None:
        self.restore()


def _block_direct_beanie_model_access() -> _BeanieModelAccessController:
    return _BeanieModelAccessController()


def _snapshot_beanie_model_bindings() -> dict[type, Any]:
    return {
        model: model.__dict__.get("_document_settings", _MISSING_ATTRIBUTE)
        for model in DOCUMENT_MODELS
    }


def _restore_beanie_model_bindings(bindings: dict[type, Any]) -> None:
    restore_failed = False
    for model, original in bindings.items():
        try:
            if original is _MISSING_ATTRIBUTE:
                if "_document_settings" in model.__dict__:
                    delattr(model, "_document_settings")
            else:
                setattr(model, "_document_settings", original)
        except Exception:
            restore_failed = True
    if restore_failed:
        raise StagingTestConfigurationError(
            "Beanie model database bindings could not be restored safely."
        ) from None


def pytest_collection_modifyitems(config, items) -> None:
    enabled = os.environ.get(INTEGRATION_ENABLE_ENV)
    integration_items = [
        item for item in items if item.get_closest_marker("mongodb_integration")
    ]
    if not integration_items:
        return
    if enabled is None or enabled == "0":
        skip = pytest.mark.skip(
            reason=f"Set {INTEGRATION_ENABLE_ENV}=1 to enable staging integration tests."
        )
        for item in integration_items:
            item.add_marker(skip)
        return
    if enabled != "1":
        raise pytest.UsageError(
            f"{INTEGRATION_ENABLE_ENV} must be unset, 0, or exactly 1."
        )
    if getattr(config.option, "markexpr", "").strip() != "mongodb_integration":
        raise pytest.UsageError(
            "When staging integration is enabled, run only "
            "-m mongodb_integration tests."
        )
    try:
        ensure_single_worker(os.environ)
        load_staging_mongo_settings(os.environ)
    except StagingTestConfigurationError as exc:
        raise pytest.UsageError(str(exc)) from None


async def _verify_model_collections_empty(
    database: Any,
    allowed_lock_id: ObjectId | None = None,
) -> None:
    for model in DOCUMENT_MODELS:
        collection = database[model.Settings.name]
        query = {}
        if (
            allowed_lock_id is not None
            and model.Settings.name == ValidationScopeRevision.Settings.name
        ):
            query = {"_id": {"$ne": allowed_lock_id}}
        if await collection.find_one(query, {"_id": 1}) is not None:
            raise StagingTestConfigurationError(
                "The staging database must be empty; refusing to run against existing records."
            )


async def _cleanup_owned_model_records(
    database: Any,
    owned_ids: dict[str, set[ObjectId]],
    owner_token: str,
) -> None:
    registered_collections = {model.Settings.name for model in DOCUMENT_MODELS}
    for collection_name, document_ids in owned_ids.items():
        if collection_name not in registered_collections:
            raise StagingTestConfigurationError(
                "Refusing cleanup for an unregistered model collection."
            )
        if not document_ids:
            continue
        collection = database[collection_name]
        await collection.delete_many(
            {
                "_id": {"$in": list(document_ids)},
                _STAGING_OWNER_FIELD: owner_token,
            }
        )


async def _insert_owned_document(
    database: Any,
    owned_ids: dict[str, set[ObjectId]],
    collection_name: str,
    document: dict[str, Any],
    owner_token: str,
) -> ObjectId:
    registered_collections = {model.Settings.name for model in DOCUMENT_MODELS}
    if collection_name not in registered_collections:
        raise ValueError("Only registered MVP model collections are supported.")
    if "_id" in document:
        raise ValueError("The staging fixture assigns document IDs.")
    if _STAGING_OWNER_FIELD in document:
        raise ValueError("The staging fixture reserves its ownership marker.")

    document_id = ObjectId()
    owned_document = dict(document)
    owned_document["_id"] = document_id
    owned_document[_STAGING_OWNER_FIELD] = owner_token
    owned_ids.setdefault(collection_name, set()).add(document_id)
    await database[collection_name].insert_one(owned_document)
    return document_id


async def _get_model_document(
    database: Any,
    collection_name: str,
    document_id: ObjectId,
) -> dict[str, Any] | None:
    registered_collections = {model.Settings.name for model in DOCUMENT_MODELS}
    if collection_name not in registered_collections:
        raise ValueError("Only registered MVP model collections are supported.")
    document = await database[collection_name].find_one({"_id": document_id})
    if document is not None:
        document.pop(_STAGING_OWNER_FIELD, None)
    return document


def _encode_staging_bson_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=timezone.utc)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Decimal):
        return Decimal128(value)
    if isinstance(value, Mapping):
        return {
            key: _encode_staging_bson_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_encode_staging_bson_value(item) for item in value]
    return value


class _StagingOwnedCollection:
    def __init__(
        self,
        collection: Any,
        collection_name: str,
        owned_ids: dict[str, set[ObjectId]],
        service_owned_ids: dict[str, set[ObjectId]],
        owner_token: str,
        *,
        allow_writes: bool = False,
        track_service_cleanup: bool = False,
    ) -> None:
        self._collection = collection
        self._collection_name = collection_name
        self._owned_ids = owned_ids
        self._service_owned_ids = service_owned_ids
        self._owner_token = owner_token
        self._allow_writes = allow_writes
        self._track_service_cleanup = track_service_cleanup

    def _require_write_access(self) -> None:
        if not self._allow_writes:
            raise StagingTestConfigurationError(
                "Writes are not allowed for this model during staging service access."
            )

    def __getattr__(self, name: str) -> Any:
        if name in _BLOCKED_STAGING_COLLECTION_WRITES:
            raise StagingTestConfigurationError(
                "This collection write operation is not allowed in staging service access."
            )
        return getattr(self._collection, name)

    async def insert_one(
        self,
        document: Mapping[str, Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        self._require_write_access()
        if not isinstance(document, Mapping):
            raise StagingTestConfigurationError(
                "The staging service attempted an unsupported document insert."
            )
        if _STAGING_OWNER_FIELD in document:
            raise StagingTestConfigurationError(
                "The staging service attempted to supply its reserved ownership marker."
            )
        document_id = document.get("_id")
        if not isinstance(document_id, ObjectId):
            raise StagingTestConfigurationError(
                "The staging service insert did not include a fixture-trackable ID."
            )

        owned_document = dict(document)
        owned_document[_STAGING_OWNER_FIELD] = self._owner_token
        self._track_inserted_ids((document_id,))
        return await self._collection.insert_one(
            owned_document,
            *args,
            **kwargs,
        )

    def _track_inserted_ids(self, document_ids: Sequence[ObjectId]) -> None:
        self._owned_ids.setdefault(self._collection_name, set()).update(
            document_ids
        )
        if self._track_service_cleanup:
            self._service_owned_ids.setdefault(
                self._collection_name,
                set(),
            ).update(document_ids)

    async def insert_many(
        self,
        documents: Sequence[Mapping[str, Any]],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        self._require_write_access()
        if not isinstance(documents, Sequence) or isinstance(
            documents, (str, bytes)
        ):
            raise StagingTestConfigurationError(
                "The staging service attempted an unsupported batch insert."
            )
        owned_documents: list[dict[str, Any]] = []
        document_ids: list[ObjectId] = []
        for document in documents:
            if not isinstance(document, Mapping):
                raise StagingTestConfigurationError(
                    "The staging service attempted an unsupported batch insert."
                )
            if _STAGING_OWNER_FIELD in document:
                raise StagingTestConfigurationError(
                    "The staging service attempted to supply its reserved ownership marker."
                )
            document_id = document.get("_id")
            if not isinstance(document_id, ObjectId):
                raise StagingTestConfigurationError(
                    "The staging service insert did not include a fixture-trackable ID."
                )
            document_ids.append(document_id)
            owned_document = dict(document)
            owned_document[_STAGING_OWNER_FIELD] = self._owner_token
            owned_documents.append(owned_document)
        if len(document_ids) != len(set(document_ids)):
            raise StagingTestConfigurationError(
                "The staging service attempted a batch insert with duplicate IDs."
            )
        self._track_inserted_ids(document_ids)
        return await self._collection.insert_many(
            owned_documents,
            *args,
            **kwargs,
        )

    @staticmethod
    def _contains_reserved_owner_path(value: Any) -> bool:
        if isinstance(value, Mapping):
            for key, nested in value.items():
                if isinstance(key, str) and _STAGING_OWNER_FIELD in key.split("."):
                    return True
                if _StagingOwnedCollection._contains_reserved_owner_path(nested):
                    return True
            return False
        if isinstance(value, (list, tuple)):
            return any(
                _StagingOwnedCollection._contains_reserved_owner_path(item)
                for item in value
            )
        return False

    def _owned_filter(self, query: Any) -> dict[str, Any]:
        if not isinstance(query, Mapping):
            raise StagingTestConfigurationError(
                "The staging service attempted an unsupported write filter."
            )
        if self._contains_reserved_owner_path(query):
            raise StagingTestConfigurationError(
                "The staging service cannot supply or override its ownership filter."
            )
        owned_query = dict(query)
        owned_query[_STAGING_OWNER_FIELD] = self._owner_token
        return owned_query

    async def find_one(
        self,
        query: Mapping[str, Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        return await self._collection.find_one(
            self._owned_filter(query),
            *args,
            **kwargs,
        )

    def find(
        self,
        query: Mapping[str, Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        return self._collection.find(
            self._owned_filter(query),
            *args,
            **kwargs,
        )

    def _validate_owned_update(self, update: Any) -> Mapping[str, Any]:
        if not isinstance(update, Mapping) or not update:
            raise StagingTestConfigurationError(
                "The staging service attempted an unsupported replacement update."
            )
        if any(not isinstance(operator, str) or not operator.startswith("$")
               for operator in update):
            raise StagingTestConfigurationError(
                "Replacement-style updates are not allowed in staging service access."
            )
        if self._contains_reserved_owner_path(update):
            raise StagingTestConfigurationError(
                "The staging service cannot modify or remove its ownership marker."
            )
        for operator, specification in update.items():
            if operator == "$rename" and isinstance(specification, Mapping):
                if any(
                    isinstance(target, str)
                    and _STAGING_OWNER_FIELD in target.split(".")
                    for target in specification.values()
                ):
                    raise StagingTestConfigurationError(
                        "The staging service cannot rename a field to its ownership marker."
                    )
        return update

    @staticmethod
    def _upsert_requested(args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> bool:
        return kwargs.get("upsert", False) is True or (
            bool(args) and args[0] is True
        )

    async def update_many(
        self,
        query: Mapping[str, Any],
        update: Any,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        self._require_write_access()
        if self._upsert_requested(args, kwargs):
            raise StagingTestConfigurationError(
                "Upsert is not allowed in staging service access."
            )
        return await self._collection.update_many(
            self._owned_filter(query),
            self._validate_owned_update(update),
            *args,
            **kwargs,
        )

    async def update_one(
        self,
        query: Mapping[str, Any],
        update: Any,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        self._require_write_access()
        if self._upsert_requested(args, kwargs):
            raise StagingTestConfigurationError(
                "Upsert is not allowed in staging service access."
            )
        return await self._collection.update_one(
            self._owned_filter(query),
            self._validate_owned_update(update),
            *args,
            **kwargs,
        )


@contextmanager
def _track_generation_service_writes(
    owned_ids: dict[str, set[ObjectId]],
    service_owned_ids: dict[str, set[ObjectId]],
    owner_token: str,
    *,
    models: Sequence[type] = _GENERATION_SERVICE_MODELS,
    writable_models: frozenset[type] = frozenset(_GENERATION_SERVICE_MODELS),
    service_cleanup_models: frozenset[type] = frozenset(
        _GENERATION_SERVICE_MODELS
    ),
) -> Iterator[None]:
    originals: list[tuple[type, Any]] = []
    try:
        for model in models:
            original = model.__dict__.get(
                "get_pymongo_collection",
                _MISSING_ATTRIBUTE,
            )
            collection_getter = model.get_pymongo_collection
            collection_name = model.Settings.name

            def tracked_getter(
                cls: type,
                getter: Callable[[], Any] = collection_getter,
                name: str = collection_name,
                write_access: bool = model in writable_models,
                track_cleanup: bool = model in service_cleanup_models,
            ) -> _StagingOwnedCollection:
                return _StagingOwnedCollection(
                    getter(),
                    name,
                    owned_ids,
                    service_owned_ids,
                    owner_token,
                    allow_writes=write_access,
                    track_service_cleanup=track_cleanup,
                )

            originals.append((model, original))
            setattr(
                model,
                "get_pymongo_collection",
                classmethod(tracked_getter),
            )
        yield
    finally:
        restore_failed = False
        for model, original in reversed(originals):
            try:
                if original is _MISSING_ATTRIBUTE:
                    delattr(model, "get_pymongo_collection")
                else:
                    setattr(model, "get_pymongo_collection", original)
            except Exception:
                restore_failed = True
        if restore_failed:
            raise StagingTestConfigurationError(
                "Tracked generation collection access could not be restored safely."
            ) from None


def _create_staging_api(
    database: Any,
    loop: asyncio.AbstractEventLoop,
    database_name: str,
    owner_token: str | None = None,
    *,
    database_manager: DatabaseManager | None = None,
    beanie_access: _BeanieModelAccessController | None = None,
) -> tuple[MongoStaging, Callable[[], Awaitable[None]]]:
    owned_ids: dict[str, set[ObjectId]] = {}
    service_owned_ids: dict[str, set[ObjectId]] = {}
    registered_collections = {model.Settings.name for model in DOCUMENT_MODELS}
    fixture_owner_token = owner_token or uuid4().hex

    def insert_document(collection_name: str, document: dict[str, Any]) -> ObjectId:
        if collection_name not in registered_collections:
            raise ValueError("Only registered MVP model collections are supported.")
        if "_id" in document:
            raise ValueError("The staging fixture assigns document IDs.")
        if _STAGING_OWNER_FIELD in document:
            raise ValueError("The staging fixture reserves its ownership marker.")
        try:
            return loop.run_until_complete(
                _insert_owned_document(
                    database,
                    owned_ids,
                    collection_name,
                    document,
                    fixture_owner_token,
                )
            )
        except Exception as exc:
            raise StagingTestConfigurationError(
                f"Staging document insert failed ({type(exc).__name__}); "
                "driver details are suppressed."
            ) from None

    def insert_model_document(
        model: type,
        fields: dict[str, Any],
        builder: str,
    ) -> Any:
        if model not in DOCUMENT_MODELS:
            raise ValueError("Only registered MVP document models are supported.")
        if beanie_access is None:
            raise StagingTestConfigurationError(
                "Validated model insertion is not configured."
            )
        if builder not in {"model_validate", "build_for_rows"}:
            raise ValueError("The staging fixture does not allow this model builder.")
        if builder == "build_for_rows" and model is not ConfirmedAllocationSnapshot:
            raise ValueError("The staging fixture does not allow this model builder.")
        if "id" in fields or "_id" in fields:
            raise ValueError("The staging fixture assigns document IDs.")
        if _StagingOwnedCollection._contains_reserved_owner_path(fields):
            raise ValueError("The staging fixture reserves its ownership marker.")
        with beanie_access.temporarily_allow((model,)):
            if builder == "build_for_rows":
                instance = model.build_for_rows(
                    id=PydanticObjectId(),
                    **fields,
                )
            else:
                instance = model.model_validate(fields)
            document = _encode_staging_bson_value(
                instance.model_dump(mode="python", by_alias=True)
            )
            document.pop("_id", None)
            document_id = insert_document(model.Settings.name, document)
            instance.id = PydanticObjectId(document_id)
            return instance

    def get_document(
        collection_name: str,
        document_id: ObjectId,
    ) -> dict[str, Any] | None:
        if collection_name not in registered_collections:
            raise ValueError("Only registered MVP model collections are supported.")
        try:
            return loop.run_until_complete(
                _get_model_document(database, collection_name, document_id)
            )
        except Exception as exc:
            raise StagingTestConfigurationError(
                f"Staging document read failed ({type(exc).__name__}); "
                "driver details are suppressed."
            ) from None

    async def cleanup() -> None:
        await _cleanup_owned_model_records(
            database,
            owned_ids,
            fixture_owner_token,
        )

    def cleanup_generation_records() -> None:
        loop.run_until_complete(
            _cleanup_owned_model_records(
                database,
                service_owned_ids,
                fixture_owner_token,
            )
        )

    def cleanup_all_owned_documents() -> None:
        loop.run_until_complete(
            _cleanup_owned_model_records(
                database,
                owned_ids,
                fixture_owner_token,
            )
        )

    def run_generation_service(
        operation: str,
        kwargs: dict[str, Any],
    ) -> Any:
        if database_manager is None or beanie_access is None:
            raise StagingTestConfigurationError(
                "Generation persistence service access is not configured."
            )
        from app.services.generation.alternative_persistence import (
            GenerationAlternativeService,
        )

        service = GenerationAlternativeService(database_manager)

        async def invoke() -> Any:
            if operation in (
                "persist_alternatives",
                "persist_generation_result",
                "get_run",
                "select_alternative",
            ):
                with beanie_access.temporarily_allow(
                    _GENERATION_SERVICE_MODELS
                ):
                    with _track_generation_service_writes(
                        owned_ids,
                        service_owned_ids,
                        fixture_owner_token,
                    ):
                        if operation == "persist_alternatives":
                            return await service.persist_alternatives(**kwargs)
                        if operation == "persist_generation_result":
                            return await service.persist_generation_result(
                                **kwargs
                            )
                        if operation == "get_run":
                            run_id = kwargs["run_id"]
                            if isinstance(run_id, str):
                                run_id = PydanticObjectId(run_id)
                            return await service.get_run(run_id=run_id)
                        alternative_id = kwargs["alternative_id"]
                        run_id = kwargs["run_id"]
                        if isinstance(run_id, str):
                            run_id = PydanticObjectId(run_id)
                        return await service.select_alternative(
                            run_id=run_id,
                            alternative_id=alternative_id,
                        )
            raise ValueError("The staging fixture does not allow this operation.")

        return loop.run_until_complete(invoke())

    def run_off_day_service(
        operation: str,
        kwargs: dict[str, Any],
    ) -> Any:
        if database_manager is None or beanie_access is None:
            raise StagingTestConfigurationError(
                "Off-day adjustment service access is not configured."
            )
        from app.api.routes.generation import adjust_off_days
        from app.services.generation.alternative_persistence import (
            GenerationAlternativeService,
        )
        from app.services.generation.off_day_adjustment import (
            OffDayAdjustmentService,
        )
        from app.services.generation.orchestrator import GenerationOrchestrator

        orchestrator = GenerationOrchestrator(database_manager)
        adjustment_service = OffDayAdjustmentService(
            database_manager,
            orchestrator,
        )
        alternative_service = GenerationAlternativeService(database_manager)

        async def invoke() -> Any:
            try:
                with beanie_access.temporarily_allow(DOCUMENT_MODELS):
                    with _track_generation_service_writes(
                        owned_ids,
                        service_owned_ids,
                        fixture_owner_token,
                        models=DOCUMENT_MODELS,
                        writable_models=frozenset(
                            set(_GENERATION_SERVICE_MODELS)
                            | set(_OFF_DAY_SERVICE_WRITE_MODELS)
                        ),
                        service_cleanup_models=frozenset(
                            _GENERATION_SERVICE_MODELS
                        ),
                    ):
                        if operation == "adjust":
                            return await adjust_off_days(
                                kwargs["payload"],
                                adjustment_service,
                                alternative_service,
                            )
                        if operation == "get_semesters":
                            return await adjustment_service.get_semesters(
                                **kwargs
                            )
                        if operation == "get_version":
                            version_id = kwargs["version_id"]
                            if isinstance(version_id, str):
                                version_id = PydanticObjectId(version_id)
                            return await adjustment_service.get_version(
                                version_id
                            )
                raise ValueError(
                    "The staging fixture does not allow this operation."
                )
            finally:
                await orchestrator.close()

        return loop.run_until_complete(invoke())

    api = MongoStaging(
        database_name=database_name,
        registered_model_count=len(DOCUMENT_MODELS),
        _insert_document_impl=insert_document,
        _insert_model_document_impl=insert_model_document,
        _get_document_impl=get_document,
        _run_generation_service_impl=run_generation_service,
        _run_off_day_service_impl=run_off_day_service,
        _cleanup_generation_records_impl=cleanup_generation_records,
        _cleanup_owned_documents_impl=cleanup_all_owned_documents,
    )
    return api, cleanup


async def _ensure_no_distributed_lock(database: Any) -> None:
    collection = database[ValidationScopeRevision.Settings.name]
    if await collection.find_one(
        {
            "$or": [
                {"scope_key": _DISTRIBUTED_LOCK_SCOPE_KEY},
                {"_id": _DISTRIBUTED_LOCK_RECORD_ID},
            ]
        }
    ) is not None:
        raise StagingTestConfigurationError(
            "A staging database lock already exists. Verify no staging test process "
            "is active, then follow the documented manual lock recovery procedure."
        )


async def _verify_distributed_lock_index(database: Any) -> None:
    collection = database[ValidationScopeRevision.Settings.name]
    try:
        cursor = await collection.list_indexes()
        indexes = await cursor.to_list(length=None)
    except Exception:
        raise StagingTestConfigurationError(
            "The staging database lock index could not be verified."
        ) from None
    for index in indexes:
        key = index.get("key")
        if (
            index.get("name") == "uq_validation_scope_key"
            and index.get("unique") is True
            and key is not None
            and list(key.items()) == [("scope_key", 1)]
            and "partialFilterExpression" not in index
            and index.get("sparse") is not True
            and "expireAfterSeconds" not in index
        ):
            return
    raise StagingTestConfigurationError(
        "The staging database requires the exact unique validation scope index."
    )


async def _acquire_distributed_lock(database: Any) -> "_DistributedDatabaseLock":
    collection = database[ValidationScopeRevision.Settings.name]
    await _verify_distributed_lock_index(database)
    record_id = _DISTRIBUTED_LOCK_RECORD_ID
    owner_token = uuid4().hex
    try:
        await collection.insert_one(
            {
                "_id": record_id,
                "scope_key": _DISTRIBUTED_LOCK_SCOPE_KEY,
                "revision": 0,
                "updated_at": datetime.now(timezone.utc),
                "fencing_token": 0,
                "staging_owner_token": owner_token,
            }
        )
    except Exception:
        try:
            inserted_lock = await collection.find_one(
                {
                    "_id": record_id,
                    "scope_key": _DISTRIBUTED_LOCK_SCOPE_KEY,
                    "staging_owner_token": owner_token,
                }
            )
        except Exception:
            inserted_lock = None
        if inserted_lock is None:
            raise StagingTestConfigurationError(
                "The staging database lock could not be acquired; another process may "
                "hold it or a prior run may require manual recovery."
            ) from None
    return _DistributedDatabaseLock(collection, record_id, owner_token)


@dataclass
class _DistributedDatabaseLock:
    _collection: Any = field(repr=False)
    _record_id: ObjectId = field(repr=False)
    _owner_token: str = field(repr=False)

    async def release(self) -> None:
        result = await self._collection.delete_one(
            {
                "_id": self._record_id,
                "scope_key": _DISTRIBUTED_LOCK_SCOPE_KEY,
                "staging_owner_token": self._owner_token,
            }
        )
        if result.deleted_count != 1:
            raise StagingTestConfigurationError(
                "The staging database lock ownership check failed; the lock was not released."
            )


async def _verify_transaction_support(client: Any, database: Any) -> None:
    collection = database[ValidationScopeRevision.Settings.name]
    commit_probe_id = ObjectId()
    commit_probe_key = f"mongodb_integration_commit_probe:{uuid4().hex}"
    commit_probe_filter = {"_id": commit_probe_id, "scope_key": commit_probe_key}
    try:
        async with client.start_session() as session:
            async with await session.start_transaction():
                await collection.insert_one(
                    {
                        "_id": commit_probe_id,
                        "scope_key": commit_probe_key,
                        "revision": 0,
                        "updated_at": datetime.now(timezone.utc),
                        "fencing_token": 0,
                    },
                    session=session,
                )
        if await collection.find_one(commit_probe_filter) is None:
            raise RuntimeError("The committed transaction probe was not visible.")
    except Exception:
        raise StagingTestConfigurationError(
            "MongoDB transaction support could not be verified."
        ) from None
    finally:
        try:
            await collection.delete_one(commit_probe_filter)
        except Exception:
            raise StagingTestConfigurationError(
                "The committed transaction probe could not be safely cleaned up."
            ) from None

    rollback_probe_id = ObjectId()
    rollback_probe_key = f"mongodb_integration_rollback_probe:{uuid4().hex}"
    rollback_probe_filter = {
        "_id": rollback_probe_id,
        "scope_key": rollback_probe_key,
    }
    try:
        async with client.start_session() as session:
            try:
                async with await session.start_transaction():
                    await collection.insert_one(
                        {
                            "_id": rollback_probe_id,
                            "scope_key": rollback_probe_key,
                            "revision": 0,
                            "updated_at": datetime.now(timezone.utc),
                            "fencing_token": 0,
                        },
                        session=session,
                    )
                    raise _AbortTransactionProbe
            except _AbortTransactionProbe:
                pass
        if await collection.find_one(rollback_probe_filter) is not None:
            raise RuntimeError("The aborted transaction probe remained visible.")
    except Exception:
        raise StagingTestConfigurationError(
            "MongoDB transaction rollback support could not be verified."
        ) from None
    finally:
        try:
            await collection.delete_one(rollback_probe_filter)
        except Exception:
            raise StagingTestConfigurationError(
                "The rolled-back transaction probe could not be safely cleaned up."
            ) from None


def _acquire_database_lock(database_name: str) -> "_StagingDatabaseLock":
    """Prevent local pytest processes from sharing a staging database."""
    digest = hashlib.sha256(database_name.encode("utf-8")).hexdigest()
    lock_path = Path(tempfile.gettempdir()) / f"tto-mongodb-staging-{digest}.lock"
    with _LOCAL_DATABASE_LOCKS_GUARD:
        local_lock = _LOCAL_DATABASE_LOCKS.setdefault(
            database_name,
            threading.Lock(),
        )
    if not local_lock.acquire(blocking=False):
        raise StagingTestConfigurationError(
            "Another test process is using this staging database."
        )

    handle = None
    try:
        handle = lock_path.open("a+b")
        if os.name == "nt":
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _StagingDatabaseLock(handle=handle, local_lock=local_lock)
    except OSError:
        if handle is not None:
            handle.close()
        local_lock.release()
        raise StagingTestConfigurationError(
            "Another test process is using this staging database."
        ) from None


@dataclass
class _StagingDatabaseLock:
    handle: Any = field(repr=False)
    local_lock: threading.Lock = field(repr=False)

    def release(self) -> None:
        try:
            if os.name == "nt":
                import msvcrt

                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        finally:
            self.handle.close()
            self.local_lock.release()


@pytest.fixture(scope="session")
def mongo_staging():
    """Connect only to a fresh, explicitly named staging database."""
    try:
        ensure_single_worker(os.environ)
        staging_settings = load_staging_mongo_settings(os.environ)
    except StagingTestConfigurationError as exc:
        raise pytest.UsageError(str(exc)) from None

    if len(DOCUMENT_MODELS) != 46:
        raise pytest.UsageError(
            "The staging fixture requires the approved 46-model MVP registry."
        )

    settings = Settings(
        _env_file=None,
        database_url=staging_settings.database_uri,
        database_name=staging_settings.database_name,
    )
    try:
        database_lock = _acquire_database_lock(staging_settings.database_name)
    except StagingTestConfigurationError as exc:
        raise pytest.UsageError(str(exc)) from None

    manager: DatabaseManager | None = None
    loop: asyncio.AbstractEventLoop | None = None
    staging: MongoStaging | None = None
    cleanup_owned: Callable[[], Awaitable[None]] | None = None
    distributed_lock: _DistributedDatabaseLock | None = None
    restore_beanie_access: Callable[[], None] | None = None
    restore_pymongo_logging: Callable[[], None] | None = None
    beanie_bindings = _snapshot_beanie_model_bindings()
    beanie_access_controller: _BeanieModelAccessController | None = None
    fixture_owner_token = uuid4().hex
    setup_complete = False

    try:
        restore_pymongo_logging = _suppress_pymongo_logging()
        manager = DatabaseManager(settings)
        loop = create_staging_event_loop(staging_settings)
        try:
            client_options: dict[str, Any] = {
                "tls": True,
                "tlsAllowInvalidCertificates": False,
                "tlsAllowInvalidHostnames": False,
                "event_listeners": [_SafeStagingCommandListener()],
            }
            if staging_settings.srv_hosts:
                client_options["srv_host_validator"] = make_srv_host_validator(
                    staging_settings
                )
            loop.run_until_complete(
                manager.connect(
                    client_options=client_options,
                    before_beanie=_verify_staging_authentication,
                )
            )
            client = manager.client
            loop.run_until_complete(client.admin.command("ping"))
            database = client.get_database(staging_settings.database_name)
            loop.run_until_complete(_ensure_no_distributed_lock(database))
            loop.run_until_complete(_verify_model_collections_empty(database))
            distributed_lock = loop.run_until_complete(
                _acquire_distributed_lock(database)
            )
            loop.run_until_complete(
                _verify_model_collections_empty(
                    database,
                    allowed_lock_id=distributed_lock._record_id,
                )
            )
            loop.run_until_complete(_verify_transaction_support(client, database))
            beanie_access_controller = _block_direct_beanie_model_access()
            restore_beanie_access = beanie_access_controller
            staging, cleanup_owned = _create_staging_api(
                database,
                loop,
                staging_settings.database_name,
                fixture_owner_token,
                database_manager=manager,
                beanie_access=beanie_access_controller,
            )
            setup_complete = True
        except StagingTestConfigurationError as exc:
            raise pytest.UsageError(str(exc)) from None
        except Exception:
            raise pytest.UsageError(
                "Staging database setup failed; connection details are suppressed."
            ) from None

        yield staging
    finally:
        beanie_access_restore_failed = False
        if restore_beanie_access is not None:
            try:
                restore_beanie_access()
            except Exception:
                beanie_access_restore_failed = True
        cleanup_failed = False
        if setup_complete and cleanup_owned is not None and loop is not None:
            try:
                loop.run_until_complete(cleanup_owned())
            except Exception:
                cleanup_failed = True
        distributed_lock_failed = False
        if distributed_lock is not None and loop is not None:
            try:
                loop.run_until_complete(distributed_lock.release())
            except Exception:
                distributed_lock_failed = True
        beanie_bindings_restore_failed = False
        try:
            _restore_beanie_model_bindings(beanie_bindings)
        except Exception:
            beanie_bindings_restore_failed = True
        close_failed = False
        if manager is not None and loop is not None:
            try:
                loop.run_until_complete(manager.close())
            except Exception:
                close_failed = True
        if loop is not None:
            loop.close()
        pymongo_logging_restore_failed = False
        if restore_pymongo_logging is not None:
            try:
                restore_pymongo_logging()
            except Exception:
                pymongo_logging_restore_failed = True
        lock_failed = False
        try:
            database_lock.release()
        except Exception:
            lock_failed = True
        if cleanup_failed:
            raise pytest.UsageError(
                "Staging test records could not be safely cleaned up."
            ) from None
        if close_failed:
            raise pytest.UsageError(
                "The staging MongoDB client could not be closed cleanly."
            ) from None
        if lock_failed:
            raise pytest.UsageError(
                "The staging database process lock could not be released."
            ) from None
        if distributed_lock_failed:
            raise pytest.UsageError(
                "The staging database distributed lock could not be released safely."
            ) from None
        if beanie_access_restore_failed:
            raise pytest.UsageError(
                "Direct Beanie model access could not be restored safely."
            ) from None
        if beanie_bindings_restore_failed:
            raise pytest.UsageError(
                "Beanie model database bindings could not be restored safely."
            ) from None
        if pymongo_logging_restore_failed:
            raise pytest.UsageError(
                "MongoDB driver logging could not be restored safely."
            ) from None

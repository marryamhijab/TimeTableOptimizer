"""Immutable validation runs, input snapshots, findings, and scope guards."""

from datetime import datetime
from enum import StrEnum

from beanie import PydanticObjectId
from pymongo import ASCENDING, DESCENDING, IndexModel
from pydantic import Field, model_validator

from app.models.base import MongoDocument, utc_now


class ValidationOperationType(StrEnum):
    GENERATION = "generation"
    MANUAL_PUBLISH = "manual_publish"
    RESTORATION = "restoration"
    IMPORT = "import"
    RESOLUTION = "resolution"


class ValidationRunStatus(StrEnum):
    RUNNING = "running"
    VALID = "valid"
    INVALID = "invalid"
    STALE = "stale"
    FAILED = "failed"


class ValidationRun(MongoDocument):
    operation_type: ValidationOperationType
    operation_id: PydanticObjectId
    status: ValidationRunStatus = ValidationRunStatus.RUNNING
    started_at: datetime = Field(default_factory=utc_now)
    baseline_set_hash: str = Field(min_length=1)
    current_policy_hash: str = Field(min_length=1)
    validator_version: str = Field(min_length=1)
    summary_counts: dict[str, int] | None = None
    finished_at: datetime | None = None

    @model_validator(mode="after")
    def validate_completion_time(self) -> "ValidationRun":
        if self.finished_at is not None and self.finished_at < self.started_at:
            raise ValueError("Validation finished_at cannot precede started_at.")
        return self

    class Settings:
        name = "validation_runs"
        indexes = [
            IndexModel(
                [("operation_type", ASCENDING), ("operation_id", ASCENDING)],
                name="ix_validation_operation",
            ),
            IndexModel(
                [("status", ASCENDING), ("started_at", DESCENDING)],
                name="ix_validation_status_started",
            ),
        ]


class ValidationInputType(StrEnum):
    SELECTED_TIMETABLE = "selected_timetable"
    INCLUDED_TIMETABLE = "included_timetable"
    ROOM_ALLOCATION = "room_allocation"
    FACULTY_AVAILABILITY = "faculty_availability"
    SCHEDULING_CONSTRAINT = "scheduling_constraint"
    RESOURCE_POLICY = "resource_policy"
    ACTIVE_MEMBERSHIP = "active_membership"
    TERM_POLICY = "term_policy"
    VALIDATOR_CONFIGURATION = "validator_configuration"


class ValidationRunInput(MongoDocument):
    validation_run_id: PydanticObjectId
    input_key: str = Field(min_length=1)
    input_type: ValidationInputType
    captured_at: datetime = Field(default_factory=utc_now)
    content_hash: str = Field(min_length=1)
    snapshot: dict[str, object]
    source_collection: str | None = None
    source_id: PydanticObjectId | None = None
    source_revision: int | None = Field(default=None, ge=0)

    class Settings:
        name = "validation_run_inputs"
        indexes = [
            IndexModel(
                [("validation_run_id", ASCENDING), ("input_key", ASCENDING)],
                unique=True,
                name="uq_validation_input_key",
            ),
            IndexModel(
                [
                    ("validation_run_id", ASCENDING),
                    ("input_type", ASCENDING),
                ],
                name="ix_validation_inputs_by_type",
            ),
            IndexModel(
                [
                    ("source_collection", ASCENDING),
                    ("source_id", ASCENDING),
                    ("source_revision", ASCENDING),
                ],
                partialFilterExpression={"source_id": {"$type": "objectId"}},
                name="ix_validation_input_source_revision",
            ),
        ]


class FindingClassification(StrEnum):
    RESOLVED = "resolved"
    REMAINING = "remaining"
    PRE_EXISTING = "pre_existing"
    NEWLY_INTRODUCED = "newly_introduced"
    STALE_INPUT = "stale_input"
    POLICY_CONFLICT = "policy_conflict"


class FindingSeverity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class ValidationFinding(MongoDocument):
    validation_run_id: PydanticObjectId
    classification: FindingClassification
    severity: FindingSeverity
    description: str = Field(min_length=1)
    conflict_id: PydanticObjectId | None = None
    resource_type: str | None = None
    resource_id: PydanticObjectId | None = None
    interval: dict[str, object] | None = None
    involved_entries: list[dict[str, object]] | None = None

    class Settings:
        name = "validation_findings"
        indexes = [
            IndexModel(
                [
                    ("validation_run_id", ASCENDING),
                    ("classification", ASCENDING),
                ],
                name="ix_findings_run_classification",
            ),
            IndexModel(
                [("conflict_id", ASCENDING)],
                partialFilterExpression={"conflict_id": {"$type": "objectId"}},
                name="ix_findings_conflict",
            ),
        ]


class ValidationScopeRevision(MongoDocument):
    """Revision/lock record; section membership keys include section and term."""

    scope_key: str = Field(min_length=1)
    revision: int = Field(default=0, ge=0)
    updated_at: datetime = Field(default_factory=utc_now)
    lock_owner: str | None = None
    lock_expires_at: datetime | None = None
    fencing_token: int = Field(default=0, ge=0)
    pending_operation_id: str | None = None

    @model_validator(mode="after")
    def validate_lock_state(self) -> "ValidationScopeRevision":
        if self.lock_owner is None and self.lock_expires_at is not None:
            raise ValueError("A lock expiry requires a lock owner.")
        if self.lock_owner is not None and self.lock_expires_at is None:
            raise ValueError("A lock owner requires a lock expiry.")
        return self

    class Settings:
        name = "validation_scope_revisions"
        indexes = [
            IndexModel(
                [("scope_key", ASCENDING)],
                unique=True,
                name="uq_validation_scope_key",
            ),
            IndexModel(
                [("lock_expires_at", ASCENDING)],
                partialFilterExpression={"lock_expires_at": {"$type": "date"}},
                name="ix_validation_expired_locks",
            ),
        ]

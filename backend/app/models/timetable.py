"""Timetable documents, immutable versions, edits, and audit history."""

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from beanie import PydanticObjectId
from pymongo import ASCENDING, DESCENDING, IndexModel
from pydantic import Field, field_validator, model_validator

from app.models.base import (
    ActorIdentity,
    MongoDocument,
    ScopeType,
    Weekday,
    system_actor,
    utc_now,
)


class TimetableOrigin(StrEnum):
    GENERATED = "generated"
    IMPORTED = "imported"
    MANUAL = "manual"


class TimetableStatus(StrEnum):
    DRAFT = "draft"
    ACTIVE = "active"
    INACTIVE = "inactive"
    ARCHIVED = "archived"


class VersionChangeType(StrEnum):
    GENERATED = "generated"
    MANUAL = "manual"
    CLASH_RESOLVED = "clash_resolved"
    IMPORTED = "imported"
    RESTORED = "restored"
    SMART_ADJUSTED = "smart_adjusted"


class Timetable(MongoDocument):
    timetable_code: str = Field(min_length=1)
    name: str = Field(min_length=1)
    origin_type: TimetableOrigin
    academic_term_id: PydanticObjectId
    scope_type: ScopeType
    scope_id: PydanticObjectId
    status: TimetableStatus = TimetableStatus.DRAFT
    version_counter: int = Field(default=0, ge=0)
    current_version_id: PydanticObjectId | None = None
    current_publication_batch_id: PydanticObjectId | None = None

    @model_validator(mode="after")
    def validate_initial_pointer(self) -> "Timetable":
        if self.version_counter == 0 and self.current_version_id is not None:
            raise ValueError("An unpublished timetable cannot have a current version.")
        return self

    class Settings:
        name = "timetables"
        indexes = [
            IndexModel(
                [("timetable_code", ASCENDING)],
                unique=True,
                name="uq_timetable_code",
            ),
            IndexModel(
                [
                    ("academic_term_id", ASCENDING),
                    ("scope_type", ASCENDING),
                    ("scope_id", ASCENDING),
                    ("status", ASCENDING),
                ],
                name="ix_timetable_term_scope_status",
            ),
            IndexModel(
                [("current_version_id", ASCENDING)],
                partialFilterExpression={"current_version_id": {"$type": "objectId"}},
                name="ix_timetable_current_version_cache",
            ),
        ]


class TimetableVersion(MongoDocument):
    timetable_id: PydanticObjectId
    version_number: int = Field(gt=0)
    change_type: VersionChangeType
    created_at: datetime = Field(default_factory=utc_now)
    created_by: ActorIdentity = Field(default_factory=system_actor)
    metadata_snapshot: dict[str, object] = Field(default_factory=dict)
    entry_count: int = Field(ge=0)
    snapshot_hash: str = Field(min_length=1)
    snapshot_schema_version: int = Field(ge=1)
    parent_version_id: PydanticObjectId | None = None
    source_version_id: PydanticObjectId | None = None
    restored_from_version_number: int | None = Field(default=None, gt=0)
    generation_run_id: PydanticObjectId | None = None
    import_id: PydanticObjectId | None = None
    resolution_plan_id: PydanticObjectId | None = None
    edit_session_id: PydanticObjectId | None = None
    validation_run_id: PydanticObjectId | None = None

    @model_validator(mode="after")
    def validate_restoration_metadata(self) -> "TimetableVersion":
        if self.change_type == VersionChangeType.RESTORED:
            if self.source_version_id is None or self.restored_from_version_number is None:
                raise ValueError(
                    "Restored versions require source_version_id and "
                    "restored_from_version_number."
                )
        return self

    class Settings:
        name = "timetable_versions"
        indexes = [
            IndexModel(
                [("timetable_id", ASCENDING), ("version_number", ASCENDING)],
                unique=True,
                name="uq_timetable_version_number",
            ),
            IndexModel(
                [("timetable_id", ASCENDING), ("created_at", DESCENDING)],
                name="ix_timetable_version_history",
            ),
            IndexModel(
                [("source_version_id", ASCENDING)],
                partialFilterExpression={"source_version_id": {"$type": "objectId"}},
                name="ix_version_source",
            ),
            IndexModel(
                [("parent_version_id", ASCENDING)],
                partialFilterExpression={"parent_version_id": {"$type": "objectId"}},
                name="ix_version_parent",
            ),
        ]


class TimetableEntry(MongoDocument):
    timetable_id: PydanticObjectId
    version_id: PydanticObjectId
    entry_key: UUID
    course_offering_id: PydanticObjectId
    section_id: PydanticObjectId
    component_code: str = Field(min_length=1)
    semester_number: int | None = Field(default=None, ge=1)
    meeting_index: int = Field(gt=0)
    day_of_week: Weekday
    start_minute: int = Field(ge=0, lt=1440)
    end_minute: int = Field(gt=0, le=1440)
    faculty_ids: list[PydanticObjectId] = Field(default_factory=list)
    room_id: PydanticObjectId | None = None
    other_resource_ids: list[PydanticObjectId] = Field(default_factory=list)
    delivery_mode: str | None = None
    resource_snapshots: list[dict[str, object]] = Field(default_factory=list)
    notes: str | None = None

    @field_validator("component_code", mode="before")
    @classmethod
    def normalize_component_code(cls, value: str) -> str:
        return value.strip().upper()

    @model_validator(mode="after")
    def validate_meeting_interval(self) -> "TimetableEntry":
        if self.start_minute >= self.end_minute:
            raise ValueError("A timetable entry must end after it starts.")
        return self

    class Settings:
        name = "timetable_entries"
        indexes = [
            IndexModel(
                [("version_id", ASCENDING), ("entry_key", ASCENDING)],
                unique=True,
                name="uq_version_entry_key",
            ),
            IndexModel(
                [
                    ("version_id", ASCENDING),
                    ("day_of_week", ASCENDING),
                    ("section_id", ASCENDING),
                    ("start_minute", ASCENDING),
                ],
                name="ix_entries_version_section_time",
            ),
            IndexModel(
                [
                    ("version_id", ASCENDING),
                    ("day_of_week", ASCENDING),
                    ("room_id", ASCENDING),
                    ("start_minute", ASCENDING),
                ],
                partialFilterExpression={"room_id": {"$type": "objectId"}},
                name="ix_entries_version_room_time",
            ),
            IndexModel(
                [
                    ("version_id", ASCENDING),
                    ("day_of_week", ASCENDING),
                    ("faculty_ids", ASCENDING),
                    ("start_minute", ASCENDING),
                ],
                name="ix_entries_version_faculty_time",
            ),
            IndexModel(
                [
                    ("version_id", ASCENDING),
                    ("other_resource_ids", ASCENDING),
                    ("day_of_week", ASCENDING),
                    ("start_minute", ASCENDING),
                ],
                name="ix_entries_version_other_resource_time",
            ),
            IndexModel(
                [
                    ("timetable_id", ASCENDING),
                    ("version_id", ASCENDING),
                    ("section_id", ASCENDING),
                ],
                name="ix_entries_timetable_version_section",
            ),
            IndexModel(
                [
                    ("section_id", ASCENDING),
                    ("version_id", ASCENDING),
                    ("timetable_id", ASCENDING),
                ],
                name="ix_entries_section_active_membership",
            ),
        ]


class TimetableVersionPolicySnapshot(MongoDocument):
    version_id: PydanticObjectId
    input_key: str = Field(min_length=1)
    input_type: str = Field(min_length=1)
    snapshot: dict[str, object]
    snapshot_hash: str = Field(min_length=1)
    source_id: PydanticObjectId | None = None
    source_revision: int | None = Field(default=None, ge=0)
    source_collection: str | None = None

    class Settings:
        name = "timetable_version_policy_snapshots"
        indexes = [
            IndexModel(
                [("version_id", ASCENDING), ("input_key", ASCENDING)],
                unique=True,
                name="uq_version_policy_input",
            ),
            IndexModel(
                [("source_collection", ASCENDING), ("source_id", ASCENDING)],
                partialFilterExpression={"source_id": {"$type": "objectId"}},
                name="ix_version_policy_source",
            ),
        ]


class GenerationRunStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class TimetableGenerationRun(MongoDocument):
    timetable_id: PydanticObjectId
    status: GenerationRunStatus
    created_at: datetime = Field(default_factory=utc_now)
    created_by: ActorIdentity = Field(default_factory=system_actor)
    output_version_id: PydanticObjectId | None = None
    failure_summary: str | None = None

    class Settings:
        name = "timetable_generation_runs"
        indexes = [
            IndexModel(
                [("timetable_id", ASCENDING), ("created_at", DESCENDING)],
                name="ix_generation_runs_timetable_created",
            ),
            IndexModel([("status", ASCENDING)], name="ix_generation_runs_status"),
        ]


class EditSessionStatus(StrEnum):
    OPEN = "open"
    SAVED = "saved"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class EditOperation(StrEnum):
    UPSERT = "upsert"
    DELETE = "delete"


class TimetableEditSession(MongoDocument):
    timetable_id: PydanticObjectId
    base_version_id: PydanticObjectId
    status: EditSessionStatus = EditSessionStatus.OPEN
    created_by: ActorIdentity = Field(default_factory=system_actor)
    created_at: datetime = Field(default_factory=utc_now)
    saved_version_id: PydanticObjectId | None = None
    updated_at: datetime | None = None
    expires_at: datetime | None = None

    class Settings:
        name = "timetable_edit_sessions"
        indexes = [
            IndexModel(
                [("timetable_id", ASCENDING), ("status", ASCENDING)],
                name="ix_edit_sessions_timetable_status",
            ),
            IndexModel(
                [("expires_at", ASCENDING)],
                partialFilterExpression={"expires_at": {"$type": "date"}},
                name="ix_edit_session_expiration",
            ),
        ]


class TimetableEditChange(MongoDocument):
    edit_session_id: PydanticObjectId
    entry_key: UUID
    operation: EditOperation
    patch: dict[str, object] = Field(default_factory=dict)
    source_entry_id: PydanticObjectId | None = None

    class Settings:
        name = "timetable_edit_changes"
        indexes = [
            IndexModel(
                [("edit_session_id", ASCENDING), ("entry_key", ASCENDING)],
                unique=True,
                name="uq_edit_session_entry_key",
            )
        ]


class AuditEventType(StrEnum):
    VERSION_PUBLISHED = "version_published"
    VERSION_RESTORED = "version_restored"
    EDIT_SAVED = "edit_saved"
    IMPORT_COMPLETED = "import_completed"
    RESOLUTION_APPLIED = "resolution_applied"
    PUBLICATION_RECOVERED = "publication_recovered"
    SMART_ADJUSTMENT_CREATED = "smart_adjustment_created"


class TimetableAuditEvent(MongoDocument):
    timetable_id: PydanticObjectId
    event_type: AuditEventType
    occurred_at: datetime = Field(default_factory=utc_now)
    actor: ActorIdentity = Field(default_factory=system_actor)
    operation_id: str = Field(min_length=1)
    previous_version_id: PydanticObjectId | None = None
    new_version_id: PydanticObjectId | None = None
    source_version_id: PydanticObjectId | None = None
    generation_run_id: PydanticObjectId | None = None
    import_id: PydanticObjectId | None = None
    edit_session_id: PydanticObjectId | None = None
    resolution_session_id: PydanticObjectId | None = None
    resolution_plan_id: PydanticObjectId | None = None
    restoration_attempt_id: PydanticObjectId | None = None
    publication_batch_id: PydanticObjectId | None = None
    summary: str | None = None
    change_digest: str | None = None

    class Settings:
        name = "timetable_audit_events"
        indexes = [
            IndexModel(
                [("timetable_id", ASCENDING), ("occurred_at", DESCENDING)],
                name="ix_audit_timetable_time",
            ),
            IndexModel(
                [("operation_id", ASCENDING)],
                name="ix_audit_operation_id",
            ),
            IndexModel(
                [
                    ("actor.actor_type", ASCENDING),
                    ("actor.actor_id", ASCENDING),
                    ("occurred_at", DESCENDING),
                ],
                name="ix_audit_actor_time",
            ),
        ]


class RestorationAttemptStatus(StrEnum):
    PENDING = "pending"
    VALIDATING = "validating"
    PUBLISHED = "published"
    REJECTED = "rejected"
    FAILED = "failed"


class VersionRestorationAttempt(MongoDocument):
    timetable_id: PydanticObjectId
    source_version_id: PydanticObjectId
    source_version_number: int = Field(gt=0)
    expected_current_version_id: PydanticObjectId | None
    status: RestorationAttemptStatus
    created_by: ActorIdentity = Field(default_factory=system_actor)
    created_at: datetime = Field(default_factory=utc_now)
    validation_run_id: PydanticObjectId | None = None
    published_version_id: PydanticObjectId | None = None
    failure_reasons: list[dict[str, object]] = Field(default_factory=list)
    finished_at: datetime | None = None

    class Settings:
        name = "version_restoration_attempts"
        indexes = [
            IndexModel(
                [("timetable_id", ASCENDING), ("created_at", DESCENDING)],
                name="ix_restoration_attempts_history",
            ),
            IndexModel(
                [("source_version_id", ASCENDING)],
                name="ix_restoration_attempts_source",
            ),
        ]

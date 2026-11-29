"""Multi-timetable conflict detection and coordinated resolution documents."""

from datetime import datetime
from enum import StrEnum

from beanie import PydanticObjectId
from pymongo import ASCENDING, DESCENDING, IndexModel
from pydantic import Field, model_validator

from app.models.base import (
    ActorIdentity,
    MongoDocument,
    Weekday,
    system_actor,
    utc_now,
)


class ResolutionSessionStatus(StrEnum):
    OPEN = "open"
    VALIDATING = "validating"
    APPROVED = "approved"
    APPLIED = "applied"
    FAILED = "failed"
    CANCELLED = "cancelled"


class InclusionType(StrEnum):
    EXPLICIT = "explicit"
    AUTOMATIC = "automatic"


class ResolutionSession(MongoDocument):
    status: ResolutionSessionStatus = ResolutionSessionStatus.OPEN
    created_at: datetime = Field(default_factory=utc_now)
    created_by: ActorIdentity = Field(default_factory=system_actor)
    name: str | None = None
    failure_summary: str | None = None

    class Settings:
        name = "resolution_sessions"
        indexes = [
            IndexModel(
                [("status", ASCENDING), ("created_at", DESCENDING)],
                name="ix_resolution_sessions_status_created",
            )
        ]


class ResolutionSessionTimetable(MongoDocument):
    session_id: PydanticObjectId
    timetable_id: PydanticObjectId
    baseline_version_id: PydanticObjectId
    academic_term_id: PydanticObjectId
    inclusion_type: InclusionType
    inclusion_reason: str | None = None
    modifiable: bool = False

    class Settings:
        name = "resolution_session_timetables"
        indexes = [
            IndexModel(
                [("session_id", ASCENDING), ("timetable_id", ASCENDING)],
                unique=True,
                name="uq_resolution_session_timetable",
            ),
            IndexModel(
                [
                    ("timetable_id", ASCENDING),
                    ("baseline_version_id", ASCENDING),
                ],
                name="ix_resolution_participant_baseline",
            ),
            IndexModel(
                [
                    ("academic_term_id", ASCENDING),
                    ("inclusion_type", ASCENDING),
                ],
                name="ix_resolution_participant_inclusion",
            ),
        ]


class ConflictType(StrEnum):
    SECTION = "section"
    FACULTY = "faculty"
    ROOM = "room"
    RESOURCE = "resource"
    POLICY = "policy"


class ConflictStatus(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"
    REMAINING = "remaining"


class ResolutionConflict(MongoDocument):
    session_id: PydanticObjectId
    conflict_key: str = Field(min_length=1)
    conflict_type: ConflictType
    resource_type: str = Field(min_length=1)
    resource_id: PydanticObjectId
    status: ConflictStatus = ConflictStatus.OPEN
    day_of_week: Weekday | None = None
    start_minute: int | None = Field(default=None, ge=0, lt=1440)
    end_minute: int | None = Field(default=None, gt=0, le=1440)
    severity: str | None = None
    description: str | None = None

    @model_validator(mode="after")
    def validate_conflict_interval(self) -> "ResolutionConflict":
        if (self.start_minute is None) != (self.end_minute is None):
            raise ValueError("Both conflict interval endpoints must be provided.")
        if (
            self.start_minute is not None
            and self.end_minute is not None
            and self.start_minute >= self.end_minute
        ):
            raise ValueError("A conflict interval must end after it starts.")
        return self

    class Settings:
        name = "resolution_conflicts"
        indexes = [
            IndexModel(
                [("session_id", ASCENDING), ("conflict_key", ASCENDING)],
                unique=True,
                name="uq_resolution_conflict_key",
            ),
            IndexModel(
                [
                    ("session_id", ASCENDING),
                    ("resource_type", ASCENDING),
                    ("resource_id", ASCENDING),
                ],
                name="ix_resolution_conflict_resource",
            ),
        ]


class ResolutionConflictEntry(MongoDocument):
    conflict_id: PydanticObjectId
    session_id: PydanticObjectId
    timetable_id: PydanticObjectId
    version_id: PydanticObjectId
    entry_id: PydanticObjectId

    class Settings:
        name = "resolution_conflict_entries"
        indexes = [
            IndexModel(
                [
                    ("conflict_id", ASCENDING),
                    ("entry_id", ASCENDING),
                ],
                unique=True,
                name="uq_resolution_conflict_entry",
            ),
            IndexModel(
                [
                    ("session_id", ASCENDING),
                    ("timetable_id", ASCENDING),
                    ("version_id", ASCENDING),
                ],
                name="ix_resolution_conflict_entries_version",
            ),
        ]


class ResolutionOptionStatus(StrEnum):
    PROPOSED = "proposed"
    SELECTED = "selected"
    REJECTED = "rejected"


class ResolutionOption(MongoDocument):
    session_id: PydanticObjectId
    timetable_id: PydanticObjectId
    baseline_version_id: PydanticObjectId
    option_number: int = Field(gt=0)
    status: ResolutionOptionStatus = ResolutionOptionStatus.PROPOSED
    score: float | None = None
    explanation: str | None = None
    created_at: datetime = Field(default_factory=utc_now)

    class Settings:
        name = "resolution_options"
        indexes = [
            IndexModel(
                [
                    ("session_id", ASCENDING),
                    ("timetable_id", ASCENDING),
                    ("option_number", ASCENDING),
                ],
                unique=True,
                name="uq_resolution_option_number",
            ),
            IndexModel(
                [("session_id", ASCENDING), ("timetable_id", ASCENDING)],
                name="ix_resolution_options_by_timetable",
            ),
        ]


class ResolutionOptionConflict(MongoDocument):
    option_id: PydanticObjectId
    conflict_id: PydanticObjectId

    class Settings:
        name = "resolution_option_conflicts"
        indexes = [
            IndexModel(
                [("option_id", ASCENDING), ("conflict_id", ASCENDING)],
                unique=True,
                name="uq_resolution_option_conflict",
            ),
            IndexModel(
                [("conflict_id", ASCENDING)],
                name="ix_resolution_options_for_conflict",
            ),
        ]


class ChangeOperation(StrEnum):
    UPSERT = "upsert"
    DELETE = "delete"


class ResolutionOptionChange(MongoDocument):
    option_id: PydanticObjectId
    source_entry_id: PydanticObjectId
    operation: ChangeOperation
    new_day_of_week: Weekday | None = None
    new_start_minute: int | None = Field(default=None, ge=0, lt=1440)
    new_end_minute: int | None = Field(default=None, gt=0, le=1440)
    new_room_id: PydanticObjectId | None = None
    new_faculty_ids: list[PydanticObjectId] | None = None
    new_resource_ids: list[PydanticObjectId] | None = None

    @model_validator(mode="after")
    def validate_change(self) -> "ResolutionOptionChange":
        if (self.new_start_minute is None) != (self.new_end_minute is None):
            raise ValueError("Both proposed interval endpoints must be provided.")
        if (
            self.new_start_minute is not None
            and self.new_end_minute is not None
            and self.new_start_minute >= self.new_end_minute
        ):
            raise ValueError("A proposed interval must end after it starts.")
        if self.operation == ChangeOperation.DELETE and any(
            value is not None
            for value in (
                self.new_day_of_week,
                self.new_start_minute,
                self.new_end_minute,
                self.new_room_id,
                self.new_faculty_ids,
                self.new_resource_ids,
            )
        ):
            raise ValueError("Delete changes cannot include replacement values.")
        return self

    class Settings:
        name = "resolution_option_changes"
        indexes = [
            IndexModel(
                [("option_id", ASCENDING), ("source_entry_id", ASCENDING)],
                unique=True,
                name="uq_resolution_option_source_entry",
            ),
            IndexModel(
                [("source_entry_id", ASCENDING)],
                name="ix_resolution_option_change_entry",
            ),
        ]


class ResolutionPlanStatus(StrEnum):
    DRAFT = "draft"
    VALIDATED = "validated"
    APPROVED = "approved"
    PUBLISHED = "published"
    REJECTED = "rejected"
    STALE = "stale"


class ResolutionPlan(MongoDocument):
    session_id: PydanticObjectId
    plan_number: int = Field(gt=0)
    status: ResolutionPlanStatus = ResolutionPlanStatus.DRAFT
    created_at: datetime = Field(default_factory=utc_now)
    parent_plan_id: PydanticObjectId | None = None
    validation_run_id: PydanticObjectId | None = None
    approved_by: ActorIdentity | None = None
    approved_at: datetime | None = None
    input_digest: str | None = None

    @model_validator(mode="after")
    def validate_approval(self) -> "ResolutionPlan":
        if (self.approved_by is None) != (self.approved_at is None):
            raise ValueError("Approval actor and timestamp must be supplied together.")
        return self

    class Settings:
        name = "resolution_plans"
        indexes = [
            IndexModel(
                [("session_id", ASCENDING), ("plan_number", ASCENDING)],
                unique=True,
                name="uq_resolution_plan_number",
            ),
            IndexModel(
                [("session_id", ASCENDING), ("status", ASCENDING)],
                name="ix_resolution_plan_status",
            ),
        ]


class ResolutionPlanConflictChoice(MongoDocument):
    plan_id: PydanticObjectId
    conflict_id: PydanticObjectId
    timetable_id: PydanticObjectId
    option_id: PydanticObjectId
    selected_by: ActorIdentity | None = None
    selected_at: datetime | None = None

    class Settings:
        name = "resolution_plan_conflict_choices"
        indexes = [
            IndexModel(
                [
                    ("plan_id", ASCENDING),
                    ("conflict_id", ASCENDING),
                    ("timetable_id", ASCENDING),
                ],
                unique=True,
                name="uq_plan_conflict_timetable_choice",
            ),
            IndexModel(
                [("plan_id", ASCENDING), ("option_id", ASCENDING)],
                name="ix_plan_option_choices",
            ),
        ]


class ResolutionApplicationStatus(StrEnum):
    PENDING = "pending"
    VALIDATING = "validating"
    PUBLISHING = "publishing"
    COMPLETED = "completed"
    FAILED = "failed"


class ResolutionApplication(MongoDocument):
    plan_id: PydanticObjectId
    validation_run_id: PydanticObjectId
    status: ResolutionApplicationStatus
    idempotency_key: str = Field(min_length=1)
    started_at: datetime = Field(default_factory=utc_now)
    finished_at: datetime | None = None
    failure_summary: str | None = None
    publication_batch_id: PydanticObjectId | None = None

    @model_validator(mode="after")
    def validate_finish_time(self) -> "ResolutionApplication":
        if self.finished_at is not None and self.finished_at < self.started_at:
            raise ValueError("Application finished_at cannot precede started_at.")
        return self

    class Settings:
        name = "resolution_applications"
        indexes = [
            IndexModel(
                [("idempotency_key", ASCENDING)],
                unique=True,
                name="uq_resolution_application_idempotency",
            ),
            IndexModel(
                [("plan_id", ASCENDING), ("status", ASCENDING)],
                name="ix_resolution_application_plan_status",
            ),
        ]


class ResolutionApplicationItemStatus(StrEnum):
    PENDING = "pending"
    PREPARED = "prepared"
    PUBLISHED = "published"
    FAILED = "failed"


class ResolutionApplicationItem(MongoDocument):
    application_id: PydanticObjectId
    timetable_id: PydanticObjectId
    source_version_id: PydanticObjectId
    status: ResolutionApplicationItemStatus
    new_version_id: PydanticObjectId | None = None
    failure_summary: str | None = None

    class Settings:
        name = "resolution_application_items"
        indexes = [
            IndexModel(
                [("application_id", ASCENDING), ("timetable_id", ASCENDING)],
                unique=True,
                name="uq_resolution_application_timetable",
            ),
            IndexModel(
                [("timetable_id", ASCENDING), ("source_version_id", ASCENDING)],
                name="ix_resolution_application_baseline",
            ),
        ]

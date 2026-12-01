"""Timetable import provenance and external identifier mappings."""

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum, StrEnum
from uuid import UUID, uuid4

from beanie import PydanticObjectId
from pymongo import ASCENDING, DESCENDING, IndexModel
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.base import (
    ActorIdentity,
    ActorType,
    MongoDocument,
    RoomType,
    ValueModel,
    Weekday,
    system_actor,
    utc_now,
)


class ImportFormat(StrEnum):
    CSV = "csv"
    XLSX = "xlsx"
    XLS = "xls"
    PDF = "pdf"
    DOCX = "docx"


class AllocationSourceRole(StrEnum):
    DEPARTMENT = "DEPARTMENT"
    HALL = "HALL"


class AllocationMatchStatus(StrEnum):
    MATCHED_BY_COURSE_CODE = "MATCHED_BY_COURSE_CODE"
    MATCHED_BY_SUBJECT_NAME = "MATCHED_BY_SUBJECT_NAME"
    UNASSIGNED = "UNASSIGNED"
    MATCH_ERROR = "MATCH_ERROR"


class AllocationMatchMethod(StrEnum):
    COURSE_CODE = "COURSE_CODE"
    SUBJECT_NAME = "SUBJECT_NAME"


class AllocationImportFileSource(ValueModel):
    model_config = ConfigDict(frozen=True)

    source_role: AllocationSourceRole
    source_format: ImportFormat
    content_sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    original_filename: str = Field(min_length=1, max_length=255)
    file_size_bytes: int = Field(gt=0)
    storage_key: str = Field(
        pattern=r"^[0-9a-f]{32}\.(csv|xlsx|xls)$",
        max_length=37,
    )


class ImportStatus(StrEnum):
    RECEIVED = "received"
    PROCESSING = "processing"
    VALIDATED = "validated"
    COMPLETED = "completed"
    FAILED = "failed"


class TimetableImport(MongoDocument):
    status: ImportStatus
    source_format: ImportFormat
    content_sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    created_at: datetime = Field(default_factory=utc_now)
    created_by: ActorIdentity = Field(default_factory=system_actor)
    original_filename: str | None = Field(default=None, max_length=255)
    storage_uri: str | None = None
    file_size_bytes: int | None = Field(default=None, ge=0)
    department_id: PydanticObjectId | None = None
    academic_term_id: PydanticObjectId | None = None
    timetable_id: PydanticObjectId | None = None
    version_id: PydanticObjectId | None = None
    parser_version: str | None = None
    row_counts: dict[str, int] | None = None
    parser_warnings: tuple[str, ...] = Field(default=(), max_length=100)
    source_files: tuple[AllocationImportFileSource, ...] = Field(
        default=(),
        max_length=2,
    )
    error_summary: str | None = None

    @model_validator(mode="after")
    def validate_source_file_manifest(self) -> "TimetableImport":
        if self.source_files:
            roles = [source.source_role for source in self.source_files]
            if (
                roles.count(AllocationSourceRole.DEPARTMENT) != 1
                or roles.count(AllocationSourceRole.HALL) > 1
                or len(roles) not in (1, 2)
            ):
                raise ValueError(
                    "An allocation import requires one Department source and at most one Hall source."
                )
            if compute_allocation_source_content_sha256(
                self.source_files
            ) != self.content_sha256.lower():
                raise ValueError(
                    "The import content hash must cover all source files."
                )
            department_source = next(
                source
                for source in self.source_files
                if source.source_role == AllocationSourceRole.DEPARTMENT
            )
            if (
                self.source_format != department_source.source_format
                or self.original_filename != department_source.original_filename
                or self.file_size_bytes != department_source.file_size_bytes
            ):
                raise ValueError(
                    "Legacy import metadata must describe the Department source file."
                )
        return self

    class Settings:
        name = "timetable_imports"
        indexes = [
            IndexModel(
                [("content_sha256", ASCENDING), ("created_at", DESCENDING)],
                name="ix_import_content_history",
            ),
            IndexModel(
                [("status", ASCENDING), ("created_at", ASCENDING)],
                name="ix_import_status_created",
            ),
            IndexModel(
                [
                    ("department_id", ASCENDING),
                    ("academic_term_id", ASCENDING),
                    ("created_at", DESCENDING),
                ],
                name="ix_import_department_term_created",
            ),
        ]


class ExternalEntityType(StrEnum):
    DEPARTMENT = "department"
    PROGRAM = "program"
    SECTION = "section"
    COURSE = "course"
    COURSE_OFFERING = "course_offering"
    FACULTY = "faculty"
    ROOM = "room"
    SHARED_RESOURCE = "shared_resource"
    TIMETABLE = "timetable"


class TimetableExternalMapping(MongoDocument):
    import_id: PydanticObjectId
    entity_type: ExternalEntityType
    source_identifier: str = Field(min_length=1)
    canonical_id: PydanticObjectId
    source_label: str | None = None

    class Settings:
        name = "timetable_external_mappings"
        indexes = [
            IndexModel(
                [
                    ("import_id", ASCENDING),
                    ("entity_type", ASCENDING),
                    ("source_identifier", ASCENDING),
                ],
                unique=True,
                name="uq_external_mapping_import_entity_source",
            ),
            IndexModel(
                [
                    ("entity_type", ASCENDING),
                    ("canonical_id", ASCENDING),
                ],
                name="ix_external_mapping_canonical",
            ),
        ]


class AllocationDraftRevisionStatus(StrEnum):
    DRAFT = "draft"
    VALIDATED = "validated"
    CONFIRMED = "confirmed"
    SUPERSEDED = "superseded"


class AllocationComponentType(StrEnum):
    THEORY = "theory"
    LAB = "lab"
    OTHER = "other"


class AllocationIssueSeverity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class AllocationEntityMapping(ValueModel):
    model_config = ConfigDict(frozen=True)

    entity_type: ExternalEntityType
    source_identifier: str = Field(min_length=1)
    canonical_id: PydanticObjectId
    source_label: str | None = None


class AllocationRoomRequirements(ValueModel):
    model_config = ConfigDict(frozen=True)

    allowed_room_types: tuple[RoomType, ...] = ()
    required_room_type: RoomType | None = None
    required_features: tuple[str, ...] = ()
    minimum_capacity: int | None = Field(default=None, gt=0)


class AllocationValidationIssue(ValueModel):
    model_config = ConfigDict(frozen=True)

    code: str = Field(min_length=1)
    severity: AllocationIssueSeverity
    message: str = Field(min_length=1)
    field_path: str | None = None


class AllocationScopeRevision(ValueModel):
    model_config = ConfigDict(frozen=True)

    scope_key: str = Field(min_length=1)
    revision: int = Field(ge=0)
    fencing_token: int = Field(ge=0)


class SemesterOffDayPreference(ValueModel):
    model_config = ConfigDict(frozen=True)

    semester_number: int = Field(gt=0)
    off_days: int = Field(ge=0)


class AllocationActorIdentity(ActorIdentity):
    model_config = ConfigDict(frozen=True)


def allocation_system_actor() -> AllocationActorIdentity:
    return AllocationActorIdentity(
        actor_type=ActorType.SYSTEM,
        actor_id="timetable_optimizer",
    )


class AllocationDraftRevision(MongoDocument):
    import_id: PydanticObjectId
    revision: int = Field(gt=0)
    status: AllocationDraftRevisionStatus = AllocationDraftRevisionStatus.DRAFT
    row_count: int = Field(ge=0)
    content_sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    created_by: ActorIdentity = Field(default_factory=system_actor)
    created_at: datetime = Field(default_factory=utc_now)

    class Settings:
        name = "allocation_draft_revisions"
        indexes = [
            IndexModel(
                [("import_id", ASCENDING), ("revision", ASCENDING)],
                unique=True,
                name="uq_allocation_draft_import_revision",
            ),
            IndexModel(
                [("import_id", ASCENDING), ("created_at", DESCENDING)],
                name="ix_allocation_draft_import_created",
            ),
        ]


class AllocationDraftRow(MongoDocument):
    import_id: PydanticObjectId
    draft_revision_id: PydanticObjectId
    row_id: UUID = Field(default_factory=uuid4)
    source_record_id: UUID = Field(default_factory=uuid4)
    source_role: AllocationSourceRole = AllocationSourceRole.DEPARTMENT
    source_filename: str | None = Field(default=None, max_length=255)
    source_sheet: str | None = None
    source_page: int | None = Field(default=None, ge=1)
    source_row: int | None = Field(default=None, ge=1)
    source_cell_range: str | None = None
    raw_extracted_values: dict[str, object] = Field(default_factory=dict)

    department_id: PydanticObjectId | None = None
    academic_term_id: PydanticObjectId | None = None
    program_id: PydanticObjectId | None = None
    section_id: PydanticObjectId | None = None
    course_id: PydanticObjectId | None = None
    course_offering_id: PydanticObjectId | None = None
    teacher_ids: tuple[PydanticObjectId, ...] = ()

    department_label: str | None = None
    program_label: str | None = None
    semester_number: int | None = Field(default=None, gt=0)
    section_label: str | None = None
    course_code: str | None = None
    course_name: str | None = None
    teacher_labels: tuple[str, ...] = ()
    credit_notation: str | None = None
    course_credit_hours: Decimal | None = Field(default=None, ge=0)
    component_code: str | None = None
    component_type: AllocationComponentType | None = None
    component_credit_hours: Decimal | None = Field(default=None, ge=0)
    weekly_meetings: int | None = Field(default=None, gt=0)
    duration_minutes: int | None = Field(default=None, gt=0, le=1440)
    class_type: str | None = None
    enrollment: int | None = Field(default=None, ge=0)
    room_label: str | None = None
    room_requirements: AllocationRoomRequirements = Field(
        default_factory=AllocationRoomRequirements
    )

    general_room_ids: tuple[PydanticObjectId, ...] = ()
    specific_room_id: PydanticObjectId | None = None
    fixed_weekday: Weekday | None = None
    fixed_start_minute: int | None = Field(default=None, ge=0, lt=1440)
    fixed_end_minute: int | None = Field(default=None, gt=0, le=1440)

    entity_mappings: tuple[AllocationEntityMapping, ...] = ()
    validation_issues: tuple[AllocationValidationIssue, ...] = ()
    matching_status: AllocationMatchStatus | None = None
    matching_method: AllocationMatchMethod | None = None
    assigned_hall_label: str | None = Field(default=None, max_length=255)
    matching_warnings: tuple[AllocationValidationIssue, ...] = ()
    matching_errors: tuple[AllocationValidationIssue, ...] = ()

    @model_validator(mode="after")
    def validate_fixed_time(self) -> "AllocationDraftRow":
        if (self.fixed_start_minute is None) != (self.fixed_end_minute is None):
            raise ValueError(
                "Fixed meeting times require both fixed_start_minute and "
                "fixed_end_minute."
            )
        if (
            self.fixed_start_minute is not None
            and self.fixed_end_minute is not None
            and self.fixed_start_minute >= self.fixed_end_minute
        ):
            raise ValueError("A fixed meeting must end after it starts.")
        return self

    def copy_to_revision(
        self,
        *,
        draft_revision_id: PydanticObjectId,
        updates: Mapping[str, object] | None = None,
    ) -> "AllocationDraftRow":
        values = self.model_dump(
            exclude={"id", "revision_id", "draft_revision_id"}
        )
        values["draft_revision_id"] = draft_revision_id
        if updates:
            protected_fields = {
                "id",
                "import_id",
                "draft_revision_id",
                "row_id",
                "source_record_id",
            }
            invalid_fields = protected_fields.intersection(updates)
            if invalid_fields:
                raise ValueError(
                    "A revised allocation row must preserve its import and row "
                    "identity."
                )
            values.update(updates)
        return AllocationDraftRow.model_validate(values)

    class Settings:
        name = "allocation_draft_rows"
        indexes = [
            IndexModel(
                [("draft_revision_id", ASCENDING), ("row_id", ASCENDING)],
                unique=True,
                name="uq_allocation_draft_revision_row",
            ),
            IndexModel(
                [
                    ("import_id", ASCENDING),
                    ("draft_revision_id", ASCENDING),
                    ("source_row", ASCENDING),
                ],
                name="ix_allocation_draft_source_row",
            ),
            IndexModel(
                [
                    ("draft_revision_id", ASCENDING),
                    ("semester_number", ASCENDING),
                    ("section_id", ASCENDING),
                ],
                name="ix_allocation_draft_revision_section",
            ),
        ]


class AllocationImportSourceRow(MongoDocument):
    """Immutable parsed source-row lineage outside the editable draft rows."""

    import_id: PydanticObjectId
    source_role: AllocationSourceRole
    source_file_sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    source_filename: str = Field(min_length=1, max_length=255)
    row_id: UUID
    source_record_id: UUID
    source_sheet: str | None = None
    source_page: int | None = Field(default=None, ge=1)
    source_row: int | None = Field(default=None, ge=1)
    source_cell_range: str | None = None
    raw_extracted_values: dict[str, object] = Field(default_factory=dict)
    normalized_values: dict[str, object] = Field(default_factory=dict)
    validation_issues: tuple[AllocationValidationIssue, ...] = ()
    matching_status: AllocationMatchStatus | None = None
    matching_method: AllocationMatchMethod | None = None
    assigned_hall_label: str | None = Field(default=None, max_length=255)
    matching_warnings: tuple[AllocationValidationIssue, ...] = ()
    matching_errors: tuple[AllocationValidationIssue, ...] = ()
    related_department_source_record_ids: tuple[UUID, ...] = ()

    class Settings:
        name = "allocation_import_source_rows"
        indexes = [
            IndexModel(
                [
                    ("import_id", ASCENDING),
                    ("source_role", ASCENDING),
                    ("row_id", ASCENDING),
                ],
                unique=True,
                name="uq_allocation_import_source_role_row",
            ),
            IndexModel(
                [
                    ("import_id", ASCENDING),
                    ("source_role", ASCENDING),
                    ("source_record_id", ASCENDING),
                ],
                name="ix_allocation_import_source_record",
            ),
        ]


class ConfirmedAllocationRowData(ValueModel):
    """Immutable normalized row data copied from a draft at confirmation."""

    model_config = ConfigDict(frozen=True)

    row_id: UUID
    source_record_id: UUID
    source_sheet: str | None = None
    source_page: int | None = Field(default=None, ge=1)
    source_row: int | None = Field(default=None, ge=1)
    source_cell_range: str | None = None
    raw_extracted_values_json: str | None = None

    department_id: PydanticObjectId | None = None
    academic_term_id: PydanticObjectId | None = None
    program_id: PydanticObjectId | None = None
    section_id: PydanticObjectId | None = None
    course_id: PydanticObjectId | None = None
    course_offering_id: PydanticObjectId | None = None
    teacher_ids: tuple[PydanticObjectId, ...] = ()

    department_label: str | None = None
    program_label: str | None = None
    semester_number: int | None = Field(default=None, gt=0)
    section_label: str | None = None
    course_code: str | None = None
    course_name: str | None = None
    teacher_labels: tuple[str, ...] = ()
    credit_notation: str | None = None
    course_credit_hours: Decimal | None = Field(default=None, ge=0)
    component_code: str | None = None
    component_type: AllocationComponentType | None = None
    component_credit_hours: Decimal | None = Field(default=None, ge=0)
    weekly_meetings: int | None = Field(default=None, gt=0)
    duration_minutes: int | None = Field(default=None, gt=0, le=1440)
    class_type: str | None = None
    enrollment: int | None = Field(default=None, ge=0)
    room_label: str | None = None
    room_requirements: AllocationRoomRequirements = Field(
        default_factory=AllocationRoomRequirements
    )

    general_room_ids: tuple[PydanticObjectId, ...] = ()
    specific_room_id: PydanticObjectId | None = None
    fixed_weekday: Weekday | None = None
    fixed_start_minute: int | None = Field(default=None, ge=0, lt=1440)
    fixed_end_minute: int | None = Field(default=None, gt=0, le=1440)

    entity_mappings: tuple[AllocationEntityMapping, ...] = ()
    validation_issues: tuple[AllocationValidationIssue, ...] = ()

    @field_validator("raw_extracted_values_json")
    @classmethod
    def normalize_raw_extracted_values_json(
        cls, value: str | None
    ) -> str | None:
        if value is None:
            return None
        try:
            return canonical_allocation_json(json.loads(value))
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            raise ValueError("Raw extracted values must be valid JSON.") from exc

    @classmethod
    def from_draft_row(
        cls, row: AllocationDraftRow
    ) -> "ConfirmedAllocationRowData":
        values = row.model_dump(
            exclude={
                "id",
                "revision_id",
                "import_id",
                "draft_revision_id",
                "raw_extracted_values",
                "source_role",
                "source_filename",
                "matching_status",
                "matching_method",
                "assigned_hall_label",
                "matching_warnings",
                "matching_errors",
            }
        )
        values["raw_extracted_values_json"] = canonical_allocation_json(
            row.raw_extracted_values
        )
        return cls.model_validate(values)


class ConfirmedAllocationSnapshot(MongoDocument):
    """Append-only confirmation manifest; persistence services must not mutate it."""

    import_id: PydanticObjectId
    draft_revision_id: PydanticObjectId
    department_id: PydanticObjectId
    academic_term_id: PydanticObjectId
    snapshot_revision: int = Field(gt=0)
    schema_version: int = Field(default=1, ge=1)
    row_count: int = Field(gt=0)
    content_sha256: str = Field(pattern=r"^[a-fA-F0-9]{64}$")
    semester_off_day_preferences: tuple[SemesterOffDayPreference, ...] = Field(
        min_length=1
    )
    working_weekdays: tuple[Weekday, ...] = Field(min_length=1)
    catalog_scope_revisions: tuple[AllocationScopeRevision, ...] = ()
    confirmed_by: AllocationActorIdentity = Field(
        default_factory=allocation_system_actor
    )
    confirmed_at: datetime = Field(default_factory=utc_now)

    @classmethod
    def build_for_rows(
        cls,
        *,
        rows: Sequence[ConfirmedAllocationRowData],
        **values: object,
    ) -> "ConfirmedAllocationSnapshot":
        row_data = tuple(rows)
        if not row_data:
            raise ValueError("A confirmed snapshot must contain allocation rows.")
        values["row_count"] = len(row_data)
        values["content_sha256"] = "0" * 64
        provisional = cls.model_validate(values)
        values["content_sha256"] = compute_confirmed_allocation_content_sha256(
            provisional,
            row_data,
        )
        snapshot = cls.model_validate(values)
        if not verify_confirmed_allocation_content(snapshot, row_data):
            raise ValueError(
                "Confirmed rows must be unique and match snapshot ownership metadata."
            )
        return snapshot

    @model_validator(mode="after")
    def validate_snapshot_policies(self) -> "ConfirmedAllocationSnapshot":
        if len(self.working_weekdays) != len(set(self.working_weekdays)):
            raise ValueError("Working weekdays must not contain duplicates.")

        semesters = [
            item.semester_number
            for item in self.semester_off_day_preferences
        ]
        if len(semesters) != len(set(semesters)):
            raise ValueError(
                "Each semester must have exactly one off-day preference."
            )
        if any(
            item.off_days > len(self.working_weekdays)
            for item in self.semester_off_day_preferences
        ):
            raise ValueError(
                "A semester's off-day count cannot exceed the configured "
                "working weekdays."
            )

        scope_keys = [
            item.scope_key for item in self.catalog_scope_revisions
        ]
        if len(scope_keys) != len(set(scope_keys)):
            raise ValueError("Catalog scope revisions must have unique scope keys.")
        return self

    class Settings:
        name = "confirmed_allocation_snapshots"
        indexes = [
            IndexModel(
                [("import_id", ASCENDING), ("snapshot_revision", ASCENDING)],
                unique=True,
                name="uq_allocation_snapshot_import_revision",
            ),
            IndexModel(
                [("import_id", ASCENDING), ("confirmed_at", DESCENDING)],
                name="ix_allocation_snapshot_import_confirmed",
            ),
            IndexModel(
                [("draft_revision_id", ASCENDING)],
                name="ix_allocation_snapshot_draft_revision",
            ),
            IndexModel(
                [
                    ("department_id", ASCENDING),
                    ("academic_term_id", ASCENDING),
                    ("confirmed_at", DESCENDING),
                ],
                name="ix_allocation_snapshot_department_term",
            ),
        ]


class ConfirmedAllocationRow(MongoDocument):
    """Append-only confirmed row; persistence services must not update or delete it."""

    snapshot_id: PydanticObjectId
    data: ConfirmedAllocationRowData

    class Settings:
        name = "confirmed_allocation_rows"
        indexes = [
            IndexModel(
                [("snapshot_id", ASCENDING), ("data.row_id", ASCENDING)],
                unique=True,
                name="uq_allocation_snapshot_row",
            ),
            IndexModel(
                [
                    ("snapshot_id", ASCENDING),
                    ("data.semester_number", ASCENDING),
                    ("data.section_id", ASCENDING),
                ],
                name="ix_allocation_snapshot_row_section",
            ),
        ]


def canonical_allocation_json(value: object) -> str:
    """Serialize allocation data deterministically for hashing and raw-value storage."""
    return json.dumps(
        _canonicalize_allocation_value(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def compute_allocation_draft_content_sha256(
    rows: Sequence[AllocationDraftRow],
    *,
    source_content_sha256: str | None = None,
) -> str:
    excluded_fields = {"id", "revision_id", "draft_revision_id"}
    if source_content_sha256 is None:
        excluded_fields.update(
            {
                "source_role",
                "source_filename",
                "matching_status",
                "matching_method",
                "assigned_hall_label",
                "matching_warnings",
                "matching_errors",
            }
        )
    canonical_rows = [
        row.model_dump(
            mode="python",
            exclude=excluded_fields,
        )
        for row in sorted(rows, key=lambda item: str(item.row_id))
    ]
    content: object = canonical_rows
    if source_content_sha256 is not None:
        content = {
            "rows": canonical_rows,
            "source_content_sha256": source_content_sha256.lower(),
        }
    return hashlib.sha256(canonical_allocation_json(content).encode("utf-8")).hexdigest()


def compute_allocation_source_content_sha256(
    source_files: Sequence[AllocationImportFileSource],
) -> str:
    canonical_sources = [
        {
            "source_role": source.source_role,
            "source_format": source.source_format,
            "content_sha256": source.content_sha256.lower(),
            "original_filename": source.original_filename,
            "file_size_bytes": source.file_size_bytes,
            "storage_key": source.storage_key,
        }
        for source in sorted(source_files, key=lambda item: item.source_role.value)
    ]
    return hashlib.sha256(
        canonical_allocation_json(canonical_sources).encode("utf-8")
    ).hexdigest()


def compute_confirmed_allocation_content_sha256(
    snapshot: ConfirmedAllocationSnapshot,
    rows: Sequence[ConfirmedAllocationRow | ConfirmedAllocationRowData],
) -> str:
    row_data = [
        row.data if isinstance(row, ConfirmedAllocationRow) else row
        for row in rows
    ]
    canonical_rows = []
    for row in row_data:
        values = row.model_dump(mode="python")
        values["teacher_ids"] = sorted(values["teacher_ids"], key=str)
        values["general_room_ids"] = sorted(values["general_room_ids"], key=str)
        values["entity_mappings"] = sorted(
            values["entity_mappings"],
            key=lambda mapping: (
                mapping["entity_type"].value,
                mapping["source_identifier"],
                str(mapping["canonical_id"]),
            ),
        )
        values["validation_issues"] = sorted(
            values["validation_issues"],
            key=lambda issue: (
                issue["code"],
                issue["severity"].value,
                issue["field_path"] or "",
                issue["message"],
            ),
        )
        room_requirements = values["room_requirements"]
        room_requirements["allowed_room_types"] = sorted(
            room_requirements["allowed_room_types"], key=lambda item: item.value
        )
        room_requirements["required_features"] = sorted(
            room_requirements["required_features"]
        )
        canonical_rows.append(values)
    canonical_rows.sort(key=lambda item: str(item["row_id"]))

    payload = {
        "schema_version": snapshot.schema_version,
        "import_id": snapshot.import_id,
        "draft_revision_id": snapshot.draft_revision_id,
        "department_id": snapshot.department_id,
        "academic_term_id": snapshot.academic_term_id,
        "rows": canonical_rows,
        "semester_off_day_preferences": sorted(
            snapshot.semester_off_day_preferences,
            key=lambda item: item.semester_number,
        ),
        "working_weekdays": sorted(
            snapshot.working_weekdays, key=lambda item: item.value
        ),
        "catalog_scope_revisions": sorted(
            snapshot.catalog_scope_revisions,
            key=lambda item: item.scope_key,
        ),
    }
    return hashlib.sha256(canonical_allocation_json(payload).encode("utf-8")).hexdigest()


def verify_confirmed_allocation_content(
    snapshot: ConfirmedAllocationSnapshot,
    rows: Sequence[ConfirmedAllocationRow | ConfirmedAllocationRowData],
) -> bool:
    if len(rows) != snapshot.row_count:
        return False

    row_data: list[ConfirmedAllocationRowData] = []
    row_ids: set[UUID] = set()
    for row in rows:
        if isinstance(row, ConfirmedAllocationRow):
            if snapshot.id is not None and row.snapshot_id != snapshot.id:
                return False
            data = row.data
        else:
            data = row
        if data.row_id in row_ids:
            return False
        row_ids.add(data.row_id)
        if data.department_id is not None and data.department_id != snapshot.department_id:
            return False
        if (
            data.academic_term_id is not None
            and data.academic_term_id != snapshot.academic_term_id
        ):
            return False
        row_data.append(data)

    return (
        compute_confirmed_allocation_content_sha256(snapshot, row_data)
        == snapshot.content_sha256.lower()
    )


def _canonicalize_allocation_value(value: object) -> object:
    if isinstance(value, BaseModel):
        return _canonicalize_allocation_value(value.model_dump(mode="python"))
    if isinstance(value, Enum):
        return _canonicalize_allocation_value(value.value)
    if isinstance(value, PydanticObjectId):
        return str(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Decimal):
        normalized = value.normalize()
        return "0" if normalized == 0 else format(normalized, "f")
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Datetime values in allocation payloads must be aware.")
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise TypeError("Allocation payload dictionary keys must be strings.")
        return {
            key: _canonicalize_allocation_value(value[key])
            for key in sorted(value)
        }
    if isinstance(value, (tuple, list)):
        return [_canonicalize_allocation_value(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Allocation payload numbers must be finite.")
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"Unsupported allocation payload value: {type(value).__name__}")

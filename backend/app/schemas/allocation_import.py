"""Request and response schemas for allocation file imports and draft previews."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from beanie import PydanticObjectId
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.base import Weekday
from app.models.imports import (
    AllocationComponentType,
    AllocationActorIdentity,
    AllocationEntityMapping,
    AllocationMatchMethod,
    AllocationMatchStatus,
    AllocationRoomRequirements,
    AllocationScopeRevision,
    AllocationSourceRole,
    AllocationValidationIssue,
    ConfirmedAllocationRowData,
    ImportFormat,
    ImportStatus,
    SemesterOffDayPreference,
)

_Label = Annotated[str, Field(max_length=256)]


class AllocationImportSchema(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        from_attributes=True,
        populate_by_name=True,
    )


class AllocationDraftRowFields(AllocationImportSchema):
    program_id: PydanticObjectId | None = None
    section_id: PydanticObjectId | None = None
    course_id: PydanticObjectId | None = None
    course_offering_id: PydanticObjectId | None = None
    teacher_ids: tuple[PydanticObjectId, ...] | None = Field(
        default=None,
        max_length=50,
    )
    department_label: str | None = Field(default=None, max_length=255)
    program_label: str | None = Field(default=None, max_length=255)
    semester_number: int | None = Field(default=None, gt=0)
    section_label: str | None = Field(default=None, max_length=128)
    course_code: str | None = Field(default=None, max_length=128)
    course_name: str | None = Field(default=None, max_length=512)
    teacher_labels: tuple[_Label, ...] | None = Field(
        default=None,
        max_length=50,
    )
    credit_notation: str | None = Field(default=None, max_length=128)
    course_credit_hours: Annotated[Decimal | None, Field(ge=0)] = None
    component_code: str | None = Field(default=None, max_length=64)
    component_type: AllocationComponentType | None = None
    component_credit_hours: Annotated[Decimal | None, Field(ge=0)] = None
    weekly_meetings: int | None = Field(default=None, gt=0)
    duration_minutes: int | None = Field(default=None, gt=0, le=1440)
    class_type: str | None = Field(default=None, max_length=128)
    enrollment: int | None = Field(default=None, ge=0)
    room_label: str | None = Field(default=None, max_length=255)
    room_requirements: AllocationRoomRequirements | None = None
    general_room_ids: tuple[PydanticObjectId, ...] | None = Field(
        default=None,
        max_length=100,
    )
    specific_room_id: PydanticObjectId | None = None
    fixed_weekday: Weekday | None = None
    fixed_start_minute: int | None = Field(default=None, ge=0, lt=1440)
    fixed_end_minute: int | None = Field(default=None, gt=0, le=1440)
    entity_mappings: tuple[AllocationEntityMapping, ...] | None = Field(
        default=None,
        max_length=100,
    )

    @model_validator(mode="after")
    def validate_embedded_sizes(self) -> "AllocationDraftRowFields":
        if self.room_requirements is not None:
            if len(self.room_requirements.required_features) > 50:
                raise ValueError("At most 50 room features may be supplied.")
            if any(
                len(feature) > 128
                for feature in self.room_requirements.required_features
            ):
                raise ValueError("Room feature labels must be at most 128 characters.")
        if self.entity_mappings is not None:
            if any(
                len(item.source_identifier) > 256
                or (
                    item.source_label is not None
                    and len(item.source_label) > 512
                )
                for item in self.entity_mappings
            ):
                raise ValueError("Entity mapping labels exceed the allowed size.")
        return self


class AllocationDraftRowCreateRequest(AllocationImportSchema):
    expected_revision: int = Field(ge=1)
    row: AllocationDraftRowFields


class AllocationDraftRowPatchRequest(AllocationImportSchema):
    expected_revision: int = Field(ge=1)
    changes: AllocationDraftRowFields

    @model_validator(mode="after")
    def require_changes(self) -> "AllocationDraftRowPatchRequest":
        if not self.changes.model_fields_set:
            raise ValueError("At least one row field must be provided.")
        return self


class AllocationGeneralRoomSettingsRequest(AllocationImportSchema):
    expected_revision: int = Field(ge=1)
    room_ids: tuple[PydanticObjectId, ...] = Field(max_length=100)

    @model_validator(mode="after")
    def reject_duplicate_rooms(self) -> "AllocationGeneralRoomSettingsRequest":
        if len(self.room_ids) != len(set(self.room_ids)):
            raise ValueError("General room choices must not contain duplicates.")
        return self


class AllocationConfirmationRequest(AllocationImportSchema):
    expected_revision: int = Field(ge=1)
    semester_off_day_preferences: tuple[SemesterOffDayPreference, ...] = Field(
        min_length=1,
        max_length=20,
    )
    working_weekdays: tuple[Weekday, ...] = Field(min_length=1, max_length=7)

    @model_validator(mode="after")
    def validate_policy_choices(self) -> "AllocationConfirmationRequest":
        semesters = [
            item.semester_number
            for item in self.semester_off_day_preferences
        ]
        if len(semesters) != len(set(semesters)):
            raise ValueError("Each semester may have only one off-day count.")
        if len(self.working_weekdays) != len(set(self.working_weekdays)):
            raise ValueError("Working weekdays must not contain duplicates.")
        return self


class AllocationConfirmationIssue(AllocationImportSchema):
    code: str
    message: str
    field_path: str
    row_id: UUID | None = None
    source_sheet: str | None = None
    source_row: int | None = None


class AllocationDraftValidationResponse(AllocationImportSchema):
    import_id: PydanticObjectId
    current_revision: int
    valid: bool
    errors: list[AllocationConfirmationIssue]


class ConfirmedAllocationSnapshotSummary(AllocationImportSchema):
    id: PydanticObjectId
    import_id: PydanticObjectId
    draft_revision_id: PydanticObjectId
    department_id: PydanticObjectId
    academic_term_id: PydanticObjectId
    snapshot_revision: int
    schema_version: int
    row_count: int
    content_sha256: str
    semester_off_day_preferences: tuple[SemesterOffDayPreference, ...]
    working_weekdays: tuple[Weekday, ...]
    catalog_scope_revisions: tuple[AllocationScopeRevision, ...]
    confirmed_by: AllocationActorIdentity
    confirmed_at: datetime


class AllocationConfirmationResponse(ConfirmedAllocationSnapshotSummary):
    pass


class ConfirmedAllocationRowResponse(AllocationImportSchema):
    id: PydanticObjectId
    snapshot_id: PydanticObjectId
    data: ConfirmedAllocationRowData


class ConfirmedAllocationSnapshotResponse(ConfirmedAllocationSnapshotSummary):
    items: list[ConfirmedAllocationRowResponse]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1, le=100)


class AllocationImportResponse(AllocationImportSchema):
    id: PydanticObjectId
    status: ImportStatus
    source_format: ImportFormat
    content_sha256: str
    original_filename: str | None
    file_size_bytes: int | None
    department_id: PydanticObjectId | None
    academic_term_id: PydanticObjectId | None
    parser_version: str | None
    row_counts: dict[str, int] | None
    parser_warnings: tuple[str, ...]
    created_at: datetime
    current_revision: int | None


class AllocationDraftRowResponse(AllocationImportSchema):
    row_id: UUID
    source_record_id: UUID
    source_role: AllocationSourceRole = AllocationSourceRole.DEPARTMENT
    source_filename: str | None = None
    source_sheet: str | None
    source_page: int | None
    source_row: int | None
    source_cell_range: str | None
    raw_extracted_values: dict[str, object]
    department_id: PydanticObjectId | None
    academic_term_id: PydanticObjectId | None
    program_id: PydanticObjectId | None
    section_id: PydanticObjectId | None
    course_id: PydanticObjectId | None
    course_offering_id: PydanticObjectId | None
    teacher_ids: tuple[PydanticObjectId, ...]
    department_label: str | None
    program_label: str | None
    semester_number: int | None
    section_label: str | None
    course_code: str | None
    course_name: str | None
    teacher_labels: tuple[str, ...]
    credit_notation: str | None
    course_credit_hours: Decimal | None
    component_code: str | None
    component_type: AllocationComponentType | None
    component_credit_hours: Decimal | None
    weekly_meetings: int | None
    duration_minutes: int | None
    class_type: str | None
    enrollment: int | None
    room_label: str | None
    room_requirements: AllocationRoomRequirements
    general_room_ids: tuple[PydanticObjectId, ...]
    specific_room_id: PydanticObjectId | None
    fixed_weekday: Weekday | None
    fixed_start_minute: int | None
    fixed_end_minute: int | None
    entity_mappings: tuple[AllocationEntityMapping, ...]
    validation_issues: tuple[AllocationValidationIssue, ...]
    matching_status: AllocationMatchStatus | None = None
    matching_method: AllocationMatchMethod | None = None
    assigned_hall_label: str | None = None
    matching_warnings: tuple[AllocationValidationIssue, ...] = ()
    matching_errors: tuple[AllocationValidationIssue, ...] = ()


class AllocationUnmatchedHallSourceRowResponse(AllocationImportSchema):
    source_role: AllocationSourceRole
    source_filename: str
    row_id: UUID
    source_record_id: UUID
    source_sheet: str | None = None
    source_page: int | None = None
    source_row: int | None = None
    source_cell_range: str | None = None
    raw_extracted_values: dict[str, object] = Field(default_factory=dict)
    normalized_values: dict[str, object] = Field(default_factory=dict)
    validation_issues: tuple[AllocationValidationIssue, ...] = ()
    matching_status: AllocationMatchStatus | None = None
    matching_method: AllocationMatchMethod | None = None
    assigned_hall_label: str | None = None
    matching_warnings: tuple[AllocationValidationIssue, ...] = ()
    matching_errors: tuple[AllocationValidationIssue, ...] = ()
    related_department_source_record_ids: tuple[UUID, ...] = ()


class AllocationDraftPreviewResponse(AllocationImportSchema):
    import_id: PydanticObjectId
    current_revision: int
    items: list[AllocationDraftRowResponse]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1, le=100)


class AllocationUnmatchedHallRecordsResponse(AllocationImportSchema):
    import_id: PydanticObjectId
    items: list[AllocationUnmatchedHallSourceRowResponse]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1, le=100)


class AllocationSemesterSummary(AllocationImportSchema):
    semester_number: int = Field(gt=0)
    row_count: int = Field(ge=0)
    component_counts: dict[str, int]


class AllocationImportSummaryResponse(AllocationImportSchema):
    import_id: PydanticObjectId
    current_revision: int
    row_count: int = Field(ge=0)
    warning_count: int = Field(ge=0)
    semesters: list[AllocationSemesterSummary]
    rows_without_semester: int = Field(ge=0)


class AllocationDraftMutationResponse(AllocationImportSchema):
    import_id: PydanticObjectId
    current_revision: int
    row_count: int = Field(ge=0)
    row_id: UUID | None = None

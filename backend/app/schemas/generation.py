"""Request and response schemas for timetable generation."""

from datetime import datetime

from beanie import PydanticObjectId
from pydantic import BaseModel, ConfigDict, Field, model_validator


class GenerationSchema(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)


class GenerationScopeRequest(GenerationSchema):
    department_id: PydanticObjectId
    academic_term_id: PydanticObjectId
    semester_number: int | None = Field(default=None, ge=1)
    section_ids: list[PydanticObjectId] | None = None
    confirmed_snapshot_id: PydanticObjectId | None = None

    @model_validator(mode="after")
    def validate_scope_mode(self) -> "GenerationScopeRequest":
        if self.confirmed_snapshot_id is None:
            if self.semester_number is None:
                raise ValueError(
                    "semester_number is required when no confirmed snapshot is supplied."
                )
        elif self.semester_number is not None or self.section_ids is not None:
            raise ValueError(
                "Confirmed-snapshot generation includes every section and semester "
                "from that snapshot; semester_number and section_ids must be omitted."
            )
        return self


class GenerationScopeRevisionResponse(GenerationSchema):
    scope_key: str
    revision: int = Field(ge=0)
    fencing_token: int = Field(ge=0)
    lock_owner: str | None = None
    lock_expires_at: datetime | None = None
    pending_operation_id: str | None = None


class GenerationScopeSnapshotResponse(GenerationSchema):
    department_id: PydanticObjectId
    academic_term_id: PydanticObjectId
    semester_number: int = Field(ge=1)
    semester_numbers: list[int] = Field(default_factory=list)
    confirmed_snapshot_id: PydanticObjectId | None = None
    allocation_content_sha256: str | None = None
    section_ids: list[PydanticObjectId]
    course_offering_ids: list[PydanticObjectId]
    faculty_ids: list[PydanticObjectId]
    room_ids: list[PydanticObjectId]
    room_allocation_ids: list[PydanticObjectId]
    faculty_availability_ids: list[PydanticObjectId]
    scheduling_constraint_ids: list[PydanticObjectId]
    policy_snapshot: dict[str, object]
    scope_revisions: list[GenerationScopeRevisionResponse]
    snapshot_hash: str = Field(min_length=1)

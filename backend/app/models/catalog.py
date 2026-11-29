"""Academic catalog and scheduling policy documents."""

from datetime import date
from decimal import Decimal

from beanie import PydanticObjectId
from pymongo import ASCENDING, IndexModel
from pydantic import Field, field_validator, model_validator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.models.base import (
    AcademicTermStatus,
    ActiveStatus,
    AllocationPolicy,
    AuditedMongoDocument,
    AvailabilityType,
    FacultyAvailabilityDefaultPolicy,
    MeetingRequirement,
    MongoDocument,
    RoomType,
    ScopeType,
    Weekday,
    validate_component_requirements,
    validate_effective_dates,
    validate_weekdays,
)


class Department(AuditedMongoDocument):
    code: str = Field(min_length=1)
    name: str = Field(min_length=1)
    is_active: bool = True
    description: str | None = None

    @field_validator("code", mode="before")
    @classmethod
    def normalize_code(cls, value: str) -> str:
        return value.strip().upper()

    class Settings:
        name = "departments"
        indexes = [IndexModel([("code", ASCENDING)], unique=True, name="uq_department_code")]


class Program(AuditedMongoDocument):
    department_id: PydanticObjectId
    code: str = Field(min_length=1)
    name: str = Field(min_length=1)
    normal_duration_semesters: int = Field(gt=0)
    is_active: bool = True
    degree_level: str | None = None
    description: str | None = None

    @field_validator("code", mode="before")
    @classmethod
    def normalize_code(cls, value: str) -> str:
        return value.strip().upper()

    class Settings:
        name = "programs"
        indexes = [
            IndexModel(
                [("department_id", ASCENDING), ("code", ASCENDING)],
                unique=True,
                name="uq_program_department_code",
            )
        ]


class AcademicTerm(AuditedMongoDocument):
    code: str = Field(min_length=1)
    name: str = Field(min_length=1)
    start_date: date
    end_date: date
    timezone: str = Field(min_length=1)
    status: AcademicTermStatus = AcademicTermStatus.PLANNED
    teaching_weeks: int | None = Field(default=None, gt=0)

    @field_validator("code", mode="before")
    @classmethod
    def normalize_code(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("A valid IANA timezone is required.") from exc
        return value

    @model_validator(mode="after")
    def validate_term_dates(self) -> "AcademicTerm":
        if self.start_date >= self.end_date:
            raise ValueError("The academic term must have a positive date range.")
        return self

    class Settings:
        name = "academic_terms"
        indexes = [IndexModel([("code", ASCENDING)], unique=True, name="uq_term_code")]


class Section(AuditedMongoDocument):
    program_id: PydanticObjectId
    academic_term_id: PydanticObjectId
    semester_number: int = Field(gt=0)
    section_code: str = Field(min_length=1)
    is_active: bool = True
    student_count: int | None = Field(default=None, ge=0)
    label: str | None = None

    @field_validator("section_code", mode="before")
    @classmethod
    def normalize_section_code(cls, value: str) -> str:
        return value.strip().upper()

    class Settings:
        name = "sections"
        indexes = [
            IndexModel(
                [
                    ("academic_term_id", ASCENDING),
                    ("program_id", ASCENDING),
                    ("semester_number", ASCENDING),
                    ("section_code", ASCENDING),
                ],
                unique=True,
                name="uq_section_term_program_semester_code",
            )
        ]


class Course(AuditedMongoDocument):
    course_code: str = Field(min_length=1)
    title: str = Field(min_length=1)
    is_active: bool = True
    credits: Decimal | None = Field(default=None, ge=0)
    course_type: str | None = None
    description: str | None = None

    @field_validator("course_code", mode="before")
    @classmethod
    def normalize_course_code(cls, value: str) -> str:
        return value.strip().upper()

    class Settings:
        name = "courses"
        indexes = [
            IndexModel([("course_code", ASCENDING)], unique=True, name="uq_course_code")
        ]


class CourseOffering(AuditedMongoDocument):
    section_id: PydanticObjectId
    course_id: PydanticObjectId
    component_code: str = Field(min_length=1)
    meeting_requirements: list[MeetingRequirement]
    status: ActiveStatus = ActiveStatus.ACTIVE
    instructor_ids: list[PydanticObjectId] = Field(default_factory=list)
    expected_enrollment: int | None = Field(default=None, ge=0)
    allowed_room_types: list[RoomType] = Field(default_factory=list)
    required_features: list[str] = Field(default_factory=list)

    @field_validator("meeting_requirements")
    @classmethod
    def validate_meeting_requirements(
        cls, value: list[MeetingRequirement]
    ) -> list[MeetingRequirement]:
        return validate_component_requirements(value)

    @field_validator("component_code", mode="before")
    @classmethod
    def normalize_component_code(cls, value: str) -> str:
        return value.strip().upper()

    class Settings:
        name = "course_offerings"
        indexes = [
            IndexModel(
                [
                    ("section_id", ASCENDING),
                    ("course_id", ASCENDING),
                    ("component_code", ASCENDING),
                ],
                unique=True,
                name="uq_offering_section_course_component",
            ),
            IndexModel(
                [("section_id", ASCENDING), ("status", ASCENDING)],
                name="ix_offerings_section_status",
            ),
        ]


class Faculty(AuditedMongoDocument):
    employee_code: str = Field(min_length=1)
    given_name: str = Field(min_length=1)
    family_name: str = Field(min_length=1)
    is_active: bool = True
    department_id: PydanticObjectId | None = None
    email: str | None = None
    eligible_course_ids: list[PydanticObjectId] | None = None

    @field_validator("employee_code", mode="before")
    @classmethod
    def normalize_employee_code(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().casefold()
        return normalized or None

    class Settings:
        name = "faculty"
        indexes = [
            IndexModel(
                [("employee_code", ASCENDING)],
                unique=True,
                name="uq_faculty_employee_code",
            ),
            IndexModel(
                [("email", ASCENDING)],
                unique=True,
                partialFilterExpression={"email": {"$type": "string"}},
                name="uq_faculty_email_when_present",
            ),
            IndexModel(
                [("department_id", ASCENDING), ("is_active", ASCENDING)],
                name="ix_faculty_department_active",
            ),
        ]


class Room(AuditedMongoDocument):
    room_identity_key: str = Field(min_length=1)
    room_code: str = Field(min_length=1)
    room_type: RoomType
    capacity: int = Field(gt=0)
    default_allocation_policy: AllocationPolicy
    is_active: bool = True
    campus_code: str | None = None
    building_code: str | None = None
    department_id: PydanticObjectId | None = None
    features: list[str] = Field(default_factory=list)

    @field_validator("room_identity_key", mode="before")
    @classmethod
    def normalize_identity_key(cls, value: str) -> str:
        return value.strip().casefold()

    @field_validator("room_code", mode="before")
    @classmethod
    def normalize_room_code(cls, value: str) -> str:
        return value.strip().upper()

    class Settings:
        name = "rooms"
        indexes = [
            IndexModel(
                [("room_identity_key", ASCENDING)],
                unique=True,
                name="uq_room_identity_key",
            ),
            IndexModel(
                [("department_id", ASCENDING), ("is_active", ASCENDING)],
                name="ix_rooms_department_active",
            ),
        ]


class SharedResource(AuditedMongoDocument):
    resource_identity_key: str = Field(min_length=1)
    resource_code: str = Field(min_length=1)
    resource_type: str = Field(min_length=1)
    is_active: bool = True
    description: str | None = None
    default_allocation_policy: AllocationPolicy | None = None

    @field_validator("resource_identity_key", mode="before")
    @classmethod
    def normalize_identity_key(cls, value: str) -> str:
        return value.strip().casefold()

    @field_validator("resource_code", mode="before")
    @classmethod
    def normalize_resource_code(cls, value: str) -> str:
        return value.strip().upper()

    class Settings:
        name = "shared_resources"
        indexes = [
            IndexModel(
                [("resource_identity_key", ASCENDING)],
                unique=True,
                name="uq_shared_resource_identity_key",
            )
        ]


class RoomAllocation(AuditedMongoDocument):
    room_id: PydanticObjectId
    academic_term_id: PydanticObjectId
    allocation_key: str = Field(min_length=1)
    scope_key: str = Field(min_length=1)
    allocation_policy: AllocationPolicy
    weekdays: list[Weekday]
    start_minute: int = Field(ge=0, lt=1440)
    end_minute: int = Field(gt=0, le=1440)
    status: ActiveStatus = ActiveStatus.ACTIVE
    revision: int = Field(default=1, ge=1)
    department_id: PydanticObjectId | None = None
    allowed_department_ids: list[PydanticObjectId] | None = None
    allowed_semester_numbers: list[int] | None = None
    allowed_section_ids: list[PydanticObjectId] | None = None
    effective_start_date: date | None = None
    effective_end_date: date | None = None
    source_import_id: PydanticObjectId | None = None

    @field_validator("weekdays")
    @classmethod
    def validate_days(cls, value: list[Weekday]) -> list[Weekday]:
        return validate_weekdays(value)

    @model_validator(mode="after")
    def validate_allocation(self) -> "RoomAllocation":
        if self.start_minute >= self.end_minute:
            raise ValueError("An allocation must end after it starts.")
        validate_effective_dates(
            self.effective_start_date, self.effective_end_date
        )
        if self.allocation_policy == AllocationPolicy.DEPARTMENT_EXCLUSIVE:
            if self.department_id is None:
                raise ValueError("Department-exclusive allocations require department_id.")
            if self.allowed_department_ids:
                raise ValueError(
                    "Exclusive allocations cannot also specify allowed departments."
                )
        if self.allowed_semester_numbers is not None and any(
            semester <= 0 for semester in self.allowed_semester_numbers
        ):
            raise ValueError("Allowed semester numbers must be positive.")
        return self

    class Settings:
        name = "room_allocations"
        indexes = [
            IndexModel(
                [
                    ("room_id", ASCENDING),
                    ("academic_term_id", ASCENDING),
                    ("allocation_key", ASCENDING),
                ],
                unique=True,
                partialFilterExpression={"status": "active"},
                name="uq_active_room_allocation_key",
            ),
            IndexModel(
                [
                    ("room_id", ASCENDING),
                    ("academic_term_id", ASCENDING),
                    ("status", ASCENDING),
                    ("weekdays", ASCENDING),
                    ("start_minute", ASCENDING),
                ],
                name="ix_room_allocation_overlap_lookup",
            ),
            IndexModel(
                [
                    ("scope_key", ASCENDING),
                    ("academic_term_id", ASCENDING),
                    ("status", ASCENDING),
                ],
                name="ix_room_allocation_scope",
            ),
        ]


class FacultyAvailability(AuditedMongoDocument):
    faculty_id: PydanticObjectId
    academic_term_id: PydanticObjectId
    availability_key: str = Field(min_length=1)
    availability_type: AvailabilityType
    weekdays: list[Weekday]
    start_minute: int = Field(ge=0, lt=1440)
    end_minute: int = Field(gt=0, le=1440)
    status: ActiveStatus = ActiveStatus.ACTIVE
    revision: int = Field(default=1, ge=1)
    effective_start_date: date | None = None
    effective_end_date: date | None = None
    source_import_id: PydanticObjectId | None = None
    notes: str | None = None

    @field_validator("weekdays")
    @classmethod
    def validate_days(cls, value: list[Weekday]) -> list[Weekday]:
        return validate_weekdays(value)

    @model_validator(mode="after")
    def validate_availability(self) -> "FacultyAvailability":
        if self.start_minute >= self.end_minute:
            raise ValueError("An availability interval must end after it starts.")
        validate_effective_dates(
            self.effective_start_date, self.effective_end_date
        )
        return self

    class Settings:
        name = "faculty_availability"
        indexes = [
            IndexModel(
                [
                    ("faculty_id", ASCENDING),
                    ("academic_term_id", ASCENDING),
                    ("availability_key", ASCENDING),
                ],
                unique=True,
                partialFilterExpression={"status": "active"},
                name="uq_active_faculty_availability_key",
            ),
            IndexModel(
                [
                    ("faculty_id", ASCENDING),
                    ("academic_term_id", ASCENDING),
                    ("status", ASCENDING),
                    ("availability_type", ASCENDING),
                    ("weekdays", ASCENDING),
                    ("start_minute", ASCENDING),
                ],
                name="ix_faculty_availability_lookup",
            ),
        ]


FACULTY_AVAILABILITY_DEFAULT_CONSTRAINT = "FACULTY_AVAILABILITY_DEFAULT"


class SchedulingConstraint(AuditedMongoDocument):
    constraint_code: str = Field(min_length=1)
    scope_type: ScopeType
    scope_key: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    strength: str = Field(min_length=1)
    parameters: dict[str, object] = Field(default_factory=dict)
    faculty_availability_default: FacultyAvailabilityDefaultPolicy | None = None
    status: ActiveStatus = ActiveStatus.ACTIVE
    revision: int = Field(default=1, ge=1)
    scope_id: PydanticObjectId | None = None
    effective_term_id: PydanticObjectId | None = None
    weight: float | None = Field(default=None, ge=0)
    description: str | None = None

    @field_validator("constraint_code", mode="before")
    @classmethod
    def normalize_constraint_code(cls, value: str) -> str:
        return value.strip().upper()

    @model_validator(mode="after")
    def validate_scope(self) -> "SchedulingConstraint":
        if self.scope_type == ScopeType.INSTITUTION:
            if self.scope_id is not None or self.scope_key != "institution":
                raise ValueError(
                    "Institution constraints must use scope_key='institution' "
                    "and omit scope_id."
                )
        elif self.scope_id is None:
            raise ValueError("Non-institution constraints require scope_id.")
        is_availability_default = (
            self.constraint_code == FACULTY_AVAILABILITY_DEFAULT_CONSTRAINT
        )
        if is_availability_default:
            if (
                self.scope_type != ScopeType.INSTITUTION
                or self.scope_id is not None
                or self.effective_term_id is not None
            ):
                raise ValueError(
                    "The faculty availability default must be institution-wide "
                    "and have no effective term."
                )
            if (
                self.status == ActiveStatus.ACTIVE
                and self.faculty_availability_default is None
            ):
                raise ValueError(
                    "An active faculty availability default must specify a policy."
                )
        elif self.faculty_availability_default is not None:
            raise ValueError(
                "faculty_availability_default is valid only for the "
                "FACULTY_AVAILABILITY_DEFAULT constraint."
            )
        return self

    class Settings:
        name = "scheduling_constraints"
        indexes = [
            IndexModel(
                [
                    ("constraint_code", ASCENDING),
                    ("scope_key", ASCENDING),
                    ("effective_term_id", ASCENDING),
                ],
                unique=True,
                partialFilterExpression={"effective_term_id": {"$type": "objectId"}},
                name="uq_constraint_code_scope_term",
            ),
            IndexModel(
                [
                    ("constraint_code", ASCENDING),
                    ("scope_key", ASCENDING),
                ],
                unique=True,
                partialFilterExpression={"effective_term_id": None},
                name="uq_constraint_code_scope_without_term",
            ),
            IndexModel(
                [
                    ("scope_key", ASCENDING),
                    ("status", ASCENDING),
                    ("effective_term_id", ASCENDING),
                ],
                name="ix_constraints_scope_status_term",
            ),
        ]


class SharedResourceAllocation(MongoDocument):
    """Future extension point for detailed non-room resource allocations."""

    resource_id: PydanticObjectId
    academic_term_id: PydanticObjectId
    allocation_key: str = Field(min_length=1)
    scope_key: str = Field(min_length=1)
    weekdays: list[Weekday]
    start_minute: int = Field(ge=0, lt=1440)
    end_minute: int = Field(gt=0, le=1440)
    status: ActiveStatus = ActiveStatus.ACTIVE
    revision: int = Field(default=1, ge=1)
    department_id: PydanticObjectId | None = None
    allowed_section_ids: list[PydanticObjectId] | None = None
    allowed_semester_numbers: list[int] | None = None
    effective_start_date: date | None = None
    effective_end_date: date | None = None
    source_import_id: PydanticObjectId | None = None

    @field_validator("weekdays")
    @classmethod
    def validate_days(cls, value: list[Weekday]) -> list[Weekday]:
        return validate_weekdays(value)

    @model_validator(mode="after")
    def validate_interval(self) -> "SharedResourceAllocation":
        if self.start_minute >= self.end_minute:
            raise ValueError("An allocation must end after it starts.")
        validate_effective_dates(
            self.effective_start_date, self.effective_end_date
        )
        return self

    class Settings:
        name = "shared_resource_allocations"
        indexes = [
            IndexModel(
                [
                    ("resource_id", ASCENDING),
                    ("academic_term_id", ASCENDING),
                    ("allocation_key", ASCENDING),
                ],
                unique=True,
                partialFilterExpression={"status": "active"},
                name="uq_active_shared_resource_allocation_key",
            ),
            IndexModel(
                [
                    ("resource_id", ASCENDING),
                    ("academic_term_id", ASCENDING),
                    ("status", ASCENDING),
                    ("weekdays", ASCENDING),
                    ("start_minute", ASCENDING),
                ],
                name="ix_shared_resource_allocation_lookup",
            ),
        ]

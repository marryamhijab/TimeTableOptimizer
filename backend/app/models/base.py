"""Shared types, enums, and validation helpers for MongoDB documents."""

from datetime import date, datetime, timezone
from enum import StrEnum
from typing import Any

from beanie import Document
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def utc_now() -> datetime:
    """Return the current UTC time as a timezone-aware value."""
    return datetime.now(timezone.utc)


class MongoDocument(Document):
    """Base document with consistent validation and UTC timestamp handling."""

    model_config = ConfigDict(
        arbitrary_types_allowed=True,
        populate_by_name=True,
        validate_assignment=True,
    )

    @field_validator("*", mode="after")
    @classmethod
    def normalize_utc_datetimes(cls, value: Any) -> Any:
        if isinstance(value, datetime):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("Datetime values must include a timezone.")
            return value.astimezone(timezone.utc)
        return value


class ValueModel(BaseModel):
    """Base for embedded, strongly validated values."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class ActorType(StrEnum):
    SYSTEM = "system"
    USER = "user"


class ActorIdentity(ValueModel):
    actor_type: ActorType
    actor_id: str = Field(min_length=1)

    @model_validator(mode="after")
    def enforce_system_identity(self) -> "ActorIdentity":
        if self.actor_type == ActorType.SYSTEM and self.actor_id != "timetable_optimizer":
            raise ValueError("The system actor ID must be 'timetable_optimizer'.")
        return self


def system_actor() -> ActorIdentity:
    return ActorIdentity(actor_type=ActorType.SYSTEM, actor_id="timetable_optimizer")


class AuditedMongoDocument(MongoDocument):
    """Mutable catalog record with a minimal UTC/system audit trail."""

    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    created_by: ActorIdentity = Field(default_factory=system_actor)
    updated_by: ActorIdentity = Field(default_factory=system_actor)

    @model_validator(mode="after")
    def validate_audit_timestamps(self) -> "AuditedMongoDocument":
        if self.updated_at < self.created_at:
            raise ValueError("updated_at cannot precede created_at.")
        return self


class Weekday(StrEnum):
    MONDAY = "monday"
    TUESDAY = "tuesday"
    WEDNESDAY = "wednesday"
    THURSDAY = "thursday"
    FRIDAY = "friday"
    SATURDAY = "saturday"
    SUNDAY = "sunday"


class AcademicTermStatus(StrEnum):
    PLANNED = "planned"
    ACTIVE = "active"
    COMPLETED = "completed"
    ARCHIVED = "archived"


class ActiveStatus(StrEnum):
    ACTIVE = "active"
    INACTIVE = "inactive"


class RoomType(StrEnum):
    CLASSROOM = "classroom"
    LABORATORY = "laboratory"
    HALL = "hall"
    OTHER = "other"


class AllocationPolicy(StrEnum):
    SHARED = "shared"
    DEPARTMENT_EXCLUSIVE = "department_exclusive"


class AvailabilityType(StrEnum):
    """Unavailable windows take precedence when availability is evaluated."""

    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"


class FacultyAvailabilityDefaultPolicy(StrEnum):
    """Institutional fallback used only when no explicit window decides."""

    AVAILABLE_UNLESS_BLOCKED = "available_unless_blocked"
    UNAVAILABLE_UNLESS_ALLOWED = "unavailable_unless_allowed"


class ScopeType(StrEnum):
    INSTITUTION = "institution"
    DEPARTMENT = "department"
    PROGRAM = "program"
    SECTION = "section"
    COURSE = "course"
    FACULTY = "faculty"
    ROOM = "room"
    RESOURCE = "resource"
    TIMETABLE = "timetable"


class MeetingRequirement(ValueModel):
    component_code: str = Field(min_length=1)
    weekly_meetings: int = Field(gt=0)
    duration_minutes: int = Field(gt=0, le=1440)
    required_room_type: RoomType | None = None
    required_features: list[str] = Field(default_factory=list)

    @field_validator("component_code", mode="before")
    @classmethod
    def normalize_component_code(cls, value: str) -> str:
        return value.strip().upper()


class TimeWindow(ValueModel):
    start_minute: int = Field(ge=0, lt=1440)
    end_minute: int = Field(gt=0, le=1440)

    @model_validator(mode="after")
    def validate_order(self) -> "TimeWindow":
        if self.start_minute >= self.end_minute:
            raise ValueError("A time window must end after it starts.")
        return self


class DateRange(ValueModel):
    start_date: date
    end_date: date

    @model_validator(mode="after")
    def validate_order(self) -> "DateRange":
        if self.start_date > self.end_date:
            raise ValueError("The start date must not follow the end date.")
        return self


def validate_weekdays(value: list[Weekday]) -> list[Weekday]:
    if not value:
        raise ValueError("At least one weekday is required.")
    if len(value) != len(set(value)):
        raise ValueError("Weekdays must not contain duplicates.")
    return value


def validate_effective_dates(
    start_date: date | None, end_date: date | None
) -> None:
    if start_date is not None and end_date is not None and start_date > end_date:
        raise ValueError("The effective start date must not follow the end date.")


def validate_component_requirements(
    requirements: list[MeetingRequirement],
) -> list[MeetingRequirement]:
    component_codes = [item.component_code for item in requirements]
    if len(component_codes) != len(set(component_codes)):
        raise ValueError("Meeting component codes must be unique per offering.")
    if not requirements:
        raise ValueError("At least one meeting requirement is required.")
    return requirements

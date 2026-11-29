"""HTTP request and response schemas for timetable alternative generation."""

from typing import Annotated, Literal

from pydantic import Field, model_validator

from app.schemas.generation import GenerationSchema, GenerationScopeRequest


class GenerationAPIOptions(GenerationSchema):
    alternative_limit: Annotated[int, Field(ge=1, le=100, strict=True)] = 10
    overall_time_budget_seconds: Annotated[
        float,
        Field(
            gt=0,
            le=120,
            allow_inf_nan=False,
            strict=True,
        ),
    ] = 30.0
    per_attempt_time_limit_seconds: Annotated[
        float,
        Field(
            gt=0,
            le=120,
            allow_inf_nan=False,
            strict=True,
        ),
    ] = 5.0

    @model_validator(mode="after")
    def per_attempt_must_fit_overall_budget(self) -> "GenerationAPIOptions":
        if self.per_attempt_time_limit_seconds > self.overall_time_budget_seconds:
            raise ValueError(
                "per_attempt_time_limit_seconds must not exceed "
                "overall_time_budget_seconds."
            )
        return self


class GenerationAlternativesRequest(GenerationSchema):
    scope: GenerationScopeRequest
    options: GenerationAPIOptions = Field(
        default_factory=GenerationAPIOptions
    )


GenerationAPIStatus = Literal[
    "completed",
    "infeasible",
    "time_limit",
    "unknown",
    "model_invalid",
    "configuration_error",
]

GenerationAPIStage = Literal[
    "snapshot",
    "input",
    "candidates",
    "alternatives",
    "scoring",
]


class GenerationAssignmentResponse(GenerationSchema):
    meeting_key: str
    offering_id: str
    section_id: str
    course_id: str
    component_code: str
    weekly_meeting_index: int
    weekday: str
    start_minute: int
    end_minute: int
    instructor_id: str
    room_id: str


class GenerationScoreBreakdownResponse(GenerationSchema):
    constraint_id: str
    kind: str
    scope_key: str
    raw_penalty: int
    normalized_weight: int
    contribution: int


class GenerationAlternativeScoreResponse(GenerationSchema):
    total_penalty: int
    breakdown: list[GenerationScoreBreakdownResponse]


class GenerationAlternativeResponse(GenerationSchema):
    alternative_id: str
    rank: int | None
    score: GenerationAlternativeScoreResponse | None
    assignments: list[GenerationAssignmentResponse]


class GenerationSearchAttemptResponse(GenerationSchema):
    attempt_number: int
    status: str
    wall_time_seconds: float
    alternative_index: int | None


class GenerationSearchResponse(GenerationSchema):
    stop_reason: str
    alternatives_generated: int
    requested_limit_reached: bool
    search_space_exhausted: bool
    time_budget_exhausted: bool
    time_budget_expired: bool
    attempts: list[GenerationSearchAttemptResponse]


class GenerationStageTimingResponse(GenerationSchema):
    stage: GenerationAPIStage
    elapsed_seconds: float


class GenerationExecutionResponse(GenerationSchema):
    total_elapsed_seconds: float
    stage_timings: list[GenerationStageTimingResponse]
    meeting_count: int | None
    candidate_count: int
    alternatives_generated: int
    search_attempt_count: int


class GenerationAlternativesResponse(GenerationSchema):
    status: GenerationAPIStatus
    snapshot_hash: str
    confirmed_snapshot_id: str | None = None
    allocation_content_sha256: str | None = None
    alternatives: list[GenerationAlternativeResponse]
    search: GenerationSearchResponse | None
    execution: GenerationExecutionResponse
    failure_stage: GenerationAPIStage | None
    error_summary: str | None
    error_details: list[str] = Field(default_factory=list)


class SemesterOffDayPreference(GenerationSchema):
    semester_number: int = Field(ge=1, strict=True)
    off_day_count: int = Field(ge=0, strict=True)


class OffDayAdjustmentSemestersResponse(GenerationSchema):
    confirmed_snapshot_id: str
    snapshot_hash: str
    working_weekdays: list[str]
    semesters: list[int]
    maximum_off_day_count: int = Field(ge=0)


class OffDayAdjustmentRequest(GenerationSchema):
    scope: GenerationScopeRequest
    generation_run_id: str | None = None
    generation_snapshot_hash: str = Field(min_length=64, max_length=64)
    allocation_content_sha256: str = Field(min_length=64, max_length=64)
    alternative_id: str = Field(min_length=64, max_length=64)
    selected_alternative_assignments: list[GenerationAssignmentResponse] = Field(
        min_length=1
    )
    semester_preferences: list[SemesterOffDayPreference] = Field(min_length=1)
    time_limit_seconds: float = Field(
        default=30.0,
        gt=0,
        le=120,
        allow_inf_nan=False,
        strict=True,
    )

    @model_validator(mode="after")
    def validate_preferences_are_unique(self) -> "OffDayAdjustmentRequest":
        semesters = [
            item.semester_number for item in self.semester_preferences
        ]
        if len(semesters) != len(set(semesters)):
            raise ValueError("Semester off-day preferences must not contain duplicates.")
        return self


class SemesterActualOffDays(GenerationSchema):
    semester_number: int = Field(ge=1)
    off_day_count: int = Field(ge=0)
    off_weekdays: list[str]


class OffDayAdjustmentResponse(GenerationSchema):
    timetable_id: str
    timetable_code: str
    original_version_id: str
    adjusted_version_id: str
    original_version_number: int
    adjusted_version_number: int
    confirmed_snapshot_id: str
    allocation_content_sha256: str
    generation_snapshot_hash: str
    original_content_sha256: str
    adjusted_content_sha256: str
    meeting_count: int = Field(ge=1)
    candidate_count: int = Field(ge=0)
    elapsed_seconds: float = Field(ge=0)
    semester_off_days: list[SemesterActualOffDays]
    assignments: list[GenerationAssignmentResponse]


class TimetableVersionEntryResponse(GenerationSchema):
    entry_key: str
    course_offering_id: str
    section_id: str
    component_code: str
    semester_number: int | None = Field(default=None, ge=1)
    meeting_index: int
    day_of_week: str
    start_minute: int
    end_minute: int
    faculty_ids: list[str]
    room_id: str | None


class OffDayAdjustmentVersionResponse(GenerationSchema):
    timetable_id: str
    timetable_code: str
    version_id: str
    version_number: int
    change_type: str
    parent_version_id: str | None
    source_version_id: str | None
    snapshot_hash: str
    entry_count: int
    confirmed_snapshot_id: str
    allocation_content_sha256: str
    generation_snapshot_hash: str
    semester_off_days: list[SemesterActualOffDays]
    entries: list[TimetableVersionEntryResponse]

"""Pure in-memory candidate generation for Phase 2."""

from dataclasses import dataclass
from typing import Iterable

from app.services.generation.solver.exceptions import (
    SolverCandidateConfigurationError,
    SolverCandidateInfeasibleError,
)
from app.services.generation.solver.input import (
    ClassMeetingInput,
    GenerationSolverInput,
    SchedulingConstraintInput,
)


OPERATING_HOURS_KINDS = frozenset({
    "university_operating_hours",
    "operating_hours",
})
SLOT_GRANULARITY_KINDS = frozenset({
    "slot_granularity",
    "time_slot_granularity",
})


@dataclass(frozen=True, slots=True)
class OperatingHours:
    weekdays: tuple[str, ...]
    start_minute: int
    end_minute: int


@dataclass(frozen=True, slots=True)
class MeetingCandidate:
    meeting_key: str
    weekday: str
    start_minute: int
    end_minute: int
    instructor_id: str
    room_id: str


@dataclass(frozen=True, slots=True)
class MeetingCandidateSet:
    meeting_key: str
    candidates: tuple[MeetingCandidate, ...]


@dataclass(frozen=True, slots=True)
class CandidateGenerationResult:
    meeting_candidates: tuple[MeetingCandidateSet, ...]


def _minutes(value: object, *, field: str) -> int:
    if isinstance(value, str):
        parts = value.strip().split(":")
        if len(parts) != 2:
            raise SolverCandidateConfigurationError(
                f"{field} must be a minute integer or HH:MM."
            )
        try:
            hour = int(parts[0])
            minute = int(parts[1])
        except ValueError as exc:
            raise SolverCandidateConfigurationError(
                f"{field} must be a minute integer or HH:MM."
            ) from exc
        if not 0 <= hour <= 23 or not 0 <= minute <= 59:
            raise SolverCandidateConfigurationError(
                f"{field} contains an invalid HH:MM value."
            )
        value = hour * 60 + minute
    if isinstance(value, bool) or not isinstance(value, int):
        raise SolverCandidateConfigurationError(
            f"{field} must be a minute integer or HH:MM."
        )
    if not 0 <= value < 1440:
        raise SolverCandidateConfigurationError(
            f"{field} must be between 0 and 1439 minutes."
        )
    return value


def _scope_priority(constraint: SchedulingConstraintInput) -> int:
    return {
        "institution": 0,
        "department": 1,
        "program": 2,
        "section": 3,
        "course": 4,
        "faculty": 5,
        "room": 6,
        "resource": 5,
    }.get(constraint.scope_type, -1)


def _constraint_applies(
    constraint: SchedulingConstraintInput,
    solver_input: GenerationSolverInput,
) -> bool:
    if constraint.status != "active":
        return False
    if (
        constraint.effective_term_id is not None
        and constraint.effective_term_id != solver_input.academic_term_id
    ):
        return False
    if constraint.scope_type == "institution":
        return True
    if constraint.scope_type == "department":
        return constraint.scope_id == solver_input.department_id
    if constraint.scope_type == "section":
        return constraint.scope_id in {
            section.section_id for section in solver_input.sections
        }
    if constraint.scope_type == "program":
        return constraint.scope_id in {
            section.program_id for section in solver_input.sections
        }
    if constraint.scope_type == "course":
        return constraint.scope_id in {
            meeting.course_id for meeting in solver_input.meetings
        }
    if constraint.scope_type == "faculty":
        return constraint.scope_id in {
            faculty.faculty_id for faculty in solver_input.faculty
        }
    if constraint.scope_type == "room":
        return constraint.scope_id in {
            room.room_id for room in solver_input.rooms
        }
    return False


def _constraint_kind(constraint: SchedulingConstraintInput) -> str:
    if constraint.kind in OPERATING_HOURS_KINDS | SLOT_GRANULARITY_KINDS:
        return constraint.kind
    code = constraint.constraint_code.upper()
    if code in {"UNIVERSITY_OPERATING_HOURS", "OPERATING_HOURS"}:
        return "operating_hours"
    if code in {"SLOT_GRANULARITY", "TIME_SLOT_GRANULARITY"}:
        return "slot_granularity"
    if constraint.kind == "faculty_availability_default":
        return constraint.kind
    return constraint.kind


def _select_most_specific(
    constraints: Iterable[SchedulingConstraintInput],
    *,
    solver_input: GenerationSolverInput,
) -> SchedulingConstraintInput:
    applicable = [
        constraint
        for constraint in constraints
        if _constraint_applies(constraint, solver_input)
    ]
    if not applicable:
        raise SolverCandidateConfigurationError(
            "No applicable configuration constraint is present."
        )
    highest_priority = max(_scope_priority(item) for item in applicable)
    selected = [
        item for item in applicable
        if _scope_priority(item) == highest_priority
    ]
    if len(selected) != 1:
        raise SolverCandidateConfigurationError(
            "Ambiguous most-specific scheduling constraints for the same scope."
        )
    return selected[0]


def _operating_hours(
    solver_input: GenerationSolverInput,
) -> OperatingHours:
    matches = [
        constraint
        for constraint in solver_input.scheduling_constraints
        if constraint.status == "active"
        and _constraint_kind(constraint) in OPERATING_HOURS_KINDS
        and _constraint_applies(constraint, solver_input)
    ]
    if not matches:
        raise SolverCandidateConfigurationError(
            "University operating hours are missing. Candidate generation requires "
            "an explicit operating-hours scheduling constraint."
        )
    constraint = _select_most_specific(matches, solver_input=solver_input)
    if constraint.strength.lower() != "hard":
        raise SolverCandidateConfigurationError(
            "University operating hours must be a hard scheduling constraint."
        )

    weekdays = constraint.parameters.get("weekdays")
    if (
        not isinstance(weekdays, (list, tuple))
        or not weekdays
        or not all(isinstance(day, str) for day in weekdays)
    ):
        raise SolverCandidateConfigurationError(
            "Operating-hours parameters must include a non-empty weekdays list."
        )
    normalized_weekdays = tuple(dict.fromkeys(
        day.strip().lower() for day in weekdays
    ))
    valid_weekdays = {
        "monday", "tuesday", "wednesday",
        "thursday", "friday", "saturday", "sunday",
    }
    if not set(normalized_weekdays).issubset(valid_weekdays):
        raise SolverCandidateConfigurationError(
            "Operating-hours weekdays contain an invalid weekday."
        )

    for required in ("start_minute", "end_minute"):
        if required not in constraint.parameters:
            raise SolverCandidateConfigurationError(
                f"Operating-hours parameters must include {required}."
            )
    start_minute = _minutes(
        constraint.parameters["start_minute"],
        field="Operating-hours start_minute",
    )
    end_minute = _minutes(
        constraint.parameters["end_minute"],
        field="Operating-hours end_minute",
    )
    if start_minute >= end_minute:
        raise SolverCandidateConfigurationError(
            "Operating-hours end_minute must be after start_minute."
        )
    return OperatingHours(
        weekdays=normalized_weekdays,
        start_minute=start_minute,
        end_minute=end_minute,
    )


def _slot_granularity(
    solver_input: GenerationSolverInput,
) -> int:
    matches = [
        constraint
        for constraint in solver_input.scheduling_constraints
        if constraint.status == "active"
        and _constraint_kind(constraint) in SLOT_GRANULARITY_KINDS
        and _constraint_applies(constraint, solver_input)
    ]
    if not matches:
        raise SolverCandidateConfigurationError(
            "Slot granularity is missing. Candidate generation requires an explicit "
            "time-slot granularity scheduling constraint."
        )
    constraint = _select_most_specific(matches, solver_input=solver_input)
    if constraint.strength.lower() != "hard":
        raise SolverCandidateConfigurationError(
            "Slot granularity must be a hard scheduling constraint."
        )
    value = constraint.parameters.get(
        "granularity_minutes",
        constraint.parameters.get("slot_granularity_minutes"),
    )
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise SolverCandidateConfigurationError(
            "Slot-granularity parameters must include a positive "
            "granularity_minutes integer."
        )
    return value


def _check_unknown_hard_constraints(
    solver_input: GenerationSolverInput,
) -> None:
    known = (
        OPERATING_HOURS_KINDS
        | SLOT_GRANULARITY_KINDS
        | frozenset({"faculty_availability_default"})
    )
    unknown = [
        constraint
        for constraint in solver_input.scheduling_constraints
        if constraint.status == "active"
        and _constraint_applies(constraint, solver_input)
        and constraint.strength.lower() == "hard"
        and _constraint_kind(constraint) not in known
    ]
    if unknown:
        kinds = ", ".join(sorted({
            constraint.kind or constraint.constraint_code
            for constraint in unknown
        }))
        raise SolverCandidateConfigurationError(
            f"Unsupported applicable hard scheduling constraint(s): {kinds}. "
            "Candidate generation refuses to silently relax them."
        )


def _faculty_available(
    solver_input: GenerationSolverInput,
    *,
    faculty_id: str,
    weekday: str,
    start_minute: int,
    end_minute: int,
) -> bool:
    relevant = [
        record
        for record in solver_input.faculty_availability
        if record.status == "active"
        and record.faculty_id == faculty_id
        and record.academic_term_id == solver_input.academic_term_id
        and weekday in record.weekdays
        and (
            record.effective_start_date is None
            or record.effective_start_date <= solver_input.academic_term_end_date
        )
        and (
            record.effective_end_date is None
            or record.effective_end_date >= solver_input.academic_term_start_date
        )
    ]
    overlapping_unavailable = any(
        record.availability_type == "unavailable"
        and record.start_minute < end_minute
        and start_minute < record.end_minute
        for record in relevant
    )
    if overlapping_unavailable:
        return False

    available_windows = sorted(
        (
            record.start_minute,
            record.end_minute,
        )
        for record in relevant
        if record.availability_type == "available"
        and record.start_minute < record.end_minute
    )
    if available_windows:
        covered_until = start_minute
        for window_start, window_end in available_windows:
            if window_end <= covered_until:
                continue
            if window_start > covered_until:
                break
            covered_until = max(covered_until, window_end)
            if covered_until >= end_minute:
                return True
        return False

    if solver_input.faculty_availability_default == "available_unless_blocked":
        return True
    if solver_input.faculty_availability_default == "unavailable_unless_allowed":
        return False
    return False


def _room_compatible(
    solver_input: GenerationSolverInput,
    meeting: ClassMeetingInput,
    room: object,
    *,
    weekday: str,
    start_minute: int,
    end_minute: int,
) -> bool:
    if not room.is_active:
        return False
    if room.capacity is None:
        return False
    enrollment = meeting.room_requirements.expected_enrollment
    if enrollment is not None:
        if room.capacity < enrollment:
            return False
    else:
        return False

    required_type = meeting.room_requirements.required_room_type
    if required_type is not None:
        if room.room_type != required_type:
            return False
    elif meeting.room_requirements.allowed_room_types:
        if room.room_type not in meeting.room_requirements.allowed_room_types:
            return False
    if not set(meeting.room_requirements.required_features).issubset(
        set(room.features)
    ):
        return False
    if (
        meeting.allowed_room_ids is not None
        and room.room_id not in meeting.allowed_room_ids
    ):
        return False
    if meeting.fixed_room_id is not None and room.room_id != meeting.fixed_room_id:
        return False

    matching_allocations = [
        allocation
        for allocation in solver_input.room_allocations
        if allocation.room_id == room.room_id
        and allocation.academic_term_id == solver_input.academic_term_id
    ]
    if not matching_allocations:
        return False

    for allocation in matching_allocations:
        if not allocation.applies_to_scope(
            academic_term_id=solver_input.academic_term_id,
            department_id=solver_input.department_id,
            semester_number=(
                meeting.semester_number
                if meeting.semester_number is not None
                else solver_input.semester_number
            ),
            section_ids=(meeting.section_id,),
            term_start_date=solver_input.academic_term_start_date,
            term_end_date=solver_input.academic_term_end_date,
        ):
            continue
        if weekday not in allocation.weekdays:
            continue
        if allocation.start_minute > start_minute:
            continue
        if allocation.end_minute < end_minute:
            continue
        return True
    return False


class MeetingCandidateGenerator:
    """Generate pure in-memory meeting candidates."""

    def working_weekdays(
        self,
        solver_input: GenerationSolverInput,
    ) -> tuple[str, ...]:
        operating_hours = _operating_hours(solver_input)
        if solver_input.confirmed_working_weekdays is None:
            return operating_hours.weekdays
        snapshot_weekdays = set(solver_input.confirmed_working_weekdays)
        weekdays = tuple(
            weekday
            for weekday in operating_hours.weekdays
            if weekday in snapshot_weekdays
        )
        if not weekdays:
            raise SolverCandidateConfigurationError(
                "The confirmed snapshot working weekdays do not overlap "
                "the configured university operating days."
            )
        return weekdays

    def generate(
        self,
        solver_input: GenerationSolverInput,
    ) -> CandidateGenerationResult:
        _check_unknown_hard_constraints(solver_input)
        operating_hours = _operating_hours(solver_input)
        if solver_input.confirmed_working_weekdays is not None:
            weekdays = self.working_weekdays(solver_input)
            operating_hours = OperatingHours(
                weekdays=weekdays,
                start_minute=operating_hours.start_minute,
                end_minute=operating_hours.end_minute,
            )
        granularity = _slot_granularity(solver_input)

        faculty_by_id = {
            faculty.faculty_id: faculty
            for faculty in solver_input.faculty
        }
        result_sets: list[MeetingCandidateSet] = []
        infeasible_meetings: list[str] = []

        for meeting in solver_input.meetings:
            if meeting.instructor_assignment_semantics == "eligible_choices":
                instructor_ids = meeting.eligible_instructor_ids
            elif meeting.instructor_assignment_semantics == "unresolved_offering_instructor_assignment":
                if len(meeting.eligible_instructor_ids) > 1:
                    raise SolverCandidateConfigurationError(
                        f"{meeting.meeting_key}: multiple offering instructor_ids "
                        "have unresolved assignment semantics; the existing CourseOffering "
                        "model does not establish whether they teach together or are choices."
                    )
                instructor_ids = meeting.eligible_instructor_ids
            else:
                raise SolverCandidateConfigurationError(
                    f"{meeting.meeting_key}: unsupported instructor assignment semantics "
                    f"{meeting.instructor_assignment_semantics!r}."
                )

            if not instructor_ids:
                infeasible_meetings.append(
                    f"{meeting.meeting_key}: no eligible instructor IDs"
                )
                result_sets.append(MeetingCandidateSet(meeting.meeting_key, ()))
                continue

            candidates: list[MeetingCandidate] = []
            if (
                meeting.fixed_start_minute is not None
                and meeting.fixed_end_minute is not None
                and meeting.fixed_end_minute - meeting.fixed_start_minute
                != meeting.required_duration_minutes
            ):
                infeasible_meetings.append(
                    f"{meeting.meeting_key}: fixed timing conflicts with the required duration"
                )
                result_sets.append(MeetingCandidateSet(meeting.meeting_key, ()))
                continue
            if (
                meeting.fixed_room_id is not None
                and meeting.fixed_room_id not in {
                    room.room_id for room in solver_input.rooms
                }
            ):
                raise SolverCandidateConfigurationError(
                    f"{meeting.meeting_key}: its specific room is not in the active generation scope."
                )
            for instructor_id in instructor_ids:
                instructor = faculty_by_id.get(instructor_id)
                if (
                    instructor is None
                    or not instructor.is_active
                    or (
                        instructor.eligible_course_ids is not None
                        and meeting.course_id not in instructor.eligible_course_ids
                    )
                ):
                    continue

                for weekday in operating_hours.weekdays:
                    if (
                        meeting.fixed_weekday is not None
                        and weekday != meeting.fixed_weekday
                    ):
                        continue
                    last_start = (
                        operating_hours.end_minute
                        - meeting.required_duration_minutes
                    )
                    if meeting.fixed_start_minute is None:
                        start_times = range(
                            operating_hours.start_minute,
                            last_start + 1,
                            granularity,
                        )
                    else:
                        start_times = (meeting.fixed_start_minute,)
                    for start_minute in start_times:
                        if (
                            start_minute < operating_hours.start_minute
                            or start_minute > last_start
                        ):
                            continue
                        if (
                            start_minute - operating_hours.start_minute
                        ) % granularity:
                            continue
                        end_minute = (
                            start_minute
                            + meeting.required_duration_minutes
                        )
                        if end_minute > operating_hours.end_minute:
                            continue
                        if (
                            meeting.fixed_end_minute is not None
                            and end_minute != meeting.fixed_end_minute
                        ):
                            continue
                        if _faculty_available(
                            solver_input,
                            faculty_id=instructor_id,
                            weekday=weekday,
                            start_minute=start_minute,
                            end_minute=end_minute,
                        ):
                            for room in solver_input.rooms:
                                if _room_compatible(
                                    solver_input,
                                    meeting,
                                    room,
                                    weekday=weekday,
                                    start_minute=start_minute,
                                    end_minute=end_minute,
                                ):
                                    candidates.append(
                                        MeetingCandidate(
                                            meeting_key=meeting.meeting_key,
                                            weekday=weekday,
                                            start_minute=start_minute,
                                            end_minute=end_minute,
                                            instructor_id=instructor_id,
                                            room_id=room.room_id,
                                        )
                                    )

            if not candidates:
                infeasible_meetings.append(
                    f"{meeting.meeting_key}: no room/time/instructor combination "
                    "satisfies all hard constraints"
                )
            result_sets.append(
                MeetingCandidateSet(
                    meeting_key=meeting.meeting_key,
                    candidates=tuple(candidates),
                )
            )

        if infeasible_meetings:
            raise SolverCandidateInfeasibleError(
                "No valid candidate arrangement: " + "; ".join(infeasible_meetings)
            )
        return CandidateGenerationResult(
            meeting_candidates=tuple(result_sets),
        )

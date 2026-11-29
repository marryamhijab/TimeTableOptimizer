"""Basic in-memory CP-SAT feasibility solver."""

from dataclasses import dataclass
from enum import Enum
from collections import Counter
from collections.abc import Mapping

from ortools.sat.python import cp_model

from app.services.generation.solver.candidates import (
    CandidateGenerationResult,
    MeetingCandidate,
    MeetingCandidateSet,
)
from app.services.generation.solver.exceptions import SolverFeasibilityError
from app.services.generation.solver.input import GenerationSolverInput


WEEKDAY_ORDER = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}


class FeasibilityStatus(str, Enum):
    FEASIBLE = "feasible"
    OPTIMAL = "optimal"
    INFEASIBLE = "infeasible"
    UNKNOWN = "unknown"
    TIME_LIMIT = "time_limit"
    MODEL_INVALID = "model_invalid"


@dataclass(frozen=True, slots=True)
class SelectedMeetingAssignment:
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


@dataclass(frozen=True, slots=True)
class CPSATModelContext:
    """Reusable in-memory model, decisions and candidate mapping."""

    model: object
    decisions: tuple["_CandidateDecision", ...]
    solver_input: GenerationSolverInput
    candidate_sets_by_key: dict[str, object]
    meetings_by_key: dict[str, object]


@dataclass(frozen=True, slots=True)
class FeasibilitySolverResult:
    status: FeasibilityStatus
    assignments: tuple[SelectedMeetingAssignment, ...]
    infeasibility_info: tuple[str, ...]
    cp_sat_status_name: str


@dataclass(frozen=True, slots=True)
class _CandidateDecision:
    meeting_key: str
    candidate_index: int
    candidate: MeetingCandidate
    variable: object
    interval: object
    section_id: str
    course_id: str
    offering_id: str
    component_code: str
    weekly_meeting_index: int


class CPSATFeasibilitySolver:
    """Solve a single feasible timetable without alternatives or optimization."""

    def __init__(
        self,
        *,
        max_time_seconds: float = 30.0,
        num_search_workers: int = 1,
        random_seed: int = 0,
    ) -> None:
        if max_time_seconds <= 0:
            raise SolverFeasibilityError("max_time_seconds must be positive.")
        if num_search_workers < 1:
            raise SolverFeasibilityError("num_search_workers must be at least 1.")
        self.max_time_seconds = max_time_seconds
        self.num_search_workers = num_search_workers
        self.random_seed = random_seed

    @staticmethod
    def _absolute_interval(candidate: MeetingCandidate) -> tuple[int, int, int]:
        if candidate.weekday not in WEEKDAY_ORDER:
            raise SolverFeasibilityError(
                f"Candidate uses unknown weekday {candidate.weekday!r}."
            )
        if candidate.start_minute >= candidate.end_minute:
            raise SolverFeasibilityError(
                f"Candidate {candidate.meeting_key} has a non-positive interval."
            )
        day_offset = WEEKDAY_ORDER[candidate.weekday] * 1440
        return (
            day_offset + candidate.start_minute,
            day_offset + candidate.end_minute,
            candidate.end_minute - candidate.start_minute,
        )

    def solve(
        self,
        solver_input: GenerationSolverInput,
        candidate_result: CandidateGenerationResult,
        *,
        off_day_counts: Mapping[int, int] | None = None,
        working_weekdays: tuple[str, ...] | None = None,
        preferred_assignments: tuple[SelectedMeetingAssignment, ...] = (),
    ) -> FeasibilitySolverResult:
        context_result = self.build_model(
            solver_input,
            candidate_result,
            off_day_counts=off_day_counts,
            working_weekdays=working_weekdays,
            preferred_assignments=preferred_assignments,
        )
        if isinstance(context_result, FeasibilitySolverResult):
            return context_result
        return self.solve_context(
            context_result,
            max_time_seconds=self.max_time_seconds,
        )

    def build_model(
        self,
        solver_input: GenerationSolverInput,
        candidate_result: CandidateGenerationResult,
        *,
        off_day_counts: Mapping[int, int] | None = None,
        working_weekdays: tuple[str, ...] | None = None,
        preferred_assignments: tuple[SelectedMeetingAssignment, ...] = (),
    ) -> CPSATModelContext | FeasibilitySolverResult:
        meetings_by_key = {
            meeting.meeting_key: meeting
            for meeting in solver_input.meetings
        }
        if len(meetings_by_key) != len(solver_input.meetings):
            raise SolverFeasibilityError(
                "Meeting keys are duplicated in the immutable solver input."
            )

        candidate_sets_by_key = {
            candidate_set.meeting_key: candidate_set
            for candidate_set in candidate_result.meeting_candidates
        }
        if len(candidate_sets_by_key) != len(candidate_result.meeting_candidates):
            duplicate_keys = sorted(
                key
                for key, count in Counter(
                    candidate_set.meeting_key
                    for candidate_set in candidate_result.meeting_candidates
                ).items()
                if count > 1
            )
            return FeasibilitySolverResult(
                status=FeasibilityStatus.MODEL_INVALID,
                assignments=(),
                infeasibility_info=(
                    "duplicate candidate sets: " + ", ".join(duplicate_keys),
                ),
                cp_sat_status_name="MODEL_INVALID",
            )

        missing_candidates = [
            meeting_key
            for meeting_key in meetings_by_key
            if meeting_key not in candidate_sets_by_key
        ]
        extra_candidates = [
            meeting_key
            for meeting_key in candidate_sets_by_key
            if meeting_key not in meetings_by_key
        ]
        if missing_candidates or extra_candidates:
            details: list[str] = []
            if missing_candidates:
                details.append(
                    "missing candidate sets: " + ", ".join(sorted(missing_candidates))
                )
            if extra_candidates:
                details.append(
                    "unknown candidate sets: " + ", ".join(sorted(extra_candidates))
                )
            return FeasibilitySolverResult(
                status=FeasibilityStatus.MODEL_INVALID,
                assignments=(),
                infeasibility_info=tuple(details),
                cp_sat_status_name="MODEL_INVALID",
            )

        candidate_key_mismatches = [
            f"{candidate.meeting_key} candidate has key mismatch"
            for candidate_set in candidate_result.meeting_candidates
            for candidate in candidate_set.candidates
            if candidate.meeting_key != candidate_set.meeting_key
        ]
        if candidate_key_mismatches:
            return FeasibilitySolverResult(
                status=FeasibilityStatus.MODEL_INVALID,
                assignments=(),
                infeasibility_info=tuple(sorted(candidate_key_mismatches)),
                cp_sat_status_name="MODEL_INVALID",
            )

        empty_meetings = [
            meeting_key
            for meeting_key, candidate_set in candidate_sets_by_key.items()
            if not candidate_set.candidates
        ]
        if empty_meetings:
            return FeasibilitySolverResult(
                status=FeasibilityStatus.INFEASIBLE,
                assignments=(),
                infeasibility_info=(
                    "meetings with no valid candidates: "
                    + ", ".join(sorted(empty_meetings)),
                ),
                cp_sat_status_name="INFEASIBLE",
            )

        model = cp_model.CpModel()
        decisions: list[_CandidateDecision] = []

        for meeting_key in sorted(meetings_by_key):
            meeting = meetings_by_key[meeting_key]
            candidate_set = candidate_sets_by_key[meeting_key]
            variables: list[cp_model.IntVar] = []

            for candidate_index, candidate in enumerate(candidate_set.candidates):
                if candidate.meeting_key != meeting_key:
                    raise SolverFeasibilityError(
                        "A candidate was attached to the wrong meeting key."
                    )
                start, end, duration = self._absolute_interval(candidate)
                variable = model.new_bool_var(
                    f"candidate_{meeting_key}_{candidate_index}"
                )
                interval = model.new_optional_fixed_size_interval_var(
                    start,
                    duration,
                    variable,
                    f"interval_{meeting_key}_{candidate_index}",
                )
                variables.append(variable)
                decisions.append(
                    _CandidateDecision(
                        meeting_key=meeting_key,
                        candidate_index=candidate_index,
                        candidate=candidate,
                        variable=variable,
                        interval=interval,
                        section_id=meeting.section_id,
                        course_id=meeting.course_id,
                        offering_id=meeting.offering_id,
                        component_code=meeting.requirement_component_code,
                        weekly_meeting_index=meeting.weekly_meeting_index,
                    )
                )

            model.add_exactly_one(variables)

        resource_intervals: dict[tuple[str, str], list[object]] = {}
        for decision in decisions:
            candidate = decision.candidate
            section_key = ("section", decision.section_id)
            faculty_key = ("faculty", candidate.instructor_id)
            room_key = ("room", candidate.room_id)
            for resource_key in (section_key, faculty_key, room_key):
                resource_intervals.setdefault(resource_key, []).append(
                    decision.interval
                )

        for intervals in resource_intervals.values():
            if len(intervals) > 1:
                model.add_no_overlap(intervals)

        if off_day_counts is not None:
            off_day_error = self._add_semester_off_day_constraints(
                model=model,
                decisions=decisions,
                solver_input=solver_input,
                off_day_counts=off_day_counts,
                working_weekdays=working_weekdays,
            )
            if off_day_error is not None:
                return FeasibilitySolverResult(
                    status=FeasibilityStatus.MODEL_INVALID,
                    assignments=(),
                    infeasibility_info=(off_day_error,),
                    cp_sat_status_name="MODEL_INVALID",
                )

        if preferred_assignments:
            preferred_by_key = {
                item.meeting_key: item for item in preferred_assignments
            }
            preferred_variables = []
            for decision in decisions:
                preferred = preferred_by_key.get(decision.meeting_key)
                candidate = decision.candidate
                if preferred is not None and (
                    candidate.weekday == preferred.weekday
                    and candidate.start_minute == preferred.start_minute
                    and candidate.end_minute == preferred.end_minute
                    and candidate.instructor_id == preferred.instructor_id
                    and candidate.room_id == preferred.room_id
                ):
                    preferred_variables.append(decision.variable)
            if len(preferred_by_key) != len(solver_input.meetings):
                return FeasibilitySolverResult(
                    status=FeasibilityStatus.MODEL_INVALID,
                    assignments=(),
                    infeasibility_info=(
                        "A preferred timetable must include every meeting exactly once.",
                    ),
                    cp_sat_status_name="MODEL_INVALID",
                )
            model.maximize(sum(preferred_variables))

        return CPSATModelContext(
            model=model,
            decisions=tuple(decisions),
            solver_input=solver_input,
            candidate_sets_by_key=candidate_sets_by_key,
            meetings_by_key=meetings_by_key,
        )

    def solve_context(
        self,
        context: CPSATModelContext,
        *,
        max_time_seconds: float | None = None,
    ) -> FeasibilitySolverResult:
        model = context.model
        effective_time_limit = (
            max_time_seconds
            if max_time_seconds is not None
            else self.max_time_seconds
        )
        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = effective_time_limit
        solver.parameters.num_search_workers = self.num_search_workers
        solver.parameters.random_seed = self.random_seed
        solver.parameters.log_search_progress = False

        status = solver.solve(model)
        status_name = solver.status_name(status)

        if status in (cp_model.FEASIBLE, cp_model.OPTIMAL):
            assignments = self._selected_assignments(solver, list(context.decisions))
            validation_error = self._validate_complete_assignments(
                required_meeting_keys=tuple(context.meetings_by_key),
                candidate_sets_by_key=context.candidate_sets_by_key,
                assignments=assignments,
            )
            if validation_error is not None:
                return FeasibilitySolverResult(
                    status=FeasibilityStatus.MODEL_INVALID,
                    assignments=(),
                    infeasibility_info=(validation_error,),
                    cp_sat_status_name=status_name,
                )
            return FeasibilitySolverResult(
                status=(
                    FeasibilityStatus.OPTIMAL
                    if status == cp_model.OPTIMAL
                    else FeasibilityStatus.FEASIBLE
                ),
                assignments=assignments,
                infeasibility_info=(),
                cp_sat_status_name=status_name,
            )
        if status == cp_model.INFEASIBLE:
            return FeasibilitySolverResult(
                status=FeasibilityStatus.INFEASIBLE,
                assignments=(),
                infeasibility_info=("The CP-SAT model found no feasible schedule.",),
                cp_sat_status_name=status_name,
            )
        if status == cp_model.MODEL_INVALID:
            return FeasibilitySolverResult(
                status=FeasibilityStatus.MODEL_INVALID,
                assignments=(),
                infeasibility_info=("The CP-SAT model is invalid.",),
                cp_sat_status_name=status_name,
            )
        if status == cp_model.UNKNOWN:
            if solver.wall_time >= effective_time_limit:
                return FeasibilitySolverResult(
                    status=FeasibilityStatus.TIME_LIMIT,
                    assignments=(),
                    infeasibility_info=(
                        "CP-SAT reached the bounded solve time without a complete result.",
                    ),
                    cp_sat_status_name=status_name,
                )
            return FeasibilitySolverResult(
                status=FeasibilityStatus.UNKNOWN,
                assignments=(),
                infeasibility_info=("CP-SAT returned UNKNOWN before a complete result.",),
                cp_sat_status_name=status_name,
            )

        return FeasibilitySolverResult(
            status=(
                FeasibilityStatus.TIME_LIMIT
                if status_name.upper() == "UNKNOWN"
                else FeasibilityStatus.UNKNOWN
            ),
            assignments=(),
            infeasibility_info=(
                f"CP-SAT ended with explicit status {status_name}; no solution was accepted.",
            ),
            cp_sat_status_name=status_name,
        )

    @staticmethod
    def _validate_complete_assignments(
        *,
        required_meeting_keys: tuple[str, ...],
        candidate_sets_by_key: dict[str, MeetingCandidateSet],
        assignments: tuple[SelectedMeetingAssignment, ...],
    ) -> str | None:
        required_counts = Counter(required_meeting_keys)
        assignment_counts = Counter(
            assignment.meeting_key for assignment in assignments
        )

        missing = sorted(
            meeting_key
            for meeting_key, count in required_counts.items()
            if assignment_counts[meeting_key] == 0
        )
        duplicate = sorted(
            meeting_key
            for meeting_key, count in assignment_counts.items()
            if count > 1
        )
        unexpected = sorted(
            meeting_key
            for meeting_key in assignment_counts
            if meeting_key not in required_counts
        )
        if missing:
            return "Incomplete extracted assignments: missing " + ", ".join(missing)
        if duplicate:
            return "Duplicate meeting assignments: " + ", ".join(duplicate)
        if unexpected:
            return "Unexpected meeting assignments: " + ", ".join(unexpected)

        for assignment in assignments:
            candidate_set = candidate_sets_by_key[assignment.meeting_key]
            matching_candidates = [
                candidate
                for candidate in candidate_set.candidates
                if (
                    candidate.meeting_key == assignment.meeting_key
                    and candidate.weekday == assignment.weekday
                    and candidate.start_minute == assignment.start_minute
                    and candidate.end_minute == assignment.end_minute
                    and candidate.instructor_id == assignment.instructor_id
                    and candidate.room_id == assignment.room_id
                )
            ]
            if not matching_candidates:
                return (
                    "Extracted assignment does not belong to supplied candidates: "
                    f"{assignment.meeting_key}"
                )
        return None

    @staticmethod
    def validate_assignments(
        solver_input: GenerationSolverInput,
        candidate_result: CandidateGenerationResult,
        assignments: tuple[SelectedMeetingAssignment, ...],
    ) -> str | None:
        """Validate a submitted complete schedule against candidates and resources."""
        meetings_by_key = {
            meeting.meeting_key: meeting for meeting in solver_input.meetings
        }
        candidate_sets_by_key = {
            item.meeting_key: item for item in candidate_result.meeting_candidates
        }
        error = CPSATFeasibilitySolver._validate_complete_assignments(
            required_meeting_keys=tuple(meetings_by_key),
            candidate_sets_by_key=candidate_sets_by_key,
            assignments=assignments,
        )
        if error is not None:
            return error
        for assignment in assignments:
            meeting = meetings_by_key[assignment.meeting_key]
            if (
                assignment.offering_id != meeting.offering_id
                or assignment.section_id != meeting.section_id
                or assignment.course_id != meeting.course_id
                or assignment.component_code
                != meeting.requirement_component_code
                or assignment.weekly_meeting_index
                != meeting.weekly_meeting_index
            ):
                return (
                    "Submitted assignment identity does not match the confirmed "
                    f"meeting: {assignment.meeting_key}"
                )
        overlap_error = CPSATFeasibilitySolver._validate_resource_overlaps(
            assignments
        )
        if overlap_error is not None:
            return overlap_error
        return None

    @staticmethod
    def _validate_resource_overlaps(
        assignments: tuple[SelectedMeetingAssignment, ...],
    ) -> str | None:
        resources: dict[tuple[str, str, str], list[SelectedMeetingAssignment]] = {}
        for assignment in assignments:
            for resource_type, resource_id in (
                ("section", assignment.section_id),
                ("faculty", assignment.instructor_id),
                ("room", assignment.room_id),
            ):
                resources.setdefault(
                    (resource_type, resource_id, assignment.weekday), []
                ).append(assignment)
        for (resource_type, resource_id, weekday), items in resources.items():
            ordered = sorted(items, key=lambda item: item.start_minute)
            maximum_end = -1
            for current in ordered:
                if current.start_minute < maximum_end:
                    return (
                        f"Submitted assignments overlap for {resource_type} "
                        f"{resource_id} on {weekday}."
                    )
                maximum_end = max(maximum_end, current.end_minute)
        return None

    @staticmethod
    def _add_semester_off_day_constraints(
        *,
        model: cp_model.CpModel,
        decisions: list[_CandidateDecision],
        solver_input: GenerationSolverInput,
        off_day_counts: Mapping[int, int],
        working_weekdays: tuple[str, ...] | None,
    ) -> str | None:
        expected_semesters = set(solver_input.semester_numbers) or {
            meeting.semester_number
            for meeting in solver_input.meetings
            if meeting.semester_number is not None
        }
        if not expected_semesters or set(off_day_counts) != expected_semesters:
            return "Off-day preferences must cover every included semester exactly once."
        if working_weekdays is None:
            return "Working weekdays are required for off-day adjustment."
        weekdays = tuple(dict.fromkeys(working_weekdays))
        if not weekdays or any(day not in WEEKDAY_ORDER for day in weekdays):
            return "Configured working weekdays are invalid."

        sections = {section.section_id: section for section in solver_input.sections}
        meetings_by_key = {
            meeting.meeting_key: meeting for meeting in solver_input.meetings
        }
        days_by_semester: dict[int, dict[str, cp_model.IntVar]] = {}
        assignments_by_semester_day: dict[
            tuple[int, str], list[cp_model.IntVar]
        ] = {}
        for semester in sorted(expected_semesters):
            count = off_day_counts[semester]
            if isinstance(count, bool) or not isinstance(count, int):
                return f"Off-day count for semester {semester} must be an integer."
            if not 0 <= count <= len(weekdays):
                return (
                    f"Off-day count for semester {semester} must be between "
                    f"0 and {len(weekdays)}."
                )
            days = {
                weekday: model.new_bool_var(
                    f"semester_{semester}_{weekday}_active"
                )
                for weekday in weekdays
            }
            days_by_semester[semester] = days
            model.add(sum(days.values()) == len(weekdays) - count)

        for decision in decisions:
            meeting = meetings_by_key[decision.meeting_key]
            section = sections.get(meeting.section_id)
            semester = meeting.semester_number
            if semester is None and section is not None:
                semester = section.semester_number
            if semester not in days_by_semester:
                return (
                    "A meeting does not belong to an included semester: "
                    f"{decision.meeting_key}"
                )
            day_active = days_by_semester[semester].get(
                decision.candidate.weekday
            )
            if day_active is None:
                return (
                    f"Meeting {decision.meeting_key} has a candidate outside "
                    "the configured working weekdays."
                )
            model.add(decision.variable <= day_active)
            assignments_by_semester_day.setdefault(
                (semester, decision.candidate.weekday), []
            ).append(decision.variable)

        for semester, days in days_by_semester.items():
            for weekday, active in days.items():
                model.add(
                    sum(assignments_by_semester_day.get((semester, weekday), ()))
                    >= active
                )
        return None

    @staticmethod
    def _selected_assignments(
        solver: cp_model.CpSolver,
        decisions: list[_CandidateDecision],
    ) -> tuple[SelectedMeetingAssignment, ...]:
        assignments: list[SelectedMeetingAssignment] = []
        for decision in decisions:
            if solver.boolean_value(decision.variable):
                candidate = decision.candidate
                assignments.append(
                    SelectedMeetingAssignment(
                        meeting_key=decision.meeting_key,
                        offering_id=decision.offering_id,
                        section_id=decision.section_id,
                        course_id=decision.course_id,
                        component_code=decision.component_code,
                        weekly_meeting_index=decision.weekly_meeting_index,
                        weekday=candidate.weekday,
                        start_minute=candidate.start_minute,
                        end_minute=candidate.end_minute,
                        instructor_id=candidate.instructor_id,
                        room_id=candidate.room_id,
                    )
                )
        assignments.sort(
            key=lambda item: (
                item.section_id,
                item.weekday,
                item.start_minute,
                item.meeting_key,
            )
        )
        return tuple(assignments)

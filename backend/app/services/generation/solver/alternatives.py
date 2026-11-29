"""In-memory generation of multiple distinct CP-SAT timetable alternatives."""

from dataclasses import dataclass
from enum import Enum
import hashlib
import json
from time import monotonic
from collections.abc import Iterable

from app.services.generation.solver.candidates import CandidateGenerationResult
from app.services.generation.solver.feasibility import (
    CPSATFeasibilitySolver,
    CPSATModelContext,
    FeasibilitySolverResult,
    FeasibilityStatus,
    SelectedMeetingAssignment,
)
from app.services.generation.solver.input import GenerationSolverInput
from app.services.generation.solver.exceptions import AlternativeSearchError


MAX_ALTERNATIVE_LIMIT = 100


@dataclass(frozen=True, slots=True)
class AlternativeSearchOptions:
    alternative_limit: int = 10
    overall_time_budget_seconds: float = 30.0
    per_attempt_time_limit_seconds: float = 5.0
    num_search_workers: int = 1
    random_seed: int = 0

    def __post_init__(self) -> None:
        if (
            isinstance(self.alternative_limit, bool)
            or not isinstance(self.alternative_limit, int)
            or not 1 <= self.alternative_limit <= MAX_ALTERNATIVE_LIMIT
        ):
            raise AlternativeSearchError(
                "alternative_limit must be an integer between 1 and "
                f"{MAX_ALTERNATIVE_LIMIT}."
            )
        if self.overall_time_budget_seconds <= 0:
            raise AlternativeSearchError("overall_time_budget_seconds must be positive.")
        if self.per_attempt_time_limit_seconds <= 0:
            raise AlternativeSearchError("per_attempt_time_limit_seconds must be positive.")
        if self.num_search_workers < 1:
            raise AlternativeSearchError("num_search_workers must be at least 1.")


@dataclass(frozen=True, slots=True)
class AlternativeSignature:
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
class AlternativeSearchAttempt:
    attempt_number: int
    status: FeasibilityStatus
    cp_sat_status_name: str
    wall_time_seconds: float
    alternative_index: int | None
    infeasibility_info: tuple[str, ...]


class AlternativeStopReason(str, Enum):
    REQUESTED_LIMIT_REACHED = "requested_limit_reached"
    SEARCH_SPACE_EXHAUSTED = "search_space_exhausted"
    TIME_BUDGET_EXPIRED = "time_budget_expired"
    UNKNOWN_STATUS = "unknown_status"
    MODEL_INVALID = "model_invalid"


@dataclass(frozen=True, slots=True)
class AlternativeSearchResult:
    alternatives: tuple[FeasibilitySolverResult, ...]
    attempts: tuple[AlternativeSearchAttempt, ...]
    alternatives_generated: int
    requested_limit_reached: bool
    search_space_exhausted: bool
    time_budget_exhausted: bool
    time_budget_expired: bool
    stop_reason: AlternativeStopReason
    error_details: tuple[str, ...] = ()


class CPSATAlternativeGenerator:
    """Generate distinct complete alternatives with a persistent CP-SAT model."""

    def __init__(
        self,
        *,
        options: AlternativeSearchOptions | None = None,
        feasibility_solver: CPSATFeasibilitySolver | None = None,
        monotonic_clock=monotonic,
    ) -> None:
        self.options = options or AlternativeSearchOptions()
        self.feasibility_solver = feasibility_solver or CPSATFeasibilitySolver(
            max_time_seconds=self.options.overall_time_budget_seconds,
            num_search_workers=self.options.num_search_workers,
            random_seed=self.options.random_seed,
        )
        self._monotonic_clock = monotonic_clock

    @staticmethod
    def signature(
        result: FeasibilitySolverResult,
    ) -> tuple[AlternativeSignature, ...]:
        return tuple(sorted(
            (
                AlternativeSignature(
                    meeting_key=assignment.meeting_key,
                    offering_id=assignment.offering_id,
                    section_id=assignment.section_id,
                    course_id=assignment.course_id,
                    component_code=assignment.component_code,
                    weekly_meeting_index=assignment.weekly_meeting_index,
                    weekday=assignment.weekday,
                    start_minute=assignment.start_minute,
                    end_minute=assignment.end_minute,
                    instructor_id=assignment.instructor_id,
                    room_id=assignment.room_id,
                )
                for assignment in result.assignments
            ),
            key=lambda item: item.meeting_key,
        ))

    @staticmethod
    def _same_candidate_signature(
        decision,
        assignment: SelectedMeetingAssignment,
    ) -> bool:
        candidate = decision.candidate
        return (
            decision.meeting_key == assignment.meeting_key
            and candidate.meeting_key == assignment.meeting_key
            and candidate.weekday == assignment.weekday
            and candidate.start_minute == assignment.start_minute
            and candidate.end_minute == assignment.end_minute
            and candidate.instructor_id == assignment.instructor_id
            and candidate.room_id == assignment.room_id
        )

    def _add_no_good(
        self,
        context: CPSATModelContext,
        result: FeasibilitySolverResult,
    ) -> None:
        per_meeting_group_sums: list[object] = []
        for assignment in result.assignments:
            matching = [
                decision.variable
                for decision in context.decisions
                if self._same_candidate_signature(decision, assignment)
            ]
            if not matching:
                raise ValueError(
                    "A selected assignment did not map to any existing candidate."
                )
            per_meeting_group_sums.append(sum(matching))

        required_count = len(context.meetings_by_key)
        context.model.add(
            sum(per_meeting_group_sums) <= required_count - 1
        )

    def generate(
        self,
        solver_input: GenerationSolverInput,
        candidate_result: CandidateGenerationResult,
    ) -> AlternativeSearchResult:
        deadline = self._monotonic_clock() + self.options.overall_time_budget_seconds
        built = self.feasibility_solver.build_model(solver_input, candidate_result)
        if isinstance(built, FeasibilitySolverResult):
            exhausted = built.status == FeasibilityStatus.INFEASIBLE
            stop_reason = (
                AlternativeStopReason.SEARCH_SPACE_EXHAUSTED
                if exhausted
                else AlternativeStopReason.MODEL_INVALID
                if built.status == FeasibilityStatus.MODEL_INVALID
                else AlternativeStopReason.UNKNOWN_STATUS
            )
            return AlternativeSearchResult(
                alternatives=(),
                attempts=(
                    AlternativeSearchAttempt(
                        attempt_number=1,
                        status=built.status,
                        cp_sat_status_name=built.cp_sat_status_name,
                        wall_time_seconds=0.0,
                        alternative_index=None,
                        infeasibility_info=built.infeasibility_info,
                    ),
                ),
                alternatives_generated=0,
                requested_limit_reached=False,
                search_space_exhausted=exhausted,
                time_budget_exhausted=False,
                time_budget_expired=False,
                stop_reason=stop_reason,
                error_details=built.infeasibility_info,
            )

        context = built
        alternatives: list[FeasibilitySolverResult] = []
        attempts: list[AlternativeSearchAttempt] = []
        signatures: set[tuple[AlternativeSignature, ...]] = set()
        attempt_number = 0

        while len(alternatives) < self.options.alternative_limit:
            remaining = deadline - self._monotonic_clock()
            if remaining <= 0:
                return self._finish(
                    alternatives,
                    attempts,
                    AlternativeStopReason.TIME_BUDGET_EXPIRED,
                    time_budget_expired=True,
                )

            attempt_number += 1
            attempt_limit = min(
                self.options.per_attempt_time_limit_seconds,
                remaining,
            )
            started = self._monotonic_clock()
            solved = self.feasibility_solver.solve_context(
                context,
                max_time_seconds=attempt_limit,
            )
            wall_time = max(0.0, self._monotonic_clock() - started)

            if solved.status in (
                FeasibilityStatus.FEASIBLE,
                FeasibilityStatus.OPTIMAL,
            ):
                canonical = self.signature(solved)
                if canonical in signatures:
                    self._add_no_good(context, solved)
                    attempts.append(
                        AlternativeSearchAttempt(
                            attempt_number=attempt_number,
                            status=solved.status,
                            cp_sat_status_name=solved.cp_sat_status_name,
                            wall_time_seconds=wall_time,
                            alternative_index=None,
                            infeasibility_info=("duplicate complete timetable suppressed",),
                        )
                    )
                    continue

                signatures.add(canonical)
                alternatives.append(solved)
                attempts.append(
                    AlternativeSearchAttempt(
                        attempt_number=attempt_number,
                        status=solved.status,
                        cp_sat_status_name=solved.cp_sat_status_name,
                        wall_time_seconds=wall_time,
                        alternative_index=len(alternatives),
                        infeasibility_info=(),
                    )
                )
                self._add_no_good(context, solved)
                if len(alternatives) >= self.options.alternative_limit:
                    return self._finish(
                        alternatives,
                        attempts,
                        AlternativeStopReason.REQUESTED_LIMIT_REACHED,
                    )
                continue

            attempts.append(
                AlternativeSearchAttempt(
                    attempt_number=attempt_number,
                    status=solved.status,
                    cp_sat_status_name=solved.cp_sat_status_name,
                    wall_time_seconds=wall_time,
                    alternative_index=None,
                    infeasibility_info=solved.infeasibility_info,
                )
            )
            if solved.status == FeasibilityStatus.INFEASIBLE:
                return self._finish(
                    alternatives,
                    attempts,
                    AlternativeStopReason.SEARCH_SPACE_EXHAUSTED,
                    search_space_exhausted=True,
                )
            if solved.status == FeasibilityStatus.MODEL_INVALID:
                return self._finish(
                    alternatives,
                    attempts,
                    AlternativeStopReason.MODEL_INVALID,
                    error_details=solved.infeasibility_info,
                )
            if solved.status == FeasibilityStatus.TIME_LIMIT:
                return self._finish(
                    alternatives,
                    attempts,
                    AlternativeStopReason.TIME_BUDGET_EXPIRED,
                    time_budget_expired=True,
                )
            if solved.status == FeasibilityStatus.UNKNOWN:
                return self._finish(
                    alternatives,
                    attempts,
                    AlternativeStopReason.UNKNOWN_STATUS,
                )

        return self._finish(
            alternatives,
            attempts,
            AlternativeStopReason.REQUESTED_LIMIT_REACHED,
        )

    @staticmethod
    def _finish(
        alternatives: list[FeasibilitySolverResult],
        attempts: list[AlternativeSearchAttempt],
        stop_reason: AlternativeStopReason,
        *,
        time_budget_expired: bool = False,
        search_space_exhausted: bool = False,
        error_details: tuple[str, ...] = (),
    ) -> AlternativeSearchResult:
        return AlternativeSearchResult(
            alternatives=tuple(alternatives),
            alternatives_generated=len(alternatives),
            attempts=tuple(attempts),
            requested_limit_reached=(
                stop_reason == AlternativeStopReason.REQUESTED_LIMIT_REACHED
            ),
            search_space_exhausted=search_space_exhausted,
            time_budget_exhausted=time_budget_expired,
            time_budget_expired=time_budget_expired,
            stop_reason=stop_reason,
            error_details=error_details,
        )


def alternative_identifier(
    snapshot_hash: str,
    assignments: Iterable[SelectedMeetingAssignment],
) -> str:
    """Return a stable identifier bound to one complete assignment and scope hash."""
    signature = sorted(
        (
            {
                "meeting_key": item.meeting_key,
                "offering_id": item.offering_id,
                "section_id": item.section_id,
                "course_id": item.course_id,
                "component_code": item.component_code,
                "weekly_meeting_index": item.weekly_meeting_index,
                "weekday": item.weekday,
                "start_minute": item.start_minute,
                "end_minute": item.end_minute,
                "instructor_id": item.instructor_id,
                "room_id": item.room_id,
            }
            for item in assignments
        ),
        key=lambda item: item["meeting_key"],
    )
    canonical = json.dumps(
        {"snapshot_hash": snapshot_hash, "assignments": signature},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()

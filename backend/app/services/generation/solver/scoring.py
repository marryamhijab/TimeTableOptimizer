"""Pure, post-feasibility soft scoring for timetable alternatives."""

from dataclasses import astuple, dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from math import isfinite
from typing import Mapping, Sequence

from app.services.generation.solver.alternatives import (
    AlternativeSignature,
    AlternativeSearchResult,
    CPSATAlternativeGenerator,
)
from app.services.generation.solver.candidates import MeetingCandidateSet
from app.services.generation.solver.feasibility import (
    CPSATFeasibilitySolver,
    FeasibilityStatus,
    SelectedMeetingAssignment,
)
from app.services.generation.solver.input import (
    GenerationSolverInput,
    SchedulingConstraintInput,
)
from app.services.generation.solver.exceptions import (
    SoftScoringConfigurationError,
)


SUPPORTED_SOFT_KINDS = frozenset({
    "minimize_section_gaps",
    "balance_weekdays",
    "preferred_time_window",
    "faculty_preferred_time_windows",
    "preferred_rooms",
})
VALID_WEEKDAYS = frozenset({
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
})
WEIGHT_SCALE = 1000
DEFAULT_WEIGHT = 1000


@dataclass(frozen=True, slots=True)
class SoftConstraintScore:
    constraint_id: str
    kind: str
    scope_key: str
    raw_penalty: int
    normalized_weight: int
    contribution: int


@dataclass(frozen=True, slots=True)
class RankedTimetableAlternative:
    rank: int
    total_penalty: int
    signature: tuple[AlternativeSignature, ...]
    alternative: object
    breakdown: tuple[SoftConstraintScore, ...]


@dataclass(frozen=True, slots=True)
class ScoredAlternativeResult:
    ranked_alternatives: tuple[RankedTimetableAlternative, ...]
    alternatives_preserved: int


def normalize_integer_weight(weight: float | None) -> int:
    if weight is None:
        return DEFAULT_WEIGHT
    if isinstance(weight, bool):
        raise SoftScoringConfigurationError(
            constraint_id=None,
            kind="weight",
            detail="Weight must be finite and non-negative.",
        )
    try:
        numeric = float(weight)
    except (TypeError, ValueError, OverflowError) as exc:
        raise SoftScoringConfigurationError(
            constraint_id=None,
            kind="weight",
            detail="Weight must be finite and non-negative.",
        ) from exc
    if not isfinite(numeric) or numeric < 0:
        raise SoftScoringConfigurationError(
            constraint_id=None,
            kind="weight",
            detail="Weight must be finite and non-negative.",
        )
    try:
        normalized = (
            Decimal(str(weight)) * WEIGHT_SCALE
        ).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        return int(normalized)
    except (InvalidOperation, ValueError, OverflowError) as exc:
        raise SoftScoringConfigurationError(
            constraint_id=None,
            kind="weight",
            detail="Weight could not be normalized as a decimal.",
        ) from exc


def _validate_parameters(
    constraint: SchedulingConstraintInput,
    *,
    required: frozenset[str],
    allowed: frozenset[str],
) -> Mapping[str, object]:
    unknown = sorted(set(constraint.parameters).difference(allowed))
    missing = sorted(required.difference(set(constraint.parameters)))
    if unknown:
        raise SoftScoringConfigurationError(
            constraint_id=constraint.constraint_id,
            kind=constraint.kind,
            detail="Unsupported parameter(s): " + ", ".join(unknown),
        )
    if missing:
        raise SoftScoringConfigurationError(
            constraint_id=constraint.constraint_id,
            kind=constraint.kind,
            detail="Missing required parameter(s): " + ", ".join(missing),
        )
    return constraint.parameters


def _minutes(
    value: object,
    *,
    field: str,
    constraint: SchedulingConstraintInput,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SoftScoringConfigurationError(
            constraint_id=constraint.constraint_id,
            kind=constraint.kind,
            detail=f"{field} must be an integer minute value.",
        )
    if not 0 <= value < 1440:
        raise SoftScoringConfigurationError(
            constraint_id=constraint.constraint_id,
            kind=constraint.kind,
            detail=f"{field} must be between 0 and 1439.",
        )
    return value


def _constraint_is_applicable(
    constraint: SchedulingConstraintInput,
    solver_input: GenerationSolverInput,
) -> bool:
    if constraint.status != "active":
        return False
    if constraint.strength.lower() != "soft":
        return False
    if (
        constraint.effective_term_id is not None
        and constraint.effective_term_id != solver_input.academic_term_id
    ):
        return False
    if constraint.scope_type not in {
        "institution",
        "department",
        "program",
        "section",
        "course",
        "faculty",
        "room",
    }:
        raise SoftScoringConfigurationError(
            constraint_id=constraint.constraint_id,
            kind=constraint.kind,
            detail=f"Unsupported scope_type '{constraint.scope_type}'.",
        )
    return True


def _scope_applies(
    constraint: SchedulingConstraintInput,
    solver_input: GenerationSolverInput,
    assignment: SelectedMeetingAssignment,
) -> bool:
    if constraint.scope_type == "institution":
        return True
    if constraint.scope_type == "department":
        return constraint.scope_id == solver_input.department_id
    if constraint.scope_type == "program":
        section = next(
            (
                item
                for item in solver_input.sections
                if item.section_id == assignment.section_id
            ),
            None,
        )
        return section is not None and constraint.scope_id == section.program_id
    if constraint.scope_type == "section":
        return constraint.scope_id == assignment.section_id
    if constraint.scope_type == "course":
        return constraint.scope_id == assignment.course_id
    if constraint.scope_type == "faculty":
        return constraint.scope_id == assignment.instructor_id
    if constraint.scope_type == "room":
        return constraint.scope_id == assignment.room_id
    return False


def _section_gap_penalty(
    constraint: SchedulingConstraintInput,
    solver_input: GenerationSolverInput,
    assignments: Sequence[SelectedMeetingAssignment],
) -> int:
    _validate_parameters(
        constraint,
        required=frozenset(),
        allowed=frozenset(),
    )
    grouped: dict[tuple[str, str], list[SelectedMeetingAssignment]] = {}
    for assignment in assignments:
        if _scope_applies(constraint, solver_input, assignment):
            grouped.setdefault(
                (assignment.section_id, assignment.weekday),
                [],
            ).append(assignment)
    penalty = 0
    for meetings in grouped.values():
        meetings.sort(
            key=lambda item: (
                item.start_minute,
                item.end_minute,
                item.meeting_key,
            )
        )
        for previous, following in zip(meetings, meetings[1:]):
            if following.start_minute > previous.end_minute:
                penalty += following.start_minute - previous.end_minute
    return penalty


def _balance_weekdays_penalty(
    constraint: SchedulingConstraintInput,
    solver_input: GenerationSolverInput,
    assignments: Sequence[SelectedMeetingAssignment],
) -> int:
    params = _validate_parameters(
        constraint,
        required=frozenset({"weekdays"}),
        allowed=frozenset({"weekdays"}),
    )
    weekdays = params["weekdays"]
    if not isinstance(weekdays, (list, tuple)) or not weekdays:
        raise SoftScoringConfigurationError(
            constraint_id=constraint.constraint_id,
            kind=constraint.kind,
            detail="weekdays must be a non-empty list.",
        )
    if not all(isinstance(day, str) for day in weekdays):
        raise SoftScoringConfigurationError(
            constraint_id=constraint.constraint_id,
            kind=constraint.kind,
            detail="weekdays must contain weekday names.",
        )
    normalized = tuple(dict.fromkeys(day.strip().lower() for day in weekdays))
    if len(normalized) != len(weekdays) or not set(normalized).issubset(VALID_WEEKDAYS):
        raise SoftScoringConfigurationError(
            constraint_id=constraint.constraint_id,
            kind=constraint.kind,
            detail="weekdays must contain unique valid weekday names.",
        )
    scoped = [
        item
        for item in assignments
        if item.weekday in normalized
        and _scope_applies(constraint, solver_input, item)
    ]
    counts = {
        weekday: sum(item.weekday == weekday for item in scoped)
        for weekday in normalized
    }
    total = len(scoped)
    weekday_count = len(normalized)
    return sum(
        (count * weekday_count - total) ** 2
        for count in counts.values()
    )


def _preferred_time_window_penalty(
    constraint: SchedulingConstraintInput,
    solver_input: GenerationSolverInput,
    assignments: Sequence[SelectedMeetingAssignment],
) -> int:
    params = _validate_parameters(
        constraint,
        required=frozenset({"start_minute", "end_minute"}),
        allowed=frozenset({
            "start_minute",
            "end_minute",
            "penalty_per_minute",
        }),
    )
    start = _minutes(
        params["start_minute"],
        field="start_minute",
        constraint=constraint,
    )
    end = _minutes(
        params["end_minute"],
        field="end_minute",
        constraint=constraint,
    )
    if start >= end:
        raise SoftScoringConfigurationError(
            constraint_id=constraint.constraint_id,
            kind=constraint.kind,
            detail="end_minute must be greater than start_minute.",
        )
    penalty_per_minute = params.get("penalty_per_minute", 1)
    if (
        isinstance(penalty_per_minute, bool)
        or not isinstance(penalty_per_minute, int)
        or penalty_per_minute < 0
    ):
        raise SoftScoringConfigurationError(
            constraint_id=constraint.constraint_id,
            kind=constraint.kind,
            detail="penalty_per_minute must be a non-negative integer.",
        )
    penalty = 0
    for assignment in assignments:
        if not _scope_applies(constraint, solver_input, assignment):
            continue
        if assignment.start_minute < start:
            penalty += (start - assignment.start_minute) * penalty_per_minute
        if assignment.end_minute > end:
            penalty += (assignment.end_minute - end) * penalty_per_minute
    return penalty


def _union_windows(
    windows: Sequence[tuple[int, int]],
) -> tuple[tuple[int, int], ...]:
    merged: list[list[int]] = []
    for start, end in sorted(windows):
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        else:
            merged[-1][1] = max(merged[-1][1], end)
    return tuple((start, end) for start, end in merged)


def _faculty_preferred_windows_penalty(
    constraint: SchedulingConstraintInput,
    solver_input: GenerationSolverInput,
    assignments: Sequence[SelectedMeetingAssignment],
) -> int:
    params = _validate_parameters(
        constraint,
        required=frozenset({"windows"}),
        allowed=frozenset({"windows", "penalty_per_minute"}),
    )
    if constraint.scope_type != "faculty" or constraint.scope_id is None:
        raise SoftScoringConfigurationError(
            constraint_id=constraint.constraint_id,
            kind=constraint.kind,
            detail="faculty_preferred_time_windows requires faculty scope.",
        )
    windows = params["windows"]
    if not isinstance(windows, (list, tuple)) or not windows:
        raise SoftScoringConfigurationError(
            constraint_id=constraint.constraint_id,
            kind=constraint.kind,
            detail="windows must be a non-empty list.",
        )
    parsed: list[tuple[int, int]] = []
    for window in windows:
        if not isinstance(window, Mapping):
            raise SoftScoringConfigurationError(
                constraint_id=constraint.constraint_id,
                kind=constraint.kind,
                detail="Each window must contain start_minute and end_minute.",
            )
        unknown = set(window).difference({"start_minute", "end_minute"})
        if unknown:
            raise SoftScoringConfigurationError(
                constraint_id=constraint.constraint_id,
                kind=constraint.kind,
                detail="Unsupported window parameter(s): " + ", ".join(sorted(unknown)),
            )
        if "start_minute" not in window or "end_minute" not in window:
            raise SoftScoringConfigurationError(
                constraint_id=constraint.constraint_id,
                kind=constraint.kind,
                detail="Each window must contain start_minute and end_minute.",
            )
        start = _minutes(
            window["start_minute"],
            field="window start_minute",
            constraint=constraint,
        )
        end = _minutes(
            window["end_minute"],
            field="window end_minute",
            constraint=constraint,
        )
        if start >= end:
            raise SoftScoringConfigurationError(
                constraint_id=constraint.constraint_id,
                kind=constraint.kind,
                detail="window end_minute must be greater than start_minute.",
            )
        parsed.append((start, end))
    penalty_per_minute = params.get("penalty_per_minute", 1)
    if (
        isinstance(penalty_per_minute, bool)
        or not isinstance(penalty_per_minute, int)
        or penalty_per_minute < 0
    ):
        raise SoftScoringConfigurationError(
            constraint_id=constraint.constraint_id,
            kind=constraint.kind,
            detail="penalty_per_minute must be a non-negative integer.",
        )
    union = _union_windows(parsed)
    penalty = 0
    for assignment in assignments:
        if not _scope_applies(constraint, solver_input, assignment):
            continue
        covered = 0
        for window_start, window_end in union:
            overlap_start = max(assignment.start_minute, window_start)
            overlap_end = min(assignment.end_minute, window_end)
            if overlap_end > overlap_start:
                covered += overlap_end - overlap_start
        penalty += (
            assignment.end_minute
            - assignment.start_minute
            - covered
        ) * penalty_per_minute
    return penalty


def _preferred_rooms_penalty(
    constraint: SchedulingConstraintInput,
    solver_input: GenerationSolverInput,
    assignments: Sequence[SelectedMeetingAssignment],
) -> int:
    params = _validate_parameters(
        constraint,
        required=frozenset({"room_ids"}),
        allowed=frozenset({"room_ids", "rank_penalties", "unpreferred_penalty"}),
    )
    room_ids = params["room_ids"]
    if not isinstance(room_ids, (list, tuple)) or not room_ids:
        raise SoftScoringConfigurationError(
            constraint_id=constraint.constraint_id,
            kind=constraint.kind,
            detail="room_ids must be a non-empty list.",
        )
    if not all(isinstance(room_id, str) and room_id for room_id in room_ids):
        raise SoftScoringConfigurationError(
            constraint_id=constraint.constraint_id,
            kind=constraint.kind,
            detail="room_ids must contain canonical room ID strings.",
        )
    normalized_room_ids = tuple(dict.fromkeys(room_ids))
    if len(normalized_room_ids) != len(room_ids):
        raise SoftScoringConfigurationError(
            constraint_id=constraint.constraint_id,
            kind=constraint.kind,
            detail="room_ids must not contain duplicates.",
        )

    rank_penalties = params.get("rank_penalties")
    unpreferred_penalty = params.get("unpreferred_penalty", 100)
    if (
        isinstance(unpreferred_penalty, bool)
        or not isinstance(unpreferred_penalty, int)
        or unpreferred_penalty < 0
    ):
        raise SoftScoringConfigurationError(
            constraint_id=constraint.constraint_id,
            kind=constraint.kind,
            detail="unpreferred_penalty must be a non-negative integer.",
        )
    if rank_penalties is None:
        penalties = tuple(0 for _ in normalized_room_ids)
    else:
        if (
            not isinstance(rank_penalties, (list, tuple))
            or len(rank_penalties) != len(normalized_room_ids)
        ):
            raise SoftScoringConfigurationError(
                constraint_id=constraint.constraint_id,
                kind=constraint.kind,
                detail="rank_penalties must match room_ids length.",
            )
        if not all(
            isinstance(penalty, int)
            and not isinstance(penalty, bool)
            and penalty >= 0
            for penalty in rank_penalties
        ):
            raise SoftScoringConfigurationError(
                constraint_id=constraint.constraint_id,
                kind=constraint.kind,
                detail="rank_penalties must contain non-negative integers.",
            )
        penalties = tuple(rank_penalties)

    penalty_by_room = {
        room_id: penalties[index]
        for index, room_id in enumerate(normalized_room_ids)
    }
    penalty = 0
    for assignment in assignments:
        if not _scope_applies(constraint, solver_input, assignment):
            continue
        penalty += penalty_by_room.get(
            assignment.room_id,
            unpreferred_penalty,
        )
    return penalty


def _score_constraint(
    constraint: SchedulingConstraintInput,
    solver_input: GenerationSolverInput,
    assignments: Sequence[SelectedMeetingAssignment],
) -> SoftConstraintScore:
    if constraint.kind not in SUPPORTED_SOFT_KINDS:
        raise SoftScoringConfigurationError(
            constraint_id=constraint.constraint_id,
            kind=constraint.kind,
            detail="Unsupported soft constraint kind.",
        )

    if constraint.kind == "minimize_section_gaps":
        raw_penalty = _section_gap_penalty(
            constraint,
            solver_input,
            assignments,
        )
    elif constraint.kind == "balance_weekdays":
        raw_penalty = _balance_weekdays_penalty(
            constraint,
            solver_input,
            assignments,
        )
    elif constraint.kind == "preferred_time_window":
        raw_penalty = _preferred_time_window_penalty(
            constraint,
            solver_input,
            assignments,
        )
    elif constraint.kind == "faculty_preferred_time_windows":
        raw_penalty = _faculty_preferred_windows_penalty(
            constraint,
            solver_input,
            assignments,
        )
    else:
        raw_penalty = _preferred_rooms_penalty(
            constraint,
            solver_input,
            assignments,
        )

    try:
        normalized_weight = normalize_integer_weight(constraint.weight)
    except SoftScoringConfigurationError as exc:
        raise SoftScoringConfigurationError(
            constraint_id=constraint.constraint_id,
            kind=constraint.kind,
            detail=exc.detail,
        ) from exc
    return SoftConstraintScore(
        constraint_id=constraint.constraint_id,
        kind=constraint.kind,
        scope_key=constraint.scope_key,
        raw_penalty=raw_penalty,
        normalized_weight=normalized_weight,
        contribution=raw_penalty * normalized_weight,
    )


class AlternativeScorer:
    """Score and rank complete in-memory feasible alternatives."""

    def score(
        self,
        solver_input: GenerationSolverInput,
        search_result: AlternativeSearchResult,
        *,
        candidate_sets_by_key: Mapping[str, MeetingCandidateSet],
    ) -> ScoredAlternativeResult:
        if candidate_sets_by_key is None:
            raise SoftScoringConfigurationError(
                constraint_id=None,
                kind="candidate_sets",
                detail="Candidate sets are required for every expected meeting.",
            )
        required_meeting_keys = tuple(
            meeting.meeting_key
            for meeting in solver_input.meetings
        )
        required_key_set = set(required_meeting_keys)
        candidate_key_set = set(candidate_sets_by_key)
        missing_candidate_sets = sorted(required_key_set - candidate_key_set)
        unexpected_candidate_sets = sorted(candidate_key_set - required_key_set)
        if missing_candidate_sets or unexpected_candidate_sets:
            details = []
            if missing_candidate_sets:
                details.append(
                    "missing candidate sets for " + ", ".join(missing_candidate_sets)
                )
            if unexpected_candidate_sets:
                details.append(
                    "unexpected candidate sets for "
                    + ", ".join(unexpected_candidate_sets)
                )
            raise SoftScoringConfigurationError(
                constraint_id=None,
                kind="candidate_sets",
                detail="Candidate sets do not match required meetings: "
                + "; ".join(details),
            )
        inconsistent_candidate_sets = sorted(
            meeting_key
            for meeting_key, candidate_set in candidate_sets_by_key.items()
            if not isinstance(candidate_set, MeetingCandidateSet)
            or candidate_set.meeting_key != meeting_key
        )
        if inconsistent_candidate_sets:
            raise SoftScoringConfigurationError(
                constraint_id=None,
                kind="candidate_sets",
                detail="Candidate-set keys do not match their meeting keys: "
                + ", ".join(inconsistent_candidate_sets),
            )

        applicable_constraints = [
            constraint
            for constraint in solver_input.scheduling_constraints
            if _constraint_is_applicable(constraint, solver_input)
        ]
        ranked: list[RankedTimetableAlternative] = []

        for alternative in search_result.alternatives:
            if alternative.status not in (
                FeasibilityStatus.FEASIBLE,
                FeasibilityStatus.OPTIMAL,
            ):
                raise SoftScoringConfigurationError(
                    constraint_id=None,
                    kind="alternative",
                    detail="Only complete FEASIBLE or OPTIMAL alternatives may be scored.",
                )
            validation_error = CPSATFeasibilitySolver._validate_complete_assignments(
                required_meeting_keys=required_meeting_keys,
                candidate_sets_by_key=dict(candidate_sets_by_key),
                assignments=alternative.assignments,
            )
            if validation_error is not None:
                raise SoftScoringConfigurationError(
                    constraint_id=None,
                    kind="alternative",
                    detail=validation_error,
                )

            breakdown = tuple(
                _score_constraint(
                    constraint,
                    solver_input,
                    alternative.assignments,
                )
                for constraint in sorted(
                    applicable_constraints,
                    key=lambda item: (
                        item.constraint_id,
                        item.kind,
                        item.scope_key,
                    ),
                )
            )
            signature = CPSATAlternativeGenerator.signature(alternative)
            ranked.append(
                RankedTimetableAlternative(
                    rank=0,
                    total_penalty=sum(item.contribution for item in breakdown),
                    signature=signature,
                    alternative=alternative,
                    breakdown=breakdown,
                )
            )

        ranked.sort(
            key=lambda item: (
                item.total_penalty,
                tuple(astuple(signature_item) for signature_item in item.signature),
            )
        )
        final = tuple(
            RankedTimetableAlternative(
                rank=index,
                total_penalty=item.total_penalty,
                signature=item.signature,
                alternative=item.alternative,
                breakdown=item.breakdown,
            )
            for index, item in enumerate(ranked, start=1)
        )
        return ScoredAlternativeResult(
            ranked_alternatives=final,
            alternatives_preserved=len(search_result.alternatives),
        )

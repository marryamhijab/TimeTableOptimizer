"""Synthetic offline tests for Phase 2 soft scoring and ranking."""

from datetime import date
from dataclasses import replace
from types import MappingProxyType

import pytest

from app.services.generation.solver import (
    AlternativeSearchResult,
    AlternativeStopReason,
    AlternativeScorer,
    FeasibilityStatus,
    FeasibilitySolverResult,
    SelectedMeetingAssignment,
    SoftScoringConfigurationError,
    normalize_integer_weight,
)
from app.services.generation.solver.candidates import (
    MeetingCandidate,
    MeetingCandidateSet,
)
from app.services.generation.solver.input import (
    ClassMeetingInput,
    FacultyInput,
    GenerationSolverInput,
    RoomInput,
    RoomRequirementsInput,
    SchedulingConstraintInput,
    SectionInput,
)


def meeting(meeting_key: str = "meeting-1", course_id: str = "course-1") -> ClassMeetingInput:
    return ClassMeetingInput(
        meeting_key=meeting_key,
        offering_id=f"offering-{meeting_key}",
        section_id="section-1",
        course_id=course_id,
        offering_component_code="LECTURE",
        requirement_component_code="LECTURE",
        requirement_index=0,
        weekly_meeting_index=1,
        required_duration_minutes=60,
        eligible_instructor_ids=("faculty-1",),
        instructor_assignment_semantics="eligible_choices",
        room_requirements=RoomRequirementsInput(
            allowed_room_types=("classroom",),
            required_room_type="classroom",
            required_features=(),
            expected_enrollment=60,
            enrollment_source="offering.expected_enrollment",
        ),
    )


def constraint(
    *,
    kind: str,
    parameters: dict[str, object] | None = None,
    strength: str = "soft",
    scope_type: str = "institution",
    scope_id: str | None = None,
    weight: float | None = 1.0,
    status: str = "active",
    effective_term_id: str | None = None,
) -> SchedulingConstraintInput:
    return SchedulingConstraintInput(
        constraint_id=f"constraint-{kind}",
        constraint_code=kind.upper(),
        scope_type=scope_type,
        scope_key="institution" if scope_type == "institution" else f"{scope_type}:{scope_id}",
        scope_id=scope_id,
        kind=kind,
        strength=strength,
        parameters=MappingProxyType(parameters or {}),
        weight=weight,
        effective_term_id=effective_term_id,
        faculty_availability_default=None,
        status=status,
    )


def solver_input(
    meetings: tuple[ClassMeetingInput, ...],
    constraints: tuple[SchedulingConstraintInput, ...] = (),
) -> GenerationSolverInput:
    return GenerationSolverInput(
        department_id="department-1",
        academic_term_id="term-1",
        academic_term_timezone="UTC",
        academic_term_start_date=date(2026, 8, 1),
        academic_term_end_date=date(2026, 12, 15),
        semester_number=3,
        sections=(
            SectionInput(
                section_id="section-1",
                program_id="program-1",
                academic_term_id="term-1",
                semester_number=3,
                section_code="A",
                is_active=True,
                student_count=55,
            ),
        ),
        meetings=meetings,
        faculty=(
            FacultyInput(
                faculty_id="faculty-1",
                employee_code="F001",
                department_id="department-1",
                eligible_course_ids=tuple(item.course_id for item in meetings),
                is_active=True,
            ),
        ),
        rooms=(
            RoomInput(
                room_id="room-1",
                room_code="CSE-101",
                room_type="classroom",
                capacity=80,
                default_allocation_policy="shared",
                department_id="department-1",
                is_active=True,
                features=(),
            ),
            RoomInput(
                room_id="room-2",
                room_code="CSE-102",
                room_type="classroom",
                capacity=80,
                default_allocation_policy="shared",
                department_id="department-1",
                is_active=True,
                features=(),
            ),
        ),
        room_allocations=(),
        faculty_availability=(),
        scheduling_constraints=constraints,
        faculty_availability_default=None,
        policy_snapshot=MappingProxyType({}),
        scope_revisions=(),
        snapshot_hash="c" * 64,
    )


def assignment(
    meeting_key: str,
    *,
    weekday: str = "monday",
    start: int = 480,
    end: int = 540,
    faculty_id: str = "faculty-1",
    room_id: str = "room-1",
    course_id: str = "course-1",
) -> SelectedMeetingAssignment:
    return SelectedMeetingAssignment(
        meeting_key=meeting_key,
        offering_id=f"offering-{meeting_key}",
        section_id="section-1",
        course_id=course_id,
        component_code="LECTURE",
        weekly_meeting_index=1,
        weekday=weekday,
        start_minute=start,
        end_minute=end,
        instructor_id=faculty_id,
        room_id=room_id,
    )


def alternative(*assignments: SelectedMeetingAssignment) -> FeasibilitySolverResult:
    return FeasibilitySolverResult(
        status=FeasibilityStatus.FEASIBLE,
        assignments=tuple(assignments),
        infeasibility_info=(),
        cp_sat_status_name="FEASIBLE",
    )


def candidate_sets_for(
    *alternatives: FeasibilitySolverResult,
) -> dict[str, MeetingCandidateSet]:
    candidates_by_key: dict[str, list[MeetingCandidate]] = {}
    for result in alternatives:
        for selected in result.assignments:
            candidates_by_key.setdefault(selected.meeting_key, []).append(
                MeetingCandidate(
                    meeting_key=selected.meeting_key,
                    weekday=selected.weekday,
                    start_minute=selected.start_minute,
                    end_minute=selected.end_minute,
                    instructor_id=selected.instructor_id,
                    room_id=selected.room_id,
                )
            )
    return {
        meeting_key: MeetingCandidateSet(meeting_key, tuple(candidates))
        for meeting_key, candidates in candidates_by_key.items()
    }


def search(*alternatives: FeasibilitySolverResult) -> AlternativeSearchResult:
    return AlternativeSearchResult(
        alternatives=tuple(alternatives),
        attempts=(),
        alternatives_generated=len(alternatives),
        requested_limit_reached=False,
        search_space_exhausted=False,
        time_budget_exhausted=False,
        time_budget_expired=False,
        stop_reason=AlternativeStopReason.SEARCH_SPACE_EXHAUSTED,
    )


def score(
    solver_input: GenerationSolverInput,
    search_result: AlternativeSearchResult,
) -> object:
    return AlternativeScorer().score(
        solver_input,
        search_result,
        candidate_sets_by_key=candidate_sets_for(*search_result.alternatives),
    )


def test_minimize_section_gaps_prefers_compact_same_weekday_schedule() -> None:
    compact = alternative(
        assignment("meeting-1", start=480, end=540),
        assignment("meeting-2", start=540, end=600),
    )
    spread = alternative(
        assignment("meeting-1", start=480, end=540),
        assignment("meeting-2", start=600, end=660),
    )
    score_input = solver_input(
        (meeting("meeting-1"), meeting("meeting-2")),
        (constraint(kind="minimize_section_gaps"),),
    )

    scored = score(score_input, search(compact, spread))

    assert [item.total_penalty for item in scored.ranked_alternatives] == [0, 60000]
    assert len(scored.ranked_alternatives) == 2
    assert scored.alternatives_preserved == 2


def test_balance_weekdays_uses_only_configured_weekdays() -> None:
    balanced = alternative(
        assignment("meeting-1", weekday="monday"),
        assignment("meeting-2", weekday="tuesday"),
    )
    monday_heavy = alternative(
        assignment("meeting-1", weekday="monday"),
        assignment("meeting-2", weekday="monday"),
    )
    score_input = solver_input(
        (meeting("meeting-1"), meeting("meeting-2")),
        (
            constraint(
                kind="balance_weekdays",
                parameters={"weekdays": ["monday", "tuesday"]},
            ),
        ),
    )

    scored = score(score_input, search(monday_heavy, balanced))

    assert scored.ranked_alternatives[0].alternative is balanced


def test_preferred_time_window_penalty_is_explainable() -> None:
    early = alternative(assignment("meeting-1", start=480, end=540))
    preferred = alternative(assignment("meeting-1", start=540, end=600))
    score_input = solver_input(
        (meeting("meeting-1"),),
        (
            constraint(
                kind="preferred_time_window",
                parameters={
                    "start_minute": 540,
                    "end_minute": 600,
                    "penalty_per_minute": 2,
                },
            ),
        ),
    )

    scored = score(score_input, search(early, preferred))
    breakdown = scored.ranked_alternatives[0].breakdown[0]

    assert scored.ranked_alternatives[0].alternative is preferred
    assert breakdown.raw_penalty == 0
    assert breakdown.contribution == 0


def test_faculty_preference_windows_use_union_coverage() -> None:
    fully_covered = alternative(
        assignment("meeting-1", start=480, end=540),
    )
    partially_covered = alternative(
        assignment("meeting-1", start=500, end=560),
    )
    score_input = solver_input(
        (meeting("meeting-1"),),
        (
            constraint(
                kind="faculty_preferred_time_windows",
                scope_type="faculty",
                scope_id="faculty-1",
                parameters={
                    "windows": [
                        {"start_minute": 480, "end_minute": 510},
                        {"start_minute": 510, "end_minute": 540},
                    ],
                    "penalty_per_minute": 1,
                },
            ),
        ),
    )

    scored = score(score_input, search(partially_covered, fully_covered))

    assert scored.ranked_alternatives[0].alternative is fully_covered
    assert scored.ranked_alternatives[0].breakdown[0].raw_penalty == 0


def test_preferred_rooms_use_canonical_ids_and_rank_penalties() -> None:
    room_one = alternative(
        assignment("meeting-1", room_id="room-1"),
    )
    room_two = alternative(
        assignment("meeting-1", room_id="room-2"),
    )
    score_input = solver_input(
        (meeting("meeting-1"),),
        (
            constraint(
                kind="preferred_rooms",
                parameters={
                    "room_ids": ["room-1", "room-2"],
                    "rank_penalties": [0, 50],
                    "unpreferred_penalty": 100,
                },
            ),
        ),
    )

    scored = score(score_input, search(room_two, room_one))

    assert scored.ranked_alternatives[0].alternative is room_one
    assert scored.ranked_alternatives[1].breakdown[0].raw_penalty == 50


def test_decimal_weight_normalization_and_invalid_weights() -> None:
    assert normalize_integer_weight(0.25) == 250
    assert normalize_integer_weight(1.2345) == 1235
    for invalid in (-1.0, float("nan"), float("inf"), True):
        with pytest.raises(SoftScoringConfigurationError):
            normalize_integer_weight(invalid)


def test_scope_active_status_and_effective_term_filtering() -> None:
    soft = alternative(assignment("meeting-1"))
    score_input = solver_input(
        (meeting("meeting-1"),),
        (
            constraint(
                kind="preferred_rooms",
                scope_type="faculty",
                scope_id="faculty-1",
                parameters={"room_ids": ["room-2"]},
            ),
            constraint(
                kind="preferred_rooms",
                scope_type="faculty",
                scope_id="faculty-1",
                parameters={"room_ids": ["room-1"]},
                status="inactive",
            ),
            constraint(
                kind="preferred_rooms",
                scope_type="faculty",
                scope_id="faculty-1",
                parameters={"room_ids": ["room-1"]},
                effective_term_id="other-term",
            ),
        ),
    )

    scored = score(score_input, search(soft))

    assert len(scored.ranked_alternatives) == 1
    assert len(scored.ranked_alternatives[0].breakdown) == 1


def test_faculty_scope_does_not_apply_to_another_faculty_member() -> None:
    assigned_to_other_faculty = alternative(
        assignment("meeting-1", faculty_id="faculty-2", room_id="room-1")
    )
    score_input = solver_input(
        (meeting("meeting-1"),),
        (
            constraint(
                kind="preferred_rooms",
                scope_type="faculty",
                scope_id="faculty-1",
                parameters={
                    "room_ids": ["room-2"],
                    "unpreferred_penalty": 10,
                },
            ),
        ),
    )
    faculty_two = FacultyInput(
        faculty_id="faculty-2",
        employee_code="F002",
        department_id="department-1",
        eligible_course_ids=("course-1",),
        is_active=True,
    )
    score_input = replace(
        score_input,
        faculty=score_input.faculty + (faculty_two,),
    )

    scored = score(score_input, search(assigned_to_other_faculty))

    assert scored.ranked_alternatives[0].breakdown[0].raw_penalty == 0
    assert scored.ranked_alternatives[0].total_penalty == 0


def test_institution_scope_applies_globally_across_meeting_resources_and_scopes() -> None:
    second_meeting = replace(
        meeting("meeting-2", course_id="course-2"),
        section_id="section-2",
    )
    first_assignment = assignment("meeting-1", room_id="room-1")
    second_assignment = replace(
        assignment(
            "meeting-2",
            faculty_id="faculty-2",
            room_id="room-2",
            course_id="course-2",
        ),
        section_id="section-2",
    )
    alternative_result = alternative(first_assignment, second_assignment)
    institution_constraint = constraint(
        kind="preferred_rooms",
        scope_type="institution",
        parameters={
            "room_ids": ["preferred-room"],
            "unpreferred_penalty": 10,
        },
    )
    score_input = replace(
        solver_input(
            (meeting("meeting-1"), second_meeting),
            (institution_constraint,),
        ),
        department_id="another-department",
    )

    scored = score(score_input, search(alternative_result))

    assert len(scored.ranked_alternatives[0].breakdown) == 1
    assert scored.ranked_alternatives[0].breakdown[0].raw_penalty == 20
    assert scored.ranked_alternatives[0].total_penalty == 20000


@pytest.mark.parametrize(
    ("scope_type", "matching_scope_id", "nonmatching_scope_id"),
    (
        ("department", "department-1", "other-department"),
        ("program", "program-1", "other-program"),
        ("section", "section-1", "other-section"),
        ("course", "course-1", "other-course"),
        ("room", "room-1", "other-room"),
    ),
)
def test_department_program_section_course_and_room_scope_matching(
    scope_type: str,
    matching_scope_id: str,
    nonmatching_scope_id: str,
) -> None:
    soft = alternative(assignment("meeting-1", room_id="room-1"))

    def raw_penalty_for(scope_id: str) -> int:
        score_input = solver_input(
            (meeting("meeting-1"),),
            (
                constraint(
                    kind="preferred_rooms",
                    scope_type=scope_type,
                    scope_id=scope_id,
                    parameters={
                        "room_ids": ["room-2"],
                        "unpreferred_penalty": 10,
                    },
                ),
            ),
        )
        scored = score(score_input, search(soft))
        return scored.ranked_alternatives[0].breakdown[0].raw_penalty

    assert raw_penalty_for(matching_scope_id) == 10
    assert raw_penalty_for(nonmatching_scope_id) == 0


def test_unknown_soft_kind_and_hard_constraint_are_reported_correctly() -> None:
    score_input = solver_input(
        (meeting("meeting-1"),),
        (
            constraint(kind="unsupported_kind"),
            constraint(kind="preferred_rooms", strength="hard"),
        ),
    )

    with pytest.raises(
        SoftScoringConfigurationError,
        match="Unsupported soft constraint kind",
    ):
        score(score_input, search(alternative(assignment("meeting-1"))))


def test_unsupported_parameters_fail_closed() -> None:
    score_input = solver_input(
        (meeting("meeting-1"),),
        (
            constraint(
                kind="preferred_time_window",
                parameters={
                    "start_minute": 480,
                    "end_minute": 600,
                    "unexpected": 1,
                },
            ),
        ),
    )

    with pytest.raises(
        SoftScoringConfigurationError,
        match="Unsupported parameter",
    ):
        score(score_input, search(alternative(assignment("meeting-1"))))


def test_ties_use_canonical_signature_and_preserve_all_alternatives() -> None:
    room_one = alternative(assignment("meeting-1", room_id="room-1"))
    room_two = alternative(assignment("meeting-1", room_id="room-2"))
    score_input = solver_input(
        (meeting("meeting-1"),),
        (),
    )

    scored = score(score_input, search(room_two, room_one))

    assert len(scored.ranked_alternatives) == 2
    assert scored.alternatives_preserved == 2
    assert scored.ranked_alternatives[0].alternative is room_one


def test_tie_breaking_uses_fields_from_the_complete_canonical_signature() -> None:
    later_signature = alternative(
        replace(
            assignment("meeting-1"),
            offering_id="z-offering",
        )
    )
    earlier_signature = alternative(assignment("meeting-1"))
    score_input = solver_input((meeting("meeting-1"),))

    scored = AlternativeScorer().score(
        score_input,
        search(later_signature, earlier_signature),
        candidate_sets_by_key=candidate_sets_for(
            later_signature,
            earlier_signature,
        ),
    )

    assert scored.ranked_alternatives[0].alternative is earlier_signature
    assert scored.ranked_alternatives[1].alternative is later_signature


def test_scoring_rejects_missing_candidate_sets() -> None:
    first = meeting("meeting-1")
    second = meeting("meeting-2")
    complete = alternative(
        assignment("meeting-1"),
        assignment("meeting-2"),
    )
    candidates = candidate_sets_for(complete)
    candidates.pop("meeting-2")

    with pytest.raises(
        SoftScoringConfigurationError,
        match="missing candidate sets for meeting-2",
    ):
        AlternativeScorer().score(
            solver_input((first, second)),
            search(complete),
            candidate_sets_by_key=candidates,
        )


def test_scoring_rejects_incomplete_assignments() -> None:
    first = meeting("meeting-1")
    second = meeting("meeting-2")
    valid = alternative(
        assignment("meeting-1"),
        assignment("meeting-2"),
    )
    incomplete = alternative(assignment("meeting-1"))

    with pytest.raises(
        SoftScoringConfigurationError,
        match="Incomplete extracted assignments: missing meeting-2",
    ):
        AlternativeScorer().score(
            solver_input((first, second)),
            search(incomplete),
            candidate_sets_by_key=candidate_sets_for(valid),
        )


def test_scoring_rejects_duplicate_assignments() -> None:
    first = meeting("meeting-1")
    second = meeting("meeting-2")
    valid = alternative(
        assignment("meeting-1"),
        assignment("meeting-2"),
    )
    duplicate = alternative(
        assignment("meeting-1"),
        assignment("meeting-1", start=540, end=600),
        assignment("meeting-2"),
    )

    with pytest.raises(
        SoftScoringConfigurationError,
        match="Duplicate meeting assignments: meeting-1",
    ):
        AlternativeScorer().score(
            solver_input((first, second)),
            search(duplicate),
            candidate_sets_by_key=candidate_sets_for(valid, duplicate),
        )


def test_scoring_rejects_unexpected_meeting_keys() -> None:
    first = meeting("meeting-1")
    second = meeting("meeting-2")
    valid = alternative(
        assignment("meeting-1"),
        assignment("meeting-2"),
    )
    unexpected = alternative(
        assignment("meeting-1"),
        assignment("meeting-2"),
        assignment("unexpected"),
    )

    with pytest.raises(
        SoftScoringConfigurationError,
        match="Unexpected meeting assignments: unexpected",
    ):
        AlternativeScorer().score(
            solver_input((first, second)),
            search(unexpected),
            candidate_sets_by_key=candidate_sets_for(valid),
        )


def test_scoring_rejects_candidate_membership_mismatch() -> None:
    expected = alternative(assignment("meeting-1", room_id="room-1"))
    mismatched = alternative(assignment("meeting-1", room_id="room-2"))

    with pytest.raises(
        SoftScoringConfigurationError,
        match="does not belong to supplied candidates: meeting-1",
    ):
        AlternativeScorer().score(
            solver_input((meeting("meeting-1"),)),
            search(mismatched),
            candidate_sets_by_key=candidate_sets_for(expected),
        )

"""Synthetic offline tests for multiple feasible CP-SAT alternatives."""

from dataclasses import replace
from datetime import date
from types import MappingProxyType

from app.services.generation.solver import (
    AlternativeSearchOptions,
    AlternativeStopReason,
    CPSATAlternativeGenerator,
    CPSATFeasibilitySolver,
    CandidateGenerationResult,
    FeasibilityStatus,
    FeasibilitySolverResult,
    MeetingCandidate,
    MeetingCandidateSet,
    SelectedMeetingAssignment,
    AlternativeSearchError,
)
from app.services.generation.solver.input import (
    ClassMeetingInput,
    FacultyInput,
    GenerationSolverInput,
    RoomInput,
    RoomRequirementsInput,
    SectionInput,
)


def make_meeting(meeting_key: str = "meeting-1") -> ClassMeetingInput:
    return ClassMeetingInput(
        meeting_key=meeting_key,
        offering_id=f"offering-{meeting_key}",
        section_id="section-1",
        course_id=f"course-{meeting_key}",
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
            required_features=("projector",),
            expected_enrollment=60,
            enrollment_source="offering.expected_enrollment",
        ),
    )


def make_solver_input(*meetings: ClassMeetingInput) -> GenerationSolverInput:
    section_by_id = {}
    for meeting in meetings:
        section_by_id.setdefault(
            meeting.section_id,
            SectionInput(
                section_id=meeting.section_id,
                program_id="program-1",
                academic_term_id="term-1",
                semester_number=meeting.semester_number or 3,
                section_code=meeting.section_id,
                is_active=True,
                student_count=55,
            ),
        )
    return GenerationSolverInput(
        department_id="department-1",
        academic_term_id="term-1",
        academic_term_timezone="UTC",
        academic_term_start_date=date(2026, 8, 1),
        academic_term_end_date=date(2026, 12, 15),
        semester_number=3,
        sections=tuple(section_by_id.values()),
        meetings=tuple(meetings),
        faculty=(
            FacultyInput(
                faculty_id="faculty-1",
                employee_code="F001",
                department_id="department-1",
                eligible_course_ids=tuple(meeting.course_id for meeting in meetings),
                is_active=True,
            ),
            FacultyInput(
                faculty_id="faculty-2",
                employee_code="F002",
                department_id="department-1",
                eligible_course_ids=tuple(meeting.course_id for meeting in meetings),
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
                features=("projector",),
            ),
            RoomInput(
                room_id="room-2",
                room_code="CSE-102",
                room_type="classroom",
                capacity=80,
                default_allocation_policy="shared",
                department_id="department-1",
                is_active=True,
                features=("projector",),
            ),
        ),
        room_allocations=(),
        faculty_availability=(),
        scheduling_constraints=(),
        faculty_availability_default=None,
        policy_snapshot=MappingProxyType({}),
        scope_revisions=(),
        snapshot_hash="b" * 64,
    )


def test_alternative_limit_is_positive_and_bounded() -> None:
    from app.services.generation.solver import AlternativeSearchOptions

    assert AlternativeSearchOptions(alternative_limit=1).alternative_limit == 1
    try:
        AlternativeSearchOptions(alternative_limit=101)
    except AlternativeSearchError:
        pass
    else:
        raise AssertionError("Expected practical alternative limit validation")


def candidate_result(*sets: MeetingCandidateSet) -> CandidateGenerationResult:
    return CandidateGenerationResult(tuple(sets))


def test_distinct_rooms_generate_distinct_alternatives() -> None:
    meeting = make_meeting()
    candidates = candidate_result(
        MeetingCandidateSet(
            "meeting-1",
            (
                MeetingCandidate("meeting-1", "monday", 480, 540, "faculty-1", "room-1"),
                MeetingCandidate("meeting-1", "monday", 480, 540, "faculty-1", "room-2"),
            ),
        )
    )
    searched = CPSATAlternativeGenerator(
        options=AlternativeSearchOptions(
            alternative_limit=2,
            overall_time_budget_seconds=5,
            per_attempt_time_limit_seconds=2,
        )
    ).generate(make_solver_input(meeting), candidates)

    assert searched.alternatives_generated == 2
    assert searched.requested_limit_reached
    assert {item.assignments[0].room_id for item in searched.alternatives} == {
        "room-1",
        "room-2",
    }


def test_department_wide_alternatives_include_all_semesters_and_avoid_clashes() -> None:
    first = make_meeting("meeting-semester-3")
    second = make_meeting("meeting-semester-5")
    second = replace(
        second,
        section_id="section-2",
        semester_number=5,
    )
    first = replace(first, semester_number=3)
    candidates = candidate_result(
        MeetingCandidateSet(
            first.meeting_key,
            (
                MeetingCandidate(
                    first.meeting_key,
                    "monday",
                    480,
                    540,
                    "faculty-1",
                    "room-1",
                ),
                MeetingCandidate(
                    first.meeting_key,
                    "tuesday",
                    480,
                    540,
                    "faculty-1",
                    "room-1",
                ),
            ),
        ),
        MeetingCandidateSet(
            second.meeting_key,
            (
                MeetingCandidate(
                    second.meeting_key,
                    "monday",
                    480,
                    540,
                    "faculty-1",
                    "room-1",
                ),
                MeetingCandidate(
                    second.meeting_key,
                    "tuesday",
                    480,
                    540,
                    "faculty-1",
                    "room-1",
                ),
            ),
        ),
    )

    searched = CPSATAlternativeGenerator(
        options=AlternativeSearchOptions(
            alternative_limit=4,
            overall_time_budget_seconds=5,
            per_attempt_time_limit_seconds=2,
        )
    ).generate(make_solver_input(first, second), candidates)

    assert searched.alternatives_generated == 2
    for alternative in searched.alternatives:
        assert {item.meeting_key for item in alternative.assignments} == {
            first.meeting_key,
            second.meeting_key,
        }
        assert len({item.weekday for item in alternative.assignments}) == 2


def test_distinct_instructors_generate_distinct_alternatives() -> None:
    meeting = make_meeting()
    candidates = candidate_result(
        MeetingCandidateSet(
            "meeting-1",
            (
                MeetingCandidate("meeting-1", "monday", 480, 540, "faculty-1", "room-1"),
                MeetingCandidate("meeting-1", "monday", 480, 540, "faculty-2", "room-1"),
            ),
        )
    )
    searched = CPSATAlternativeGenerator(
        options=AlternativeSearchOptions(alternative_limit=2)
    ).generate(make_solver_input(meeting), candidates)

    assert searched.alternatives_generated == 2
    assert {item.assignments[0].instructor_id for item in searched.alternatives} == {
        "faculty-1",
        "faculty-2",
    }


def test_distinct_times_generate_distinct_alternatives() -> None:
    meeting = make_meeting()
    candidates = candidate_result(
        MeetingCandidateSet(
            "meeting-1",
            (
                MeetingCandidate("meeting-1", "monday", 480, 540, "faculty-1", "room-1"),
                MeetingCandidate("meeting-1", "monday", 540, 600, "faculty-1", "room-1"),
            ),
        )
    )
    searched = CPSATAlternativeGenerator(
        options=AlternativeSearchOptions(alternative_limit=2)
    ).generate(make_solver_input(meeting), candidates)

    assert searched.alternatives_generated == 2
    assert {
        item.assignments[0].start_minute
        for item in searched.alternatives
    } == {480, 540}


def test_exact_duplicate_candidate_variables_produce_one_alternative() -> None:
    meeting = make_meeting()
    duplicate = MeetingCandidate(
        "meeting-1", "monday", 480, 540, "faculty-1", "room-1"
    )
    candidates = candidate_result(
        MeetingCandidateSet("meeting-1", (duplicate, duplicate))
    )
    searched = CPSATAlternativeGenerator(
        options=AlternativeSearchOptions(alternative_limit=10)
    ).generate(make_solver_input(meeting), candidates)

    assert searched.alternatives_generated == 1
    assert searched.search_space_exhausted
    assert searched.stop_reason == AlternativeStopReason.SEARCH_SPACE_EXHAUSTED


def test_no_good_handles_different_semantic_duplicate_multiplicity() -> None:
    first = make_meeting("meeting-1")
    second = make_meeting("meeting-2")
    solver_input = make_solver_input(first, second)

    exact_first = MeetingCandidate(
        "meeting-1", "monday", 480, 540, "faculty-1", "room-1"
    )
    different_first = MeetingCandidate(
        "meeting-1", "monday", 480, 540, "faculty-1", "room-2"
    )
    exact_second = MeetingCandidate(
        "meeting-2", "monday", 480, 540, "faculty-1", "room-1"
    )
    different_second = MeetingCandidate(
        "meeting-2", "monday", 540, 600, "faculty-1", "room-2"
    )
    candidates = candidate_result(
        MeetingCandidateSet(
            "meeting-1",
            (exact_first, exact_first, exact_first, different_first),
        ),
        MeetingCandidateSet(
            "meeting-2",
            (exact_second, different_second),
        ),
    )

    feasibility = CPSATFeasibilitySolver(max_time_seconds=2.0)
    context = feasibility.build_model(solver_input, candidates)
    assert not isinstance(context, FeasibilitySolverResult)

    previous = FeasibilitySolverResult(
        status=FeasibilityStatus.OPTIMAL,
        assignments=(
            SelectedMeetingAssignment(
                meeting_key="meeting-1",
                offering_id="offering-meeting-1",
                section_id="section-1",
                course_id="course-meeting-1",
                component_code="LECTURE",
                weekly_meeting_index=1,
                weekday="monday",
                start_minute=480,
                end_minute=540,
                instructor_id="faculty-1",
                room_id="room-1",
            ),
            SelectedMeetingAssignment(
                meeting_key="meeting-2",
                offering_id="offering-meeting-2",
                section_id="section-1",
                course_id="course-meeting-2",
                component_code="LECTURE",
                weekly_meeting_index=1,
                weekday="monday",
                start_minute=480,
                end_minute=540,
                instructor_id="faculty-1",
                room_id="room-1",
            ),
        ),
        infeasibility_info=(),
        cp_sat_status_name="OPTIMAL",
    )

    alternative_generator = CPSATAlternativeGenerator(
        options=AlternativeSearchOptions(alternative_limit=2)
    )
    alternative_generator._add_no_good(context, previous)
    next_result = feasibility.solve_context(context, max_time_seconds=2.0)

    assert next_result.status in (
        FeasibilityStatus.FEASIBLE,
        FeasibilityStatus.OPTIMAL,
    )
    assert next_result.assignments != ()
    returned_signature = alternative_generator.signature(next_result)
    previous_signature = alternative_generator.signature(previous)
    assert returned_signature != previous_signature


def test_exhaustion_after_one_unique_alternative() -> None:
    meeting = make_meeting()
    candidates = candidate_result(
        MeetingCandidateSet(
            "meeting-1",
            (
                MeetingCandidate(
                    "meeting-1", "monday", 480, 540, "faculty-1", "room-1"
                ),
            ),
        )
    )
    searched = CPSATAlternativeGenerator(
        options=AlternativeSearchOptions(alternative_limit=10)
    ).generate(make_solver_input(meeting), candidates)

    assert searched.alternatives_generated == 1
    assert searched.search_space_exhausted


def test_requested_limit_is_reported() -> None:
    meeting = make_meeting()
    candidates = candidate_result(
        MeetingCandidateSet(
            "meeting-1",
            (
                MeetingCandidate("meeting-1", "monday", 480, 540, "faculty-1", "room-1"),
                MeetingCandidate("meeting-1", "monday", 540, 600, "faculty-1", "room-1"),
                MeetingCandidate("meeting-1", "monday", 600, 660, "faculty-1", "room-1"),
            ),
        )
    )
    searched = CPSATAlternativeGenerator(
        options=AlternativeSearchOptions(alternative_limit=2)
    ).generate(make_solver_input(meeting), candidates)

    assert searched.requested_limit_reached
    assert searched.alternatives_generated == 2


def test_empty_candidates_are_infeasible_first_attempt() -> None:
    meeting = make_meeting()
    candidates = candidate_result(MeetingCandidateSet("meeting-1", ()))
    searched = CPSATAlternativeGenerator().generate(
        make_solver_input(meeting),
        candidates,
    )

    assert searched.alternatives_generated == 0
    assert searched.search_space_exhausted
    assert searched.stop_reason == AlternativeStopReason.SEARCH_SPACE_EXHAUSTED


def test_timeout_preserves_existing_alternative(monkeypatch) -> None:
    meeting = make_meeting()
    candidates = candidate_result(
        MeetingCandidateSet(
            "meeting-1",
            (
                MeetingCandidate("meeting-1", "monday", 480, 540, "faculty-1", "room-1"),
            ),
        )
    )
    solver_input = make_solver_input(meeting)
    context_builder = CPSATFeasibilitySolver().build_model(solver_input, candidates)
    assert not isinstance(context_builder, FeasibilitySolverResult)

    complete = FeasibilitySolverResult(
        status=FeasibilityStatus.FEASIBLE,
        assignments=(
            SelectedMeetingAssignment(
                meeting_key="meeting-1",
                offering_id="offering-meeting-1",
                section_id="section-1",
                course_id="course-meeting-1",
                component_code="LECTURE",
                weekly_meeting_index=1,
                weekday="monday",
                start_minute=480,
                end_minute=540,
                instructor_id="faculty-1",
                room_id="room-1",
            ),
        ),
        infeasibility_info=(),
        cp_sat_status_name="FEASIBLE",
    )
    timed_out = FeasibilitySolverResult(
        status=FeasibilityStatus.TIME_LIMIT,
        assignments=(),
        infeasibility_info=("bounded solve time reached",),
        cp_sat_status_name="UNKNOWN",
    )
    outputs = iter((complete, timed_out))

    solver = CPSATFeasibilitySolver()
    monkeypatch.setattr(
        CPSATFeasibilitySolver,
        "solve_context",
        lambda self, context, max_time_seconds=None: next(outputs),
    )
    searched = CPSATAlternativeGenerator(
        options=AlternativeSearchOptions(alternative_limit=10),
        feasibility_solver=solver,
    ).generate(solver_input, candidates)

    assert searched.alternatives_generated == 1
    assert searched.time_budget_expired
    assert searched.stop_reason == AlternativeStopReason.TIME_BUDGET_EXPIRED


def test_unknown_status_returns_no_exhaustion(monkeypatch) -> None:
    meeting = make_meeting()
    candidates = candidate_result(
        MeetingCandidateSet(
            "meeting-1",
            (
                MeetingCandidate("meeting-1", "monday", 480, 540, "faculty-1", "room-1"),
            ),
        )
    )
    solver_input = make_solver_input(meeting)
    solver = CPSATFeasibilitySolver()
    monkeypatch.setattr(
        CPSATFeasibilitySolver,
        "solve_context",
        lambda self, context, max_time_seconds=None: FeasibilitySolverResult(
            status=FeasibilityStatus.UNKNOWN,
            assignments=(),
            infeasibility_info=("unknown",),
            cp_sat_status_name="UNKNOWN",
        ),
    )

    searched = CPSATAlternativeGenerator(
        feasibility_solver=solver,
    ).generate(solver_input, candidates)

    assert searched.alternatives_generated == 0
    assert not searched.search_space_exhausted
    assert searched.stop_reason == AlternativeStopReason.UNKNOWN_STATUS


def test_model_invalid_stops_immediately(monkeypatch) -> None:
    meeting = make_meeting()
    candidates = candidate_result(
        MeetingCandidateSet(
            "meeting-1",
            (
                MeetingCandidate("meeting-1", "monday", 480, 540, "faculty-1", "room-1"),
            ),
        )
    )
    solver_input = make_solver_input(meeting)
    solver = CPSATFeasibilitySolver()
    monkeypatch.setattr(
        CPSATFeasibilitySolver,
        "solve_context",
        lambda self, context, max_time_seconds=None: FeasibilitySolverResult(
            status=FeasibilityStatus.MODEL_INVALID,
            assignments=(),
            infeasibility_info=("invalid model",),
            cp_sat_status_name="MODEL_INVALID",
        ),
    )

    searched = CPSATAlternativeGenerator(
        feasibility_solver=solver,
    ).generate(solver_input, candidates)

    assert searched.alternatives_generated == 0
    assert searched.stop_reason == AlternativeStopReason.MODEL_INVALID
    assert searched.error_details == ("invalid model",)


def test_existing_hard_constraints_still_apply_in_alternatives() -> None:
    first = make_meeting("meeting-1")
    second = make_meeting("meeting-2")
    candidates = candidate_result(
        MeetingCandidateSet(
            "meeting-1",
            (
                MeetingCandidate("meeting-1", "monday", 480, 540, "faculty-1", "room-1"),
            ),
        ),
        MeetingCandidateSet(
            "meeting-2",
            (
                MeetingCandidate("meeting-2", "monday", 510, 570, "faculty-1", "room-1"),
            ),
        ),
    )
    searched = CPSATAlternativeGenerator().generate(
        make_solver_input(first, second),
        candidates,
    )

    assert searched.alternatives_generated == 0
    assert searched.search_space_exhausted

"""Synthetic offline tests for Phase 2 candidate generation."""

from dataclasses import replace
from datetime import date
from types import MappingProxyType

import pytest

from app.services.generation.solver import (
    CPSATFeasibilitySolver,
    FeasibilityStatus,
    MeetingCandidateGenerator,
    SolverCandidateConfigurationError,
    SolverCandidateInfeasibleError,
)
from app.services.generation.solver.input import (
    ClassMeetingInput,
    FacultyAvailabilityInput,
    FacultyInput,
    GenerationSolverInput,
    RoomAllocationInput,
    RoomInput,
    RoomRequirementsInput,
    SchedulingConstraintInput,
    SectionInput,
)


def build_solver_input(
    *,
    meetings: tuple[ClassMeetingInput, ...] | None = None,
    availability: tuple[FacultyAvailabilityInput, ...] | None = None,
    allocations: tuple[RoomAllocationInput, ...] | None = None,
    rooms: tuple[RoomInput, ...] | None = None,
    constraints: tuple[SchedulingConstraintInput, ...] | None = None,
    faculty: tuple[FacultyInput, ...] | None = None,
    faculty_default: str | None = "available_unless_blocked",
) -> GenerationSolverInput:
    meeting = ClassMeetingInput(
        meeting_key="offering-1:1:1",
        offering_id="offering-1",
        section_id="section-1",
        course_id="course-1",
        offering_component_code="LECTURE",
        requirement_component_code="LECTURE",
        requirement_index=0,
        weekly_meeting_index=1,
        required_duration_minutes=60,
        eligible_instructor_ids=("faculty-1",),
        instructor_assignment_semantics="unresolved_offering_instructor_assignment",
        room_requirements=RoomRequirementsInput(
            allowed_room_types=("classroom",),
            required_room_type="classroom",
            required_features=("projector",),
            expected_enrollment=60,
            enrollment_source="offering.expected_enrollment",
        ),
    )
    operating = SchedulingConstraintInput(
        constraint_id="constraint-operating",
        constraint_code="UNIVERSITY_OPERATING_HOURS",
        scope_type="institution",
        scope_key="institution",
        scope_id=None,
        kind="university_operating_hours",
        strength="hard",
        parameters=MappingProxyType({
            "weekdays": ("monday", "tuesday"),
            "start_minute": 480,
            "end_minute": 960,
        }),
        weight=None,
        effective_term_id=None,
        faculty_availability_default=None,
        status="active",
    )
    granularity = SchedulingConstraintInput(
        constraint_id="constraint-slot",
        constraint_code="TIME_SLOT_GRANULARITY",
        scope_type="institution",
        scope_key="institution",
        scope_id=None,
        kind="time_slot_granularity",
        strength="hard",
        parameters=MappingProxyType({"granularity_minutes": 30}),
        weight=None,
        effective_term_id=None,
        faculty_availability_default=None,
        status="active",
    )
    return GenerationSolverInput(
        department_id="department-1",
        academic_term_id="term-1",
        academic_term_timezone="Asia/Kolkata",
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
        meetings=(meeting,) if meetings is None else meetings,
        faculty=(
            FacultyInput(
                faculty_id="faculty-1",
                employee_code="F001",
                department_id="department-1",
                eligible_course_ids=("course-1",),
                is_active=True,
            ),
        ) if faculty is None else faculty,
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
        ) if rooms is None else rooms,
        room_allocations=(
            RoomAllocationInput(
                allocation_id="allocation-1",
                room_id="room-1",
                academic_term_id="term-1",
                allocation_key="shared-cse",
                scope_key="department:department-1",
                allocation_policy="shared",
                weekdays=("monday", "tuesday"),
                start_minute=480,
                end_minute=960,
                status="active",
                department_id="department-1",
                allowed_department_ids=None,
                allowed_semester_numbers=(3,),
                allowed_section_ids=("section-1",),
                effective_start_date=None,
                effective_end_date=None,
            ),
        ) if allocations is None else allocations,
        faculty_availability=(
            FacultyAvailabilityInput(
                availability_id="availability-1",
                faculty_id="faculty-1",
                academic_term_id="term-1",
                availability_type="available",
                weekdays=("monday", "tuesday"),
                start_minute=480,
                end_minute=960,
                status="active",
                effective_start_date=None,
                effective_end_date=None,
            ),
        ) if availability is None else availability,
        scheduling_constraints=(
            (operating, granularity)
            if constraints is None
            else constraints
        ),
        faculty_availability_default=faculty_default,
        policy_snapshot=MappingProxyType({
            "faculty_availability_default": faculty_default,
        }),
        scope_revisions=(),
        snapshot_hash="a" * 64,
    )


def test_valid_time_candidates_and_strict_closing_boundary() -> None:
    result = MeetingCandidateGenerator().generate(build_solver_input())
    candidates = result.meeting_candidates[0].candidates

    assert candidates
    assert all(480 <= candidate.start_minute for candidate in candidates)
    assert all(candidate.end_minute <= 960 for candidate in candidates)
    assert any(
        candidate.weekday == "monday"
        and candidate.start_minute == 900
        and candidate.end_minute == 960
        for candidate in candidates
    )
    assert not any(
        candidate.start_minute == 930
        for candidate in candidates
        if candidate.weekday == "monday"
    )


def test_meeting_ending_after_closing_time_is_infeasible() -> None:
    solver_input = build_solver_input()
    meeting = replace(
        solver_input.meetings[0],
        required_duration_minutes=510,
    )
    solver_input = replace(solver_input, meetings=(meeting,))

    with pytest.raises(SolverCandidateInfeasibleError, match="No valid candidate"):
        MeetingCandidateGenerator().generate(solver_input)


def test_unavailable_teacher_rejects_overlapping_candidates() -> None:
    unavailable = FacultyAvailabilityInput(
        availability_id="unavailable-1",
        faculty_id="faculty-1",
        academic_term_id="term-1",
        availability_type="unavailable",
        weekdays=("monday", "tuesday"),
        start_minute=480,
        end_minute=960,
        status="active",
        effective_start_date=None,
        effective_end_date=None,
    )
    solver_input = build_solver_input(availability=(unavailable,))

    with pytest.raises(SolverCandidateInfeasibleError, match="hard constraints"):
        MeetingCandidateGenerator().generate(solver_input)


def test_room_capacity_type_features_and_allocation_are_required() -> None:
    missing_capacity = replace(
        build_solver_input().rooms[0],
        capacity=None,
    )
    too_small = replace(
        build_solver_input().rooms[0],
        capacity=40,
    )
    wrong_type = replace(
        build_solver_input().rooms[0],
        room_type="laboratory",
    )
    missing_feature = replace(
        build_solver_input().rooms[0],
        features=("whiteboard",),
    )

    for room in (missing_capacity, too_small, wrong_type, missing_feature):
        solver_input = build_solver_input(rooms=(room,))
        with pytest.raises(SolverCandidateInfeasibleError, match="hard constraints"):
            MeetingCandidateGenerator().generate(solver_input)

    no_allocation = build_solver_input(allocations=())
    with pytest.raises(SolverCandidateInfeasibleError, match="hard constraints"):
        MeetingCandidateGenerator().generate(no_allocation)


def test_specific_room_pin_overrides_general_room_candidates() -> None:
    base = build_solver_input()
    room_two = replace(
        base.rooms[0],
        room_id="room-2",
        room_code="CSE-102",
    )
    allocation_two = replace(
        base.room_allocations[0],
        allocation_id="allocation-2",
        room_id="room-2",
    )
    meeting = replace(
        base.meetings[0],
        allowed_room_ids=("room-1", "room-2"),
        fixed_room_id="room-2",
    )

    result = MeetingCandidateGenerator().generate(
        build_solver_input(
            meetings=(meeting,),
            rooms=(*base.rooms, room_two),
            allocations=(*base.room_allocations, allocation_two),
        )
    )

    candidates = result.meeting_candidates[0].candidates
    assert {candidate.room_id for candidate in candidates} == {"room-2"}
    assert len({candidate.start_minute for candidate in candidates}) > 1


def test_unavailable_specific_room_does_not_fall_back_to_general_candidates() -> None:
    base = build_solver_input()
    room_two = replace(
        base.rooms[0],
        room_id="room-2",
        room_code="CSE-102",
    )
    meeting = replace(
        base.meetings[0],
        allowed_room_ids=("room-1", "room-2"),
        fixed_room_id="room-2",
    )

    with pytest.raises(SolverCandidateInfeasibleError, match="No valid candidate"):
        MeetingCandidateGenerator().generate(
            build_solver_input(
                meetings=(meeting,),
                rooms=(*base.rooms, room_two),
                allocations=base.room_allocations,
            )
        )


def test_general_room_candidates_and_fixed_time_are_hard_candidate_filters() -> None:
    base = build_solver_input()
    room_two = replace(
        base.rooms[0],
        room_id="room-2",
        room_code="CSE-102",
    )
    allocation_two = replace(
        base.room_allocations[0],
        allocation_id="allocation-2",
        room_id="room-2",
    )
    meeting = replace(
        base.meetings[0],
        allowed_room_ids=("room-2",),
        fixed_weekday="tuesday",
        fixed_start_minute=540,
        fixed_end_minute=600,
    )

    result = MeetingCandidateGenerator().generate(
        build_solver_input(
            meetings=(meeting,),
            rooms=(*base.rooms, room_two),
            allocations=(*base.room_allocations, allocation_two),
        )
    )
    candidates = result.meeting_candidates[0].candidates

    assert candidates
    assert {
        (candidate.weekday, candidate.start_minute, candidate.end_minute)
        for candidate in candidates
    } == {("tuesday", 540, 600)}
    assert {candidate.room_id for candidate in candidates} == {"room-2"}


def test_off_day_adjustment_keeps_fixed_day_time_and_specific_room() -> None:
    base = build_solver_input()
    room_two = replace(
        base.rooms[0],
        room_id="room-2",
        room_code="CSE-102",
    )
    allocation_two = replace(
        base.room_allocations[0],
        allocation_id="allocation-2",
        room_id="room-2",
    )
    meeting = replace(
        base.meetings[0],
        semester_number=3,
        allowed_room_ids=("room-1", "room-2"),
        fixed_room_id="room-2",
        fixed_weekday="tuesday",
        fixed_start_minute=540,
        fixed_end_minute=600,
    )
    solver_input = replace(
        build_solver_input(
            meetings=(meeting,),
            rooms=(*base.rooms, room_two),
            allocations=(*base.room_allocations, allocation_two),
        ),
        semester_numbers=(3,),
    )
    generator = MeetingCandidateGenerator()
    candidate_result = generator.generate(solver_input)

    solved = CPSATFeasibilitySolver(max_time_seconds=2).solve(
        solver_input,
        candidate_result,
        off_day_counts={3: 1},
        working_weekdays=generator.working_weekdays(solver_input),
    )

    assert solved.status in (FeasibilityStatus.FEASIBLE, FeasibilityStatus.OPTIMAL)
    assert [
        (
            item.weekday,
            item.start_minute,
            item.end_minute,
            item.room_id,
        )
        for item in solved.assignments
    ] == [("tuesday", 540, 600, "room-2")]


def test_confirmed_snapshot_working_days_intersect_operating_hours() -> None:
    solver_input = replace(
        build_solver_input(),
        confirmed_working_weekdays=("monday",),
    )

    result = MeetingCandidateGenerator().generate(solver_input)

    assert {
        candidate.weekday
        for candidate in result.meeting_candidates[0].candidates
    } == {"monday"}


def test_lab_meetings_only_use_laboratories() -> None:
    base = build_solver_input()
    laboratory = replace(
        base.rooms[0],
        room_id="lab-1",
        room_code="CSE-LAB-1",
        room_type="laboratory",
    )
    laboratory_allocation = replace(
        base.room_allocations[0],
        allocation_id="allocation-lab",
        room_id="lab-1",
    )
    lab_meeting = replace(
        base.meetings[0],
        room_requirements=replace(
            base.meetings[0].room_requirements,
            allowed_room_types=("laboratory",),
            required_room_type="laboratory",
        ),
    )

    result = MeetingCandidateGenerator().generate(
        build_solver_input(
            meetings=(lab_meeting,),
            rooms=(*base.rooms, laboratory),
            allocations=(*base.room_allocations, laboratory_allocation),
        )
    )

    assert {candidate.room_id for candidate in result.meeting_candidates[0].candidates} == {
        "lab-1"
    }


def test_room_permission_is_checked_for_each_meeting_semester_and_section() -> None:
    base = build_solver_input()
    first_meeting = replace(base.meetings[0], semester_number=3)
    second_meeting = replace(
        base.meetings[0],
        meeting_key="offering-2:1:1",
        offering_id="offering-2",
        section_id="section-2",
        semester_number=4,
    )
    second_allocation = replace(
        base.room_allocations[0],
        allocation_id="allocation-2",
        allowed_semester_numbers=(4,),
        allowed_section_ids=("section-2",),
    )

    result = MeetingCandidateGenerator().generate(
        build_solver_input(
            meetings=(first_meeting, second_meeting),
            allocations=(base.room_allocations[0], second_allocation),
        )
    )

    assert all(
        candidate_set.candidates
        for candidate_set in result.meeting_candidates
    )


def test_allocation_department_semester_section_and_window_restrictions() -> None:
    base = build_solver_input()
    base_allocation = base.room_allocations[0]

    restricted = (
        replace(base_allocation, department_id="other-department"),
        replace(base_allocation, allowed_semester_numbers=(4,)),
        replace(base_allocation, allowed_section_ids=("other-section",)),
        replace(base_allocation, weekdays=("wednesday",)),
        replace(base_allocation, end_minute=500),
    )

    for allocation in restricted:
        solver_input = build_solver_input(allocations=(allocation,))
        with pytest.raises(SolverCandidateInfeasibleError, match="hard constraints"):
            MeetingCandidateGenerator().generate(solver_input)


def test_missing_operating_hours_or_granularity_is_configuration_error() -> None:
    without_operating = build_solver_input(
        constraints=build_solver_input().scheduling_constraints[1:]
    )
    with pytest.raises(
        SolverCandidateConfigurationError,
        match="operating hours are missing",
    ):
        MeetingCandidateGenerator().generate(without_operating)

    without_granularity = build_solver_input(
        constraints=build_solver_input().scheduling_constraints[:1]
    )
    with pytest.raises(
        SolverCandidateConfigurationError,
        match="Slot granularity is missing",
    ):
        MeetingCandidateGenerator().generate(without_granularity)


def test_unresolved_multiple_instructor_assignment_is_infeasible() -> None:
    meeting = replace(
        build_solver_input().meetings[0],
        eligible_instructor_ids=("faculty-1", "faculty-2"),
    )
    solver_input = build_solver_input(meetings=(meeting,))

    with pytest.raises(
        SolverCandidateConfigurationError,
        match="unresolved assignment semantics",
    ):
        MeetingCandidateGenerator().generate(solver_input)


def test_adjacent_available_windows_cover_full_meeting() -> None:
    first = FacultyAvailabilityInput(
        availability_id="available-1",
        faculty_id="faculty-1",
        academic_term_id="term-1",
        availability_type="available",
        weekdays=("monday", "tuesday"),
        start_minute=480,
        end_minute=540,
        status="active",
        effective_start_date=None,
        effective_end_date=None,
    )
    second = replace(
        first,
        availability_id="available-2",
        start_minute=540,
        end_minute=600,
    )
    solver_input = build_solver_input(
        availability=(first, second),
        faculty_default="unavailable_unless_allowed",
    )

    result = MeetingCandidateGenerator().generate(solver_input)
    monday_480_candidates = [
        candidate
        for candidate in result.meeting_candidates[0].candidates
        if candidate.weekday == "monday"
        and candidate.start_minute == 480
        and candidate.end_minute == 540
    ]
    assert monday_480_candidates


def test_overlapping_available_windows_may_cover_full_meeting() -> None:
    first = FacultyAvailabilityInput(
        availability_id="available-1",
        faculty_id="faculty-1",
        academic_term_id="term-1",
        availability_type="available",
        weekdays=("monday", "tuesday"),
        start_minute=480,
        end_minute=570,
        status="active",
        effective_start_date=None,
        effective_end_date=None,
    )
    second = replace(
        first,
        availability_id="available-2",
        start_minute=540,
        end_minute=600,
    )
    solver_input = build_solver_input(
        availability=(first, second),
        faculty_default="unavailable_unless_allowed",
    )

    result = MeetingCandidateGenerator().generate(solver_input)
    assert any(
        candidate.weekday == "monday"
        and candidate.start_minute == 480
        and candidate.end_minute == 540
        for candidate in result.meeting_candidates[0].candidates
    )


def test_unavailable_window_precedes_available_windows_and_default() -> None:
    available = FacultyAvailabilityInput(
        availability_id="available-1",
        faculty_id="faculty-1",
        academic_term_id="term-1",
        availability_type="available",
        weekdays=("monday", "tuesday"),
        start_minute=480,
        end_minute=600,
        status="active",
        effective_start_date=None,
        effective_end_date=None,
    )
    unavailable = replace(
        available,
        availability_id="unavailable-1",
        availability_type="unavailable",
        start_minute=480,
        end_minute=960,
    )
    solver_input = build_solver_input(
        availability=(available, unavailable),
        faculty_default="available_unless_blocked",
    )

    with pytest.raises(SolverCandidateInfeasibleError, match="hard constraints"):
        MeetingCandidateGenerator().generate(solver_input)


def test_partial_active_available_window_rejects_instead_of_using_default() -> None:
    partial = FacultyAvailabilityInput(
        availability_id="available-1",
        faculty_id="faculty-1",
        academic_term_id="term-1",
        availability_type="available",
        weekdays=("monday", "tuesday"),
        start_minute=480,
        end_minute=510,
        status="active",
        effective_start_date=None,
        effective_end_date=None,
    )
    available_default = build_solver_input(
        availability=(partial,),
        faculty_default="available_unless_blocked",
    )

    with pytest.raises(SolverCandidateInfeasibleError, match="hard constraints"):
        MeetingCandidateGenerator().generate(available_default)


def test_no_active_available_windows_uses_available_unless_blocked_default() -> None:
    solver_input = build_solver_input(
        availability=(),
        faculty_default="available_unless_blocked",
    )

    result = MeetingCandidateGenerator().generate(solver_input)
    assert result.meeting_candidates


def test_multiple_eligible_instructors_are_separate_choices() -> None:
    meeting = replace(
        build_solver_input().meetings[0],
        eligible_instructor_ids=("faculty-1", "faculty-2"),
        instructor_assignment_semantics="eligible_choices",
    )
    faculty_2 = FacultyInput(
        faculty_id="faculty-2",
        employee_code="F002",
        department_id="department-1",
        eligible_course_ids=("course-1",),
        is_active=True,
    )
    base = build_solver_input()
    solver_input = build_solver_input(
        meetings=(meeting,),
        faculty=base.faculty + (faculty_2,),
    )

    result = MeetingCandidateGenerator().generate(solver_input)
    candidates = result.meeting_candidates[0].candidates
    instructor_ids = {candidate.instructor_id for candidate in candidates}

    assert instructor_ids == {"faculty-1", "faculty-2"}

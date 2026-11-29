"""Offline tests for semester-wise CP-SAT off-day constraints."""

from dataclasses import replace
from datetime import date
from types import MappingProxyType

from app.services.generation.solver import (
    CandidateGenerationResult,
    CPSATFeasibilitySolver,
    FeasibilityStatus,
    MeetingCandidate,
    MeetingCandidateSet,
    SelectedMeetingAssignment,
)
from app.services.generation.solver.input import (
    ClassMeetingInput,
    FacultyInput,
    GenerationSolverInput,
    RoomInput,
    RoomRequirementsInput,
    SectionInput,
)


def _meeting(key: str, section_id: str, semester: int) -> ClassMeetingInput:
    return ClassMeetingInput(
        meeting_key=key,
        offering_id=f"offering-{key}",
        section_id=section_id,
        course_id=f"course-{key}",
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
            expected_enrollment=20,
            enrollment_source="test",
        ),
        semester_number=semester,
    )


def _input(meetings: tuple[ClassMeetingInput, ...]) -> GenerationSolverInput:
    return GenerationSolverInput(
        department_id="department-1",
        academic_term_id="term-1",
        academic_term_timezone="UTC",
        academic_term_start_date=date(2026, 1, 1),
        academic_term_end_date=date(2026, 12, 31),
        semester_number=1,
        sections=(
            SectionInput(
                section_id="section-1",
                program_id="program-1",
                academic_term_id="term-1",
                semester_number=1,
                section_code="A",
                is_active=True,
                student_count=20,
            ),
            SectionInput(
                section_id="section-2",
                program_id="program-1",
                academic_term_id="term-1",
                semester_number=2,
                section_code="B",
                is_active=True,
                student_count=20,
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
                room_code="R1",
                room_type="classroom",
                capacity=30,
                default_allocation_policy="shared",
                department_id="department-1",
                is_active=True,
                features=(),
            ),
        ),
        room_allocations=(),
        faculty_availability=(),
        scheduling_constraints=(),
        faculty_availability_default=None,
        policy_snapshot=MappingProxyType({}),
        scope_revisions=(),
        snapshot_hash="a" * 64,
        semester_numbers=(1, 2),
    )


def _assignment(
    meeting: ClassMeetingInput,
    weekday: str,
    start_minute: int,
) -> SelectedMeetingAssignment:
    return SelectedMeetingAssignment(
        meeting_key=meeting.meeting_key,
        offering_id=meeting.offering_id,
        section_id=meeting.section_id,
        course_id=meeting.course_id,
        component_code=meeting.requirement_component_code,
        weekly_meeting_index=meeting.weekly_meeting_index,
        weekday=weekday,
        start_minute=start_minute,
        end_minute=start_minute + 60,
        instructor_id="faculty-1",
        room_id="room-1",
    )


def test_off_days_are_independent_and_preserve_every_meeting_without_clashes():
    meetings = (
        _meeting("s1-a", "section-1", 1),
        _meeting("s1-b", "section-1", 1),
        _meeting("s2-a", "section-2", 2),
        _meeting("s2-b", "section-2", 2),
    )
    solver_input = _input(meetings)
    weekdays = ("monday", "tuesday", "wednesday")
    candidate_sets = []
    preferred = []
    starts = (480, 540, 600, 660)
    for meeting, start in zip(meetings, starts):
        candidates = tuple(
            MeetingCandidate(
                meeting.meeting_key,
                day,
                start,
                start + 60,
                "faculty-1",
                "room-1",
            )
            for day in weekdays
        )
        candidate_sets.append(
            MeetingCandidateSet(meeting.meeting_key, candidates)
        )
        preferred.append(_assignment(meeting, "monday", start))

    solved = CPSATFeasibilitySolver(max_time_seconds=3).solve(
        solver_input,
        CandidateGenerationResult(tuple(candidate_sets)),
        off_day_counts={1: 1, 2: 2},
        working_weekdays=weekdays,
        preferred_assignments=tuple(preferred),
    )

    assert solved.status in (FeasibilityStatus.FEASIBLE, FeasibilityStatus.OPTIMAL)
    assert len(solved.assignments) == len(meetings)
    days_by_semester = {
        semester: {
            assignment.weekday
            for assignment in solved.assignments
            if assignment.section_id
            == ("section-1" if semester == 1 else "section-2")
        }
        for semester in (1, 2)
    }
    assert len(weekdays) - len(days_by_semester[1]) == 1
    assert len(weekdays) - len(days_by_semester[2]) == 2
    assert len(days_by_semester[1]) == 2
    assert len(days_by_semester[2]) == 1

    for index, first in enumerate(solved.assignments):
        for second in solved.assignments[index + 1 :]:
            if first.weekday != second.weekday:
                continue
            if (
                first.instructor_id == second.instructor_id
                or first.room_id == second.room_id
                or first.section_id == second.section_id
            ):
                assert (
                    first.end_minute <= second.start_minute
                    or second.end_minute <= first.start_minute
                )


def test_fixed_weekdays_can_make_requested_off_day_count_infeasible():
    monday_meeting = replace(
        _meeting("monday", "section-1", 1),
        fixed_weekday="monday",
    )
    tuesday_meeting = replace(
        _meeting("tuesday", "section-1", 1),
        fixed_weekday="tuesday",
    )
    solver_input = replace(
        _input((monday_meeting, tuesday_meeting)),
        sections=(
            SectionInput(
                section_id="section-1",
                program_id="program-1",
                academic_term_id="term-1",
                semester_number=1,
                section_code="A",
                is_active=True,
                student_count=20,
            ),
        ),
        semester_numbers=(1,),
    )
    candidates = CandidateGenerationResult(
        (
            MeetingCandidateSet(
                "monday",
                (
                    MeetingCandidate(
                        "monday", "monday", 480, 540, "faculty-1", "room-1"
                    ),
                ),
            ),
            MeetingCandidateSet(
                "tuesday",
                (
                    MeetingCandidate(
                        "tuesday", "tuesday", 540, 600, "faculty-1", "room-1"
                    ),
                ),
            ),
        )
    )

    solved = CPSATFeasibilitySolver(max_time_seconds=3).solve(
        solver_input,
        candidates,
        off_day_counts={1: 1},
        working_weekdays=("monday", "tuesday"),
    )

    assert solved.status == FeasibilityStatus.INFEASIBLE
    assert solved.assignments == ()

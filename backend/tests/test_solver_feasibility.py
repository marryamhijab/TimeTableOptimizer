"""Synthetic offline tests for the basic CP-SAT feasibility solver."""

from datetime import date
from types import MappingProxyType
from types import SimpleNamespace

import pytest
from ortools.sat.python import cp_model

from app.services.generation.solver import feasibility as feasibility_module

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


def meeting(
    meeting_key: str,
    *,
    section_id: str = "section-1",
) -> ClassMeetingInput:
    return ClassMeetingInput(
        meeting_key=meeting_key,
        offering_id=f"offering-{meeting_key}",
        section_id=section_id,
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


def solver_input(*meetings: ClassMeetingInput) -> GenerationSolverInput:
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
        meetings=tuple(meetings),
        faculty=(
            FacultyInput(
                faculty_id="faculty-1",
                employee_code="F001",
                department_id="department-1",
                eligible_course_ids=tuple(
                    item.course_id for item in meetings
                ),
                is_active=True,
            ),
            FacultyInput(
                faculty_id="faculty-2",
                employee_code="F002",
                department_id="department-1",
                eligible_course_ids=tuple(
                    item.course_id for item in meetings
                ),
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
        snapshot_hash="a" * 64,
    )


def candidate_set(
    meeting_key: str,
    candidates: tuple[MeetingCandidate, ...],
) -> MeetingCandidateSet:
    return MeetingCandidateSet(meeting_key, candidates)


def result(*sets: MeetingCandidateSet) -> CandidateGenerationResult:
    return CandidateGenerationResult(tuple(sets))


def test_feasible_schedule_returns_one_assignment_per_meeting() -> None:
    first = meeting("meeting-1")
    input_data = solver_input(first)
    candidates = result(
        candidate_set(
            "meeting-1",
            (
                MeetingCandidate(
                    "meeting-1", "monday", 480, 540, "faculty-1", "room-1"
                ),
            ),
        )
    )

    solved = CPSATFeasibilitySolver(
        max_time_seconds=2.0,
    ).solve(input_data, candidates)

    assert solved.status in (
        FeasibilityStatus.FEASIBLE,
        FeasibilityStatus.OPTIMAL,
    )
    assert len(solved.assignments) == 1
    assert solved.assignments[0].meeting_key == "meeting-1"


def test_same_section_overlap_is_infeasible() -> None:
    first = meeting("meeting-1")
    second = meeting("meeting-2")
    input_data = solver_input(first, second)
    candidates = result(
        candidate_set(
            "meeting-1",
            (
                MeetingCandidate(
                    "meeting-1", "monday", 480, 540, "faculty-1", "room-1"
                ),
            ),
        ),
        candidate_set(
            "meeting-2",
            (
                MeetingCandidate(
                    "meeting-2", "monday", 510, 570, "faculty-2", "room-2"
                ),
            ),
        ),
    )

    solved = CPSATFeasibilitySolver().solve(input_data, candidates)

    assert solved.status == FeasibilityStatus.INFEASIBLE
    assert solved.assignments == ()


def test_same_faculty_overlap_is_infeasible() -> None:
    first = meeting("meeting-1")
    second = meeting("meeting-2")
    input_data = solver_input(first, second)
    candidates = result(
        candidate_set(
            "meeting-1",
            (
                MeetingCandidate(
                    "meeting-1", "monday", 480, 540, "faculty-1", "room-1"
                ),
            ),
        ),
        candidate_set(
            "meeting-2",
            (
                MeetingCandidate(
                    "meeting-2", "monday", 510, 570, "faculty-1", "room-2"
                ),
            ),
        ),
    )

    solved = CPSATFeasibilitySolver().solve(input_data, candidates)

    assert solved.status == FeasibilityStatus.INFEASIBLE


def test_same_room_overlap_is_infeasible() -> None:
    first = meeting("meeting-1")
    second = meeting("meeting-2")
    input_data = solver_input(first, second)
    candidates = result(
        candidate_set(
            "meeting-1",
            (
                MeetingCandidate(
                    "meeting-1", "monday", 480, 540, "faculty-1", "room-1"
                ),
            ),
        ),
        candidate_set(
            "meeting-2",
            (
                MeetingCandidate(
                    "meeting-2", "monday", 510, 570, "faculty-2", "room-1"
                ),
            ),
        ),
    )

    solved = CPSATFeasibilitySolver().solve(input_data, candidates)

    assert solved.status == FeasibilityStatus.INFEASIBLE


def test_empty_candidate_set_is_infeasible() -> None:
    first = meeting("meeting-1")
    input_data = solver_input(first)
    candidates = result(candidate_set("meeting-1", ()))

    solved = CPSATFeasibilitySolver().solve(input_data, candidates)

    assert solved.status == FeasibilityStatus.INFEASIBLE
    assert "no valid candidates" in solved.infeasibility_info[0]


def test_adjacent_meetings_do_not_overlap() -> None:
    first = meeting("meeting-1")
    second = meeting("meeting-2")
    input_data = solver_input(first, second)
    candidates = result(
        candidate_set(
            "meeting-1",
            (
                MeetingCandidate(
                    "meeting-1", "monday", 480, 540, "faculty-1", "room-1"
                ),
            ),
        ),
        candidate_set(
            "meeting-2",
            (
                MeetingCandidate(
                    "meeting-2", "monday", 540, 600, "faculty-2", "room-2"
                ),
            ),
        ),
    )

    solved = CPSATFeasibilitySolver().solve(input_data, candidates)

    assert solved.status in (
        FeasibilityStatus.FEASIBLE,
        FeasibilityStatus.OPTIMAL,
    )
    assert len(solved.assignments) == 2


class FakeCpSolver:
    def __init__(self, status: int) -> None:
        self.parameters = SimpleNamespace(
            max_time_in_seconds=30.0,
            num_search_workers=1,
            random_seed=0,
            log_search_progress=False,
        )
        self.status = status
        self.wall_time = 0.0

    def solve(self, _model: object) -> int:
        return self.status

    def status_name(self, status: int) -> str:
        names = {
            cp_model.FEASIBLE: "FEASIBLE",
            cp_model.OPTIMAL: "OPTIMAL",
            cp_model.INFEASIBLE: "INFEASIBLE",
            cp_model.MODEL_INVALID: "MODEL_INVALID",
            cp_model.UNKNOWN: "UNKNOWN",
        }
        return names[status]

    def boolean_value(self, _variable: object) -> bool:
        return True


def test_missing_candidate_set_returns_model_invalid() -> None:
    first = meeting("meeting-1")
    input_data = solver_input(first)
    solved = CPSATFeasibilitySolver().solve(
        input_data,
        result(),
    )

    assert solved.status == FeasibilityStatus.MODEL_INVALID
    assert "missing candidate sets" in solved.infeasibility_info[0]


def test_unexpected_candidate_set_returns_model_invalid() -> None:
    first = meeting("meeting-1")
    input_data = solver_input(first)
    candidates = result(
        candidate_set(
            "meeting-1",
            (
                MeetingCandidate(
                    "meeting-1", "monday", 480, 540, "faculty-1", "room-1"
                ),
            ),
        ),
        candidate_set(
            "unexpected",
            (
                MeetingCandidate(
                    "unexpected", "monday", 600, 660, "faculty-1", "room-1"
                ),
            ),
        ),
    )

    solved = CPSATFeasibilitySolver().solve(input_data, candidates)

    assert solved.status == FeasibilityStatus.MODEL_INVALID
    assert "unknown candidate sets" in solved.infeasibility_info[0]


def test_genuine_empty_candidate_set_returns_infeasible() -> None:
    first = meeting("meeting-1")
    solved = CPSATFeasibilitySolver().solve(
        solver_input(first),
        result(candidate_set("meeting-1", ())),
    )

    assert solved.status == FeasibilityStatus.INFEASIBLE
    assert "no valid candidates" in solved.infeasibility_info[0]


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (cp_model.FEASIBLE, FeasibilityStatus.FEASIBLE),
        (cp_model.OPTIMAL, FeasibilityStatus.OPTIMAL),
        (cp_model.INFEASIBLE, FeasibilityStatus.INFEASIBLE),
        (cp_model.MODEL_INVALID, FeasibilityStatus.MODEL_INVALID),
    ],
)
def test_explicit_cp_sat_status_mapping(
    monkeypatch,
    status: int,
    expected: FeasibilityStatus,
) -> None:
    first = meeting("meeting-1")
    input_data = solver_input(first)
    candidates = result(
        candidate_set(
            "meeting-1",
            (
                MeetingCandidate(
                    "meeting-1", "monday", 480, 540, "faculty-1", "room-1"
                ),
            ),
        )
    )
    monkeypatch.setattr(
        feasibility_module.cp_model,
        "CpSolver",
        lambda: FakeCpSolver(status),
    )

    solved = CPSATFeasibilitySolver().solve(input_data, candidates)

    assert solved.status == expected
    if expected in (
        FeasibilityStatus.INFEASIBLE,
        FeasibilityStatus.MODEL_INVALID,
    ):
        assert solved.assignments == ()


def test_unknown_status_without_complete_solution_is_unknown(monkeypatch) -> None:
    first = meeting("meeting-1")
    input_data = solver_input(first)
    candidates = result(
        candidate_set(
            "meeting-1",
            (
                MeetingCandidate(
                    "meeting-1", "monday", 480, 540, "faculty-1", "room-1"
                ),
            ),
        )
    )
    fake = FakeCpSolver(cp_model.UNKNOWN)
    fake.wall_time = 1.0
    monkeypatch.setattr(
        feasibility_module.cp_model,
        "CpSolver",
        lambda: fake,
    )

    solved = CPSATFeasibilitySolver(
        max_time_seconds=30.0,
    ).solve(input_data, candidates)

    assert solved.status == FeasibilityStatus.UNKNOWN
    assert solved.assignments == ()


def test_unknown_status_at_time_limit_is_time_limit(monkeypatch) -> None:
    first = meeting("meeting-1")
    input_data = solver_input(first)
    candidates = result(
        candidate_set(
            "meeting-1",
            (
                MeetingCandidate(
                    "meeting-1", "monday", 480, 540, "faculty-1", "room-1"
                ),
            ),
        )
    )
    fake = FakeCpSolver(cp_model.UNKNOWN)
    fake.wall_time = 30.0
    monkeypatch.setattr(
        feasibility_module.cp_model,
        "CpSolver",
        lambda: fake,
    )

    solved = CPSATFeasibilitySolver(
        max_time_seconds=30.0,
    ).solve(input_data, candidates)

    assert solved.status == FeasibilityStatus.TIME_LIMIT
    assert solved.assignments == ()


def test_incomplete_extracted_assignments_are_model_invalid() -> None:
    first = meeting("meeting-1")
    second = meeting("meeting-2")
    first_candidates = result(
        candidate_set(
            "meeting-1",
            (
                MeetingCandidate(
                    "meeting-1", "monday", 480, 540, "faculty-1", "room-1"
                ),
            ),
        ),
        candidate_set(
            "meeting-2",
            (
                MeetingCandidate(
                    "meeting-2", "monday", 540, 600, "faculty-1", "room-2"
                ),
            ),
        ),
    )
    candidate_sets = {
        item.meeting_key: item
        for item in first_candidates.meeting_candidates
    }
    assignment = SelectedMeetingAssignment(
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
    )

    error = CPSATFeasibilitySolver._validate_complete_assignments(
        required_meeting_keys=(first.meeting_key, second.meeting_key),
        candidate_sets_by_key=candidate_sets,
        assignments=(assignment,),
    )

    assert error is not None
    assert "missing" in error


def test_duplicate_meeting_assignments_are_model_invalid() -> None:
    first = meeting("meeting-1")
    candidate_set_result = result(
        candidate_set(
            "meeting-1",
            (
                MeetingCandidate(
                    "meeting-1", "monday", 480, 540, "faculty-1", "room-1"
                ),
            ),
        )
    )
    candidate_sets = {
        item.meeting_key: item
        for item in candidate_set_result.meeting_candidates
    }
    assignment = SelectedMeetingAssignment(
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
    )

    error = CPSATFeasibilitySolver._validate_complete_assignments(
        required_meeting_keys=(first.meeting_key,),
        candidate_sets_by_key=candidate_sets,
        assignments=(assignment, assignment),
    )

    assert error is not None
    assert "Duplicate" in error


def test_assignment_outside_supplied_candidates_is_model_invalid() -> None:
    first = meeting("meeting-1")
    candidate_set_result = result(
        candidate_set(
            "meeting-1",
            (
                MeetingCandidate(
                    "meeting-1", "monday", 480, 540, "faculty-1", "room-1"
                ),
            ),
        )
    )
    candidate_sets = {
        item.meeting_key: item
        for item in candidate_set_result.meeting_candidates
    }
    assignment = SelectedMeetingAssignment(
        meeting_key="meeting-1",
        offering_id="offering-meeting-1",
        section_id="section-1",
        course_id="course-meeting-1",
        component_code="LECTURE",
        weekly_meeting_index=1,
        weekday="tuesday",
        start_minute=540,
        end_minute=600,
        instructor_id="faculty-2",
        room_id="room-2",
    )

    error = CPSATFeasibilitySolver._validate_complete_assignments(
        required_meeting_keys=(first.meeting_key,),
        candidate_sets_by_key=candidate_sets,
        assignments=(assignment,),
    )

    assert error is not None
    assert "does not belong" in error


def test_solver_status_is_model_invalid_for_unexpected_extracted_meeting_key(
    monkeypatch,
) -> None:
    first = meeting("meeting-1")
    input_data = solver_input(first)
    candidates = result(
        candidate_set(
            "meeting-1",
            (
                MeetingCandidate(
                    "meeting-1", "monday", 480, 540, "faculty-1", "room-1"
                ),
            ),
        )
    )

    unexpected = SelectedMeetingAssignment(
        meeting_key="unexpected-meeting",
        offering_id="unexpected-offering",
        section_id="section-1",
        course_id="unexpected-course",
        component_code="LECTURE",
        weekly_meeting_index=1,
        weekday="monday",
        start_minute=480,
        end_minute=540,
        instructor_id="faculty-1",
        room_id="room-1",
    )

    monkeypatch.setattr(
        CPSATFeasibilitySolver,
        "_selected_assignments",
        staticmethod(lambda solver, decisions: (unexpected,)),
    )
    solved = CPSATFeasibilitySolver().solve(input_data, candidates)

    assert solved.status == FeasibilityStatus.MODEL_INVALID
    assert solved.assignments == ()

"""Unit tests for database-independent Phase 2 solver input construction."""

from datetime import date
from dataclasses import replace
from uuid import uuid4

import pytest
from beanie import Document, PydanticObjectId

from app.models.base import (
    AcademicTermStatus,
    ActiveStatus,
    AllocationPolicy,
    AvailabilityType,
    MeetingRequirement,
    RoomType,
    Weekday,
)
from app.models.catalog import (
    AcademicTerm,
    Course,
    CourseOffering,
    Department,
    Faculty,
    FacultyAvailability,
    Room,
    RoomAllocation,
    SchedulingConstraint,
    Section,
)
from app.models.imports import (
    AllocationComponentType,
    AllocationRoomRequirements,
    ConfirmedAllocationRowData,
)
from app.services.generation.loader import GenerationScopeSnapshot
from app.services.generation.solver import (
    GenerationSolverInputBuilder,
    SolverInputError,
    SolverInputOptions,
)
from app.schemas.generation import GenerationScopeRevisionResponse


@pytest.fixture(autouse=True)
def construct_documents_without_database(monkeypatch) -> None:
    monkeypatch.setattr(
        Document,
        "get_pymongo_collection",
        classmethod(lambda _cls: None),
    )


def build_synthetic_snapshot(
    *,
    expected_enrollment: int | None = 60,
    include_room_allocation: bool = True,
) -> GenerationScopeSnapshot:
    department = Department(id=PydanticObjectId(), code="CSE", name="Computer Science")
    term = AcademicTerm(
        id=PydanticObjectId(),
        code="2026-FALL",
        name="Fall 2026",
        start_date=date(2026, 8, 1),
        end_date=date(2026, 12, 15),
        timezone="Asia/Kolkata",
        status=AcademicTermStatus.ACTIVE,
    )
    section = Section(
        id=PydanticObjectId(),
        program_id=PydanticObjectId(),
        academic_term_id=term.id,
        semester_number=3,
        section_code="A",
        student_count=55,
    )
    course = Course(
        id=PydanticObjectId(),
        course_code="CS301",
        title="Algorithms",
    )
    faculty = Faculty(
        id=PydanticObjectId(),
        employee_code="F001",
        given_name="Ada",
        family_name="Lovelace",
        department_id=department.id,
        eligible_course_ids=[course.id],
    )
    offering = CourseOffering(
        id=PydanticObjectId(),
        section_id=section.id,
        course_id=course.id,
        component_code="LECTURE",
        meeting_requirements=[
            MeetingRequirement(
                component_code="LECTURE",
                weekly_meetings=3,
                duration_minutes=60,
                required_room_type=RoomType.CLASSROOM,
                required_features=["projector"],
            )
        ],
        status=ActiveStatus.ACTIVE,
        instructor_ids=[faculty.id],
        expected_enrollment=expected_enrollment,
        allowed_room_types=[RoomType.CLASSROOM],
        required_features=["air_conditioned"],
    )
    room = Room(
        id=PydanticObjectId(),
        room_identity_key="cse-101",
        room_code="CSE-101",
        room_type=RoomType.CLASSROOM,
        capacity=80,
        default_allocation_policy=AllocationPolicy.SHARED,
        department_id=department.id,
        features=["projector", "air_conditioned"],
    )
    allocations = ()
    if include_room_allocation:
        allocations = (
            RoomAllocation(
                id=PydanticObjectId(),
                room_id=room.id,
                academic_term_id=term.id,
                allocation_key="shared-cse",
                scope_key=f"department:{department.id}",
                allocation_policy=AllocationPolicy.SHARED,
                weekdays=[Weekday.MONDAY, Weekday.TUESDAY],
                start_minute=480,
                end_minute=1020,
                status=ActiveStatus.ACTIVE,
                department_id=department.id,
                allowed_semester_numbers=[3],
                allowed_section_ids=[section.id],
            ),
        )

    availability = FacultyAvailability(
        id=PydanticObjectId(),
        faculty_id=faculty.id,
        academic_term_id=term.id,
        availability_key="faculty-main",
        availability_type=AvailabilityType.AVAILABLE,
        weekdays=[Weekday.MONDAY],
        start_minute=480,
        end_minute=1020,
        status=ActiveStatus.ACTIVE,
    )

    return GenerationScopeSnapshot(
        department=department,
        academic_term=term,
        semester_number=3,
        sections=(section,),
        course_offerings=(offering,),
        faculty=(faculty,),
        rooms=(room,),
        room_allocations=allocations,
        faculty_availability=(availability,),
        scheduling_constraints=(
            SchedulingConstraint(
                id=PydanticObjectId(),
                constraint_code="TEST_CONSTRAINT",
                scope_type="institution",
                scope_key="institution",
                kind="test",
                strength="hard",
            ),
        ),
        policy_snapshot={"faculty_availability_default": None},
        scope_revisions=(
            GenerationScopeRevisionResponse(
                scope_key="catalog_collection:departments",
                revision=4,
                fencing_token=2,
            ),
        ),
        snapshot_hash="a" * 64,
    )


def test_meeting_expansion_creates_one_input_per_weekly_meeting() -> None:
    snapshot = build_synthetic_snapshot()

    result = GenerationSolverInputBuilder().build(snapshot)

    assert len(result.meetings) == 3
    assert result.meetings[0].meeting_key.endswith(":1:1")
    assert result.meetings[2].meeting_key.endswith(":1:3")
    assert result.meetings[0].offering_component_code == "LECTURE"
    assert result.meetings[0].requirement_component_code == "LECTURE"
    assert result.meetings[0].required_duration_minutes == 60
    assert result.meetings[0].eligible_instructor_ids == (
        str(snapshot.course_offerings[0].instructor_ids[0]),
    )
    assert (
        result.meetings[0].instructor_assignment_semantics
        == "unresolved_offering_instructor_assignment"
    )


def test_room_requirements_and_enrollment_are_normalized() -> None:
    snapshot = build_synthetic_snapshot(expected_enrollment=72)

    result = GenerationSolverInputBuilder().build(snapshot)
    meeting = result.meetings[0]

    assert meeting.room_requirements.allowed_room_types == ("classroom",)
    assert meeting.room_requirements.required_room_type == "classroom"
    assert meeting.room_requirements.required_features == (
        "projector",
        "air_conditioned",
    )
    assert meeting.room_requirements.expected_enrollment == 72
    assert meeting.room_requirements.enrollment_source == "offering.expected_enrollment"


def test_section_count_fallback_boolean_alone_is_not_policy_permission() -> None:
    snapshot = build_synthetic_snapshot(expected_enrollment=None)

    with pytest.raises(SolverInputError, match="no explicit institutional policy"):
        GenerationSolverInputBuilder().build(snapshot)

    with pytest.raises(SolverInputError, match="no explicit institutional policy"):
        GenerationSolverInputBuilder().build(
            snapshot,
            options=SolverInputOptions(
                allow_section_student_count_fallback=True,
            ),
        )


def test_missing_section_count_fails_closed() -> None:
    snapshot = build_synthetic_snapshot(expected_enrollment=None)
    snapshot.sections[0].student_count = None

    with pytest.raises(SolverInputError, match="no explicit institutional policy"):
        GenerationSolverInputBuilder().build(snapshot)


def test_missing_room_allocations_are_not_treated_as_unrestricted() -> None:
    snapshot = build_synthetic_snapshot(include_room_allocation=False)

    result = GenerationSolverInputBuilder().build(snapshot)
    room_id = str(snapshot.rooms[0].id)

    assert result.explicit_allocations_for_room(room_id) == ()
    assert result.room_allocations == ()


def test_room_allocation_scope_semantics_are_preserved() -> None:
    snapshot = build_synthetic_snapshot()
    result = GenerationSolverInputBuilder().build(snapshot)
    allocation = result.room_allocations[0]

    assert allocation.applies_to_scope(
        academic_term_id=str(snapshot.academic_term.id),
        department_id=str(snapshot.department.id),
        semester_number=3,
        section_ids=(str(snapshot.sections[0].id),),
        term_start_date=snapshot.academic_term.start_date,
        term_end_date=snapshot.academic_term.end_date,
    )
    assert not allocation.applies_to_scope(
        academic_term_id=str(snapshot.academic_term.id),
        department_id=str(PydanticObjectId()),
        semester_number=3,
        section_ids=(str(snapshot.sections[0].id),),
        term_start_date=snapshot.academic_term.start_date,
        term_end_date=snapshot.academic_term.end_date,
    )


def test_room_allocation_shared_allowed_departments_match_loader_semantics() -> None:
    snapshot = build_synthetic_snapshot()
    allocation = GenerationSolverInputBuilder().build(snapshot).room_allocations[0]
    department_id = str(snapshot.department.id)

    allowed = replace(
        allocation,
        allocation_policy="shared",
        department_id=None,
        allowed_department_ids=(department_id,),
    )
    not_allowed = replace(
        allowed,
        allowed_department_ids=(str(PydanticObjectId()),),
    )

    common = {
        "academic_term_id": str(snapshot.academic_term.id),
        "semester_number": 3,
        "section_ids": (str(snapshot.sections[0].id),),
        "term_start_date": snapshot.academic_term.start_date,
        "term_end_date": snapshot.academic_term.end_date,
    }

    assert allowed.applies_to_scope(department_id=department_id, **common)
    assert not not_allowed.applies_to_scope(
        department_id=department_id,
        **common,
    )


def test_room_allocation_exclusive_department_semantics_match_loader() -> None:
    snapshot = build_synthetic_snapshot()
    allocation = GenerationSolverInputBuilder().build(snapshot).room_allocations[0]
    department_id = str(snapshot.department.id)
    exclusive = replace(
        allocation,
        allocation_policy="department_exclusive",
        department_id=department_id,
        allowed_department_ids=None,
    )

    common = {
        "academic_term_id": str(snapshot.academic_term.id),
        "semester_number": 3,
        "section_ids": (str(snapshot.sections[0].id),),
        "term_start_date": snapshot.academic_term.start_date,
        "term_end_date": snapshot.academic_term.end_date,
    }

    assert exclusive.applies_to_scope(department_id=department_id, **common)
    assert not exclusive.applies_to_scope(
        department_id=str(PydanticObjectId()),
        **common,
    )


def test_room_allocation_term_semester_section_and_weekdays_are_enforced() -> None:
    snapshot = build_synthetic_snapshot()
    allocation = GenerationSolverInputBuilder().build(snapshot).room_allocations[0]
    department_id = str(snapshot.department.id)
    section_id = str(snapshot.sections[0].id)
    common = {
        "department_id": department_id,
        "academic_term_id": str(snapshot.academic_term.id),
        "semester_number": 3,
        "section_ids": (section_id,),
        "term_start_date": snapshot.academic_term.start_date,
        "term_end_date": snapshot.academic_term.end_date,
    }

    assert allocation.applies_to_scope(**common)
    assert not allocation.applies_to_scope(
        **{**common, "academic_term_id": str(PydanticObjectId())}
    )
    assert not allocation.applies_to_scope(
        **{**common, "semester_number": 4}
    )
    assert not allocation.applies_to_scope(
        **{**common, "section_ids": (str(PydanticObjectId()),)}
    )
    assert not replace(allocation, weekdays=()).applies_to_scope(**common)


def test_room_allocation_effective_dates_must_overlap_term() -> None:
    snapshot = build_synthetic_snapshot()
    allocation = GenerationSolverInputBuilder().build(snapshot).room_allocations[0]
    before_term = replace(
        allocation,
        effective_start_date=None,
        effective_end_date=date(2026, 7, 31),
    )

    assert not before_term.applies_to_scope(
        academic_term_id=str(snapshot.academic_term.id),
        department_id=str(snapshot.department.id),
        semester_number=3,
        section_ids=(str(snapshot.sections[0].id),),
        term_start_date=snapshot.academic_term.start_date,
        term_end_date=snapshot.academic_term.end_date,
    )


def test_confirmed_rows_expand_every_semester_and_preserve_room_and_time_pins() -> None:
    snapshot = build_synthetic_snapshot()
    original_section = snapshot.sections[0]
    original_offering = snapshot.course_offerings[0]
    second_section = Section(
        id=PydanticObjectId(),
        program_id=original_section.program_id,
        academic_term_id=original_section.academic_term_id,
        semester_number=5,
        section_code="B",
        student_count=48,
    )
    second_offering = CourseOffering(
        id=PydanticObjectId(),
        section_id=second_section.id,
        course_id=original_offering.course_id,
        component_code=original_offering.component_code,
        meeting_requirements=original_offering.meeting_requirements,
        status=ActiveStatus.ACTIVE,
        instructor_ids=original_offering.instructor_ids,
        expected_enrollment=48,
        allowed_room_types=original_offering.allowed_room_types,
        required_features=original_offering.required_features,
    )
    faculty_id = snapshot.faculty[0].id

    def confirmed_row(
        *,
        section: Section,
        offering: CourseOffering,
        specific_room: PydanticObjectId | None = None,
        general_rooms: tuple[PydanticObjectId, ...] = (),
        fixed_time: bool = False,
    ) -> ConfirmedAllocationRowData:
        return ConfirmedAllocationRowData(
            row_id=uuid4(),
            source_record_id=uuid4(),
            department_id=snapshot.department.id,
            academic_term_id=snapshot.academic_term.id,
            program_id=section.program_id,
            section_id=section.id,
            course_id=offering.course_id,
            course_offering_id=offering.id,
            teacher_ids=(faculty_id,),
            semester_number=section.semester_number,
            component_code="LECTURE",
            component_type=AllocationComponentType.THEORY,
            weekly_meetings=1,
            duration_minutes=60,
            enrollment=48,
            room_requirements=AllocationRoomRequirements(),
            general_room_ids=general_rooms,
            specific_room_id=specific_room,
            fixed_weekday=Weekday.TUESDAY if fixed_time else None,
            fixed_start_minute=540 if fixed_time else None,
            fixed_end_minute=600 if fixed_time else None,
        )

    rows = (
        confirmed_row(
            section=original_section,
            offering=original_offering,
            specific_room=snapshot.rooms[0].id,
        ),
        confirmed_row(
            section=second_section,
            offering=second_offering,
            general_rooms=(snapshot.rooms[0].id,),
            fixed_time=True,
        ),
    )
    snapshot = replace(
        snapshot,
        sections=(original_section, second_section),
        course_offerings=(original_offering, second_offering),
        confirmed_rows=rows,
        semester_numbers=(3, 5),
    )

    result = GenerationSolverInputBuilder().build(snapshot)

    assert result.semester_numbers == (3, 5)
    assert {meeting.semester_number for meeting in result.meetings} == {3, 5}
    by_semester = {meeting.semester_number: meeting for meeting in result.meetings}
    room_only = by_semester[3]
    time_and_general_room = by_semester[5]
    assert room_only.fixed_room_id == str(snapshot.rooms[0].id)
    assert room_only.fixed_start_minute is None
    assert time_and_general_room.allowed_room_ids == (str(snapshot.rooms[0].id),)
    assert time_and_general_room.fixed_weekday == "tuesday"
    assert (
        time_and_general_room.fixed_start_minute,
        time_and_general_room.fixed_end_minute,
    ) == (540, 600)

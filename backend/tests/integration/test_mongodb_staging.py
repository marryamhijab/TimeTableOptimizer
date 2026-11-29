"""Opt-in smoke test for the explicitly isolated Atlas staging database."""

from datetime import date
from types import SimpleNamespace
from uuid import uuid4

import pytest
from bson import ObjectId
from beanie import PydanticObjectId

from app.core.exceptions import GenerationServiceError
from app.models.base import (
    AcademicTermStatus,
    ActiveStatus,
    AllocationPolicy,
    FacultyAvailabilityDefaultPolicy,
    MeetingRequirement,
    RoomType,
    ScopeType,
    Weekday,
)
from app.models.catalog import (
    AcademicTerm,
    Course,
    CourseOffering,
    Department,
    Faculty,
    Program,
    Room,
    RoomAllocation,
    SchedulingConstraint,
    Section,
)
from app.models.imports import (
    AllocationComponentType,
    AllocationDraftRevision,
    AllocationDraftRevisionStatus,
    AllocationRoomRequirements,
    ConfirmedAllocationRow,
    ConfirmedAllocationRowData,
    ConfirmedAllocationSnapshot,
    ImportFormat,
    ImportStatus,
    SemesterOffDayPreference as SnapshotSemesterOffDayPreference,
    TimetableImport,
)
from app.schemas.generation import GenerationScopeRequest
from app.schemas.generation_api import (
    GenerationAssignmentResponse,
    OffDayAdjustmentRequest,
    SemesterOffDayPreference,
)
from app.services.generation.solver.alternatives import alternative_identifier
from app.services.generation.solver.feasibility import SelectedMeetingAssignment
from tests.staging_config import STAGING_DATABASE_PREFIX


pytestmark = pytest.mark.mongodb_integration


def _assignment_document(
    assignment: SelectedMeetingAssignment,
) -> dict[str, object]:
    return {
        "meeting_key": assignment.meeting_key,
        "offering_id": assignment.offering_id,
        "section_id": assignment.section_id,
        "course_id": assignment.course_id,
        "component_code": assignment.component_code,
        "weekly_meeting_index": assignment.weekly_meeting_index,
        "weekday": assignment.weekday,
        "start_minute": assignment.start_minute,
        "end_minute": assignment.end_minute,
        "instructor_id": assignment.instructor_id,
        "room_id": assignment.room_id,
    }


def _assignment_response(
    assignment: SelectedMeetingAssignment,
) -> GenerationAssignmentResponse:
    return GenerationAssignmentResponse.model_validate(
        _assignment_document(assignment)
    )


def test_staging_database_initializes_all_mvp_models(mongo_staging) -> None:
    assert mongo_staging.database_name.startswith(STAGING_DATABASE_PREFIX)
    assert mongo_staging.registered_model_count == 46


def test_generation_alternative_persistence_workflow(mongo_staging) -> None:
    department_id = PydanticObjectId()
    academic_term_id = PydanticObjectId()
    snapshot_hash = "a" * 64
    scope = SimpleNamespace(
        department_id=department_id,
        academic_term_id=academic_term_id,
        confirmed_snapshot_id=None,
    )
    assignment = SelectedMeetingAssignment(
        meeting_key="meeting-1",
        offering_id=str(PydanticObjectId()),
        section_id=str(PydanticObjectId()),
        course_id=str(PydanticObjectId()),
        component_code="LECTURE",
        weekly_meeting_index=1,
        weekday="monday",
        start_minute=480,
        end_minute=540,
        instructor_id=str(PydanticObjectId()),
        room_id=str(PydanticObjectId()),
    )
    second_assignment = SelectedMeetingAssignment(
        meeting_key="meeting-1",
        offering_id=assignment.offering_id,
        section_id=assignment.section_id,
        course_id=assignment.course_id,
        component_code=assignment.component_code,
        weekly_meeting_index=assignment.weekly_meeting_index,
        weekday="tuesday",
        start_minute=assignment.start_minute,
        end_minute=assignment.end_minute,
        instructor_id=assignment.instructor_id,
        room_id=assignment.room_id,
    )
    alternative_id = alternative_identifier(
        snapshot_hash,
        (assignment,),
    )
    second_alternative_id = alternative_identifier(
        snapshot_hash,
        (second_assignment,),
    )

    def serialize_assignment(item: SelectedMeetingAssignment) -> dict[str, object]:
        return {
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

    assignments = [serialize_assignment(assignment)]
    second_assignments = [serialize_assignment(second_assignment)]
    run = mongo_staging.run_generation_alternative_service(
        "persist_alternatives",
        scope=scope,
        snapshot_hash=snapshot_hash,
        scope_policy_hash="staging-generation-policy",
        meeting_count=1,
        candidate_count=2,
        alternatives_generated=2,
        alternatives=[
            {
                "alternative_id": alternative_id,
                "rank": 1,
                "total_penalty": 0,
                "assignments": assignments,
                "breakdown": [],
            },
            {
                "alternative_id": second_alternative_id,
                "rank": 2,
                "total_penalty": 1,
                "assignments": second_assignments,
                "breakdown": [],
            },
        ],
    )

    assert run.status == "succeeded"
    assert run.id is not None
    assert run.department_id == department_id
    assert run.academic_term_id == academic_term_id

    retrieved_run, alternatives = (
        mongo_staging.run_generation_alternative_service(
            "get_run",
            run_id=run.id,
        )
    )
    assert retrieved_run.id == run.id
    assert retrieved_run.status == "succeeded"
    assert len(alternatives) == 2
    alternatives_by_id = {
        alternative.alternative_id: alternative for alternative in alternatives
    }
    assert set(alternatives_by_id) == {
        alternative_id,
        second_alternative_id,
    }
    assert all(alternative.run_id == run.id for alternative in alternatives)
    assert alternatives_by_id[alternative_id].assignments == assignments
    assert alternatives_by_id[alternative_id].status == "stored"
    assert alternatives_by_id[second_alternative_id].assignments == (
        second_assignments
    )
    assert alternatives_by_id[second_alternative_id].status == "stored"

    selection = mongo_staging.run_generation_alternative_service(
        "select_alternative",
        run_id=run.id,
        alternative_id=alternative_id,
    )
    assert selection["run_id"] == str(run.id)
    assert selection["validated"] is True
    assert selection["alternative_id"] == alternative_id
    assert selection["status"] == "selected"
    assert selection["assignments"] == assignments

    retrieved_run_after_selection, alternatives_after_selection = (
        mongo_staging.run_generation_alternative_service(
            "get_run",
            run_id=run.id,
        )
    )
    assert retrieved_run_after_selection.id == run.id
    alternatives_after_selection_by_id = {
        alternative.alternative_id: alternative
        for alternative in alternatives_after_selection
    }
    assert alternatives_after_selection_by_id[alternative_id].status == "selected"
    assert (
        alternatives_after_selection_by_id[second_alternative_id].status
        == "stored"
    )

    mongo_staging.cleanup_generation_alternative_records()
    assert mongo_staging.get_document(
        "generation_runs",
        run.id,
    ) is None
    assert all(
        mongo_staging.get_document(
            "generation_alternatives",
            alternative.id,
        )
        is None
        for alternative in alternatives_after_selection
    )


def test_final_adjusted_timetable_persists_and_retrieves_from_atlas(
    mongo_staging,
) -> None:
    seeded_documents: list[tuple[str, object]] = []

    def insert(model_type, **fields):
        saved = mongo_staging.insert_model_document(model_type, fields)
        seeded_documents.append((model_type.Settings.name, saved.id))
        return saved

    department = insert(
        Department,
        code="TTO-STAGING",
        name="Staging Department",
    )
    term = insert(
        AcademicTerm,
        code="TTO-STAGING-TERM",
        name="Staging Integration Term",
        start_date=date(2026, 8, 1),
        end_date=date(2026, 12, 15),
        timezone="UTC",
        status=AcademicTermStatus.ACTIVE,
    )
    program = insert(
        Program,
        department_id=department.id,
        code="TTO-STAGING-PROGRAM",
        name="Staging Program",
        normal_duration_semesters=8,
    )
    section3 = insert(
        Section,
        program_id=program.id,
        academic_term_id=term.id,
        semester_number=3,
        section_code="A",
        student_count=40,
    )
    section5 = insert(
        Section,
        program_id=program.id,
        academic_term_id=term.id,
        semester_number=5,
        section_code="B",
        student_count=40,
    )
    course = insert(
        Course,
        course_code="TTO-STAGING-COURSE",
        title="Staging Integration Course",
    )
    faculty = insert(
        Faculty,
        employee_code="TTO-STAGING-FACULTY",
        given_name="Staging",
        family_name="Instructor",
        department_id=department.id,
        eligible_course_ids=[course.id],
    )
    room = insert(
        Room,
        room_identity_key="tto-staging-room",
        room_code="TTO-STAGING-ROOM",
        room_type=RoomType.CLASSROOM,
        capacity=60,
        default_allocation_policy=AllocationPolicy.SHARED,
        department_id=department.id,
    )
    offering3 = insert(
        CourseOffering,
        section_id=section3.id,
        course_id=course.id,
        component_code="LECTURE",
        meeting_requirements=[
            MeetingRequirement(
                component_code="LECTURE",
                weekly_meetings=1,
                duration_minutes=60,
            )
        ],
        status=ActiveStatus.ACTIVE,
        instructor_ids=[faculty.id],
        expected_enrollment=40,
        allowed_room_types=[RoomType.CLASSROOM],
    )
    offering5 = insert(
        CourseOffering,
        section_id=section5.id,
        course_id=course.id,
        component_code="LECTURE",
        meeting_requirements=[
            MeetingRequirement(
                component_code="LECTURE",
                weekly_meetings=2,
                duration_minutes=60,
            )
        ],
        status=ActiveStatus.ACTIVE,
        instructor_ids=[faculty.id],
        expected_enrollment=40,
        allowed_room_types=[RoomType.CLASSROOM],
    )
    room_allocation = insert(
        RoomAllocation,
        room_id=room.id,
        academic_term_id=term.id,
        allocation_key="tto-staging-allocation",
        scope_key=f"department:{department.id}",
        allocation_policy=AllocationPolicy.SHARED,
        weekdays=[Weekday.MONDAY, Weekday.TUESDAY, Weekday.WEDNESDAY],
        start_minute=480,
        end_minute=1020,
        status=ActiveStatus.ACTIVE,
        department_id=department.id,
        allowed_semester_numbers=[3, 5],
    )
    operating_hours = insert(
        SchedulingConstraint,
        constraint_code="TTO_STAGING_OPERATING_HOURS",
        scope_type=ScopeType.INSTITUTION,
        scope_key="institution",
        kind="operating_hours",
        strength="hard",
        parameters={
            "weekdays": ["monday", "tuesday", "wednesday"],
            "start_minute": 480,
            "end_minute": 1020,
        },
    )
    slot_granularity = insert(
        SchedulingConstraint,
        constraint_code="TTO_STAGING_SLOT_GRANULARITY",
        scope_type=ScopeType.INSTITUTION,
        scope_key="institution",
        kind="slot_granularity",
        strength="hard",
        parameters={"granularity_minutes": 30},
    )
    availability_default = insert(
        SchedulingConstraint,
        constraint_code="FACULTY_AVAILABILITY_DEFAULT",
        scope_type=ScopeType.INSTITUTION,
        scope_key="institution",
        kind="faculty_availability_default",
        strength="hard",
        parameters={},
        faculty_availability_default=(
            FacultyAvailabilityDefaultPolicy.AVAILABLE_UNLESS_BLOCKED
        ),
    )
    assert room_allocation.id is not None
    assert operating_hours.id is not None
    assert slot_granularity.id is not None
    assert availability_default.id is not None

    import_record = insert(
        TimetableImport,
        status=ImportStatus.COMPLETED,
        source_format=ImportFormat.XLSX,
        content_sha256="a" * 64,
        department_id=department.id,
        academic_term_id=term.id,
    )
    row3 = ConfirmedAllocationRowData(
        row_id=uuid4(),
        source_record_id=uuid4(),
        department_id=department.id,
        academic_term_id=term.id,
        program_id=program.id,
        section_id=section3.id,
        course_id=course.id,
        course_offering_id=offering3.id,
        teacher_ids=(faculty.id,),
        semester_number=3,
        component_code="LECTURE",
        component_type=AllocationComponentType.THEORY,
        weekly_meetings=1,
        duration_minutes=60,
        enrollment=40,
        room_requirements=AllocationRoomRequirements(
            allowed_room_types=(RoomType.CLASSROOM,)
        ),
        general_room_ids=(room.id,),
    )
    row5 = ConfirmedAllocationRowData(
        row_id=uuid4(),
        source_record_id=uuid4(),
        department_id=department.id,
        academic_term_id=term.id,
        program_id=program.id,
        section_id=section5.id,
        course_id=course.id,
        course_offering_id=offering5.id,
        teacher_ids=(faculty.id,),
        semester_number=5,
        component_code="LECTURE",
        component_type=AllocationComponentType.THEORY,
        weekly_meetings=2,
        duration_minutes=60,
        enrollment=40,
        room_requirements=AllocationRoomRequirements(
            allowed_room_types=(RoomType.CLASSROOM,)
        ),
        general_room_ids=(room.id,),
    )
    row_data = (row3, row5)
    draft_revision = insert(
        AllocationDraftRevision,
        import_id=import_record.id,
        revision=1,
        status=AllocationDraftRevisionStatus.CONFIRMED,
        row_count=len(row_data),
        content_sha256="b" * 64,
    )
    snapshot_values = {
        "import_id": import_record.id,
        "draft_revision_id": draft_revision.id,
        "department_id": department.id,
        "academic_term_id": term.id,
        "snapshot_revision": 1,
        "semester_off_day_preferences": (
            SnapshotSemesterOffDayPreference(
                semester_number=3,
                off_days=2,
            ),
            SnapshotSemesterOffDayPreference(
                semester_number=5,
                off_days=1,
            ),
        ),
        "working_weekdays": (
            Weekday.MONDAY,
            Weekday.TUESDAY,
            Weekday.WEDNESDAY,
        ),
        "rows": row_data,
    }
    snapshot = mongo_staging.insert_model_document(
        ConfirmedAllocationSnapshot,
        snapshot_values,
        builder="build_for_rows",
    )
    seeded_documents.append((ConfirmedAllocationSnapshot.Settings.name, snapshot.id))
    for data in row_data:
        insert(
            ConfirmedAllocationRow,
            snapshot_id=snapshot.id,
            data=data,
        )

    scope = GenerationScopeRequest(
        department_id=department.id,
        academic_term_id=term.id,
        confirmed_snapshot_id=snapshot.id,
    )
    semester_scope = mongo_staging.run_off_day_adjustment_service(
        "get_semesters",
        department_id=department.id,
        academic_term_id=term.id,
        confirmed_snapshot_id=snapshot.id,
    )
    assert semester_scope.semesters == [3, 5]
    assert semester_scope.working_weekdays == [
        "monday",
        "tuesday",
        "wednesday",
    ]

    selected_assignments = (
        SelectedMeetingAssignment(
            meeting_key=f"{row3.row_id}:1",
            offering_id=str(offering3.id),
            section_id=str(section3.id),
            course_id=str(course.id),
            component_code="LECTURE",
            weekly_meeting_index=1,
            weekday="monday",
            start_minute=480,
            end_minute=540,
            instructor_id=str(faculty.id),
            room_id=str(room.id),
        ),
        SelectedMeetingAssignment(
            meeting_key=f"{row5.row_id}:1",
            offering_id=str(offering5.id),
            section_id=str(section5.id),
            course_id=str(course.id),
            component_code="LECTURE",
            weekly_meeting_index=1,
            weekday="monday",
            start_minute=540,
            end_minute=600,
            instructor_id=str(faculty.id),
            room_id=str(room.id),
        ),
        SelectedMeetingAssignment(
            meeting_key=f"{row5.row_id}:2",
            offering_id=str(offering5.id),
            section_id=str(section5.id),
            course_id=str(course.id),
            component_code="LECTURE",
            weekly_meeting_index=2,
            weekday="tuesday",
            start_minute=480,
            end_minute=540,
            instructor_id=str(faculty.id),
            room_id=str(room.id),
        ),
    )
    alternative_id = alternative_identifier(
        semester_scope.snapshot_hash,
        selected_assignments,
    )
    generation_run = mongo_staging.run_generation_alternative_service(
        "persist_alternatives",
        scope=SimpleNamespace(
            department_id=department.id,
            academic_term_id=term.id,
            confirmed_snapshot_id=snapshot.id,
        ),
        snapshot_hash=semester_scope.snapshot_hash,
        scope_policy_hash="staging-off-day-policy",
        meeting_count=len(selected_assignments),
        candidate_count=len(selected_assignments),
        alternatives_generated=1,
        alternatives=[
            {
                "alternative_id": alternative_id,
                "rank": 1,
                "total_penalty": 0,
                "assignments": [
                    _assignment_document(item)
                    for item in selected_assignments
                ],
                "breakdown": [],
            }
        ],
    )
    persisted_run, persisted_alternatives = (
        mongo_staging.run_generation_alternative_service(
            "get_run",
            run_id=generation_run.id,
        )
    )
    assert persisted_run.id == generation_run.id
    assert len(persisted_alternatives) == 1
    selected_alternative = persisted_alternatives[0]
    assert selected_alternative.run_id == generation_run.id
    assert selected_alternative.alternative_id == alternative_id
    assert selected_alternative.status == "stored"

    adjustment_request = OffDayAdjustmentRequest(
        scope=scope,
        generation_run_id=str(generation_run.id),
        generation_snapshot_hash=semester_scope.snapshot_hash,
        allocation_content_sha256=snapshot.content_sha256,
        alternative_id=alternative_id,
        selected_alternative_assignments=[
            _assignment_response(item) for item in selected_assignments
        ],
        semester_preferences=[
            SemesterOffDayPreference(semester_number=3, off_day_count=2),
            SemesterOffDayPreference(semester_number=5, off_day_count=1),
        ],
        time_limit_seconds=20.0,
    )
    adjustment = mongo_staging.run_off_day_adjustment_service(
        "adjust",
        payload=adjustment_request,
    )
    assert adjustment.meeting_count == len(selected_assignments)
    assert adjustment.confirmed_snapshot_id == str(snapshot.id)
    assert adjustment.allocation_content_sha256 == snapshot.content_sha256
    assert adjustment.generation_snapshot_hash == semester_scope.snapshot_hash
    assert {
        item.semester_number: item.off_day_count
        for item in adjustment.semester_off_days
    } == {3: 2, 5: 1}

    _, alternatives_after_selection = (
        mongo_staging.run_generation_alternative_service(
            "get_run",
            run_id=generation_run.id,
        )
    )
    assert len(alternatives_after_selection) == 1
    assert alternatives_after_selection[0].run_id == generation_run.id
    assert alternatives_after_selection[0].alternative_id == alternative_id
    assert alternatives_after_selection[0].status == "selected"

    original_version_id = PydanticObjectId(adjustment.original_version_id)
    adjusted_version_id = PydanticObjectId(adjustment.adjusted_version_id)
    original_version = mongo_staging.run_off_day_adjustment_service(
        "get_version",
        version_id=original_version_id,
    )
    adjusted_version = mongo_staging.run_off_day_adjustment_service(
        "get_version",
        version_id=adjusted_version_id,
    )
    assert original_version.entry_count == adjusted_version.entry_count == 3
    assert original_version.confirmed_snapshot_id == str(snapshot.id)
    assert adjusted_version.confirmed_snapshot_id == str(snapshot.id)
    assert adjusted_version.allocation_content_sha256 == snapshot.content_sha256
    assert adjusted_version.generation_snapshot_hash == semester_scope.snapshot_hash
    assert adjusted_version.semester_off_days == adjustment.semester_off_days

    original_meetings = {
        (
            entry.section_id,
            entry.course_offering_id,
            entry.component_code,
            entry.meeting_index,
        )
        for entry in original_version.entries
    }
    adjusted_meetings = {
        (
            entry.section_id,
            entry.course_offering_id,
            entry.component_code,
            entry.meeting_index,
        )
        for entry in adjusted_version.entries
    }
    expected_meetings = {
        (str(section3.id), str(offering3.id), "LECTURE", 1),
        (str(section5.id), str(offering5.id), "LECTURE", 1),
        (str(section5.id), str(offering5.id), "LECTURE", 2),
    }
    assert original_meetings == adjusted_meetings == expected_meetings
    for entry in adjusted_version.entries:
        assert entry.day_of_week in semester_scope.working_weekdays
        assert entry.end_minute - entry.start_minute == 60
        assert entry.faculty_ids == [str(faculty.id)]
        assert entry.room_id == str(room.id)
    for index, entry in enumerate(adjusted_version.entries):
        for other in adjusted_version.entries[index + 1 :]:
            if entry.day_of_week == other.day_of_week:
                assert (
                    entry.end_minute <= other.start_minute
                    or other.end_minute <= entry.start_minute
                )
    off_days_by_semester = {
        item.semester_number: set(item.off_weekdays)
        for item in adjusted_version.semester_off_days
    }
    for semester, expected_off_days in ((3, 2), (5, 1)):
        scheduled_days = {
            entry.day_of_week
            for entry in adjusted_version.entries
            if entry.semester_number == semester
        }
        assert len(
            set(semester_scope.working_weekdays) - scheduled_days
        ) == expected_off_days
        assert (
            set(semester_scope.working_weekdays) - scheduled_days
            == off_days_by_semester[semester]
        )

    adjusted_version_document = mongo_staging.get_document(
        "timetable_versions",
        adjusted_version_id,
    )
    assert adjusted_version_document is not None
    assert (
        adjusted_version_document["metadata_snapshot"][
            "selected_alternative_id"
        ]
        == alternative_id
    )
    assert (
        adjusted_version_document["metadata_snapshot"]["generation_run_id"]
        == str(generation_run.id)
    )

    timetable_id = PydanticObjectId(adjustment.timetable_id)
    mongo_staging.cleanup_owned_documents()
    assert all(
        mongo_staging.get_document(collection, document_id) is None
        for collection, document_id in seeded_documents
    )
    for collection, document_id in (
        ("generation_runs", generation_run.id),
        ("generation_alternatives", selected_alternative.id),
        ("timetables", timetable_id),
        ("timetable_versions", original_version_id),
        ("timetable_versions", adjusted_version_id),
    ):
        assert mongo_staging.get_document(collection, document_id) is None
    assert mongo_staging.get_document(
        "validation_scope_revisions",
        ObjectId("000000000000000000000001"),
    ) is not None
    with pytest.raises(GenerationServiceError, match="not found"):
        mongo_staging.run_off_day_adjustment_service(
            "get_version",
            version_id=adjusted_version_id,
        )

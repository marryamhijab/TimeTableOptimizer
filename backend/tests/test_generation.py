"""Unit tests for timetable generation scope snapshots."""

import asyncio
from datetime import timedelta

import pytest
from beanie import Document, PydanticObjectId

from app.core.exceptions import GenerationServiceError
from app.models.base import (
    AcademicTermStatus,
    ActiveStatus,
    AllocationPolicy,
    AvailabilityType,
    MeetingRequirement,
    RoomType,
    Weekday,
)
from app.models.base import utc_now
from app.models.catalog import (
    AcademicTerm,
    Course,
    CourseOffering,
    Department,
    Faculty,
    FacultyAvailability,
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
    SemesterOffDayPreference,
    TimetableImport,
)
from app.models.validation import ValidationScopeRevision
from app.schemas.generation import (
    GenerationScopeRequest,
)
from app.services.generation.loader import GenerationScopeLoader
from app.services.generation.solver import GenerationSolverInputBuilder
from app.services.scope_keys import (
    faculty_availability_default_scope_key,
    section_membership_scope_key,
)


class ActiveFakeSession:
    in_transaction = True


class InactiveFakeSession:
    in_transaction = False


class FakeCursor:
    def __init__(self, records: list[dict[str, object]]) -> None:
        self.records = records

    async def to_list(self, length: int | None = None) -> list[dict[str, object]]:
        if length is None:
            return list(self.records)
        return list(self.records[:length])


class FakeCollection:
    def __init__(self, records: list[dict[str, object]] | None = None) -> None:
        self.records = records or []

    def find_one(
        self,
        filters: dict[str, object],
        *,
        session: object | None = None,
    ):
        async def find() -> dict[str, object] | None:
            for record in self.records:
                if self._matches(record, filters):
                    return record
            return None

        return find()

    def find(
        self,
        filters: dict[str, object],
        *,
        session: object | None = None,
    ) -> FakeCursor:
        return FakeCursor(
            [record for record in self.records if self._matches(record, filters)]
        )

    @staticmethod
    def _matches(record: dict[str, object], filters: dict[str, object]) -> bool:
        for key, expected in filters.items():
            if key == "$or":
                if not isinstance(expected, list):
                    return False
                if not any(
                    FakeCollection._matches(record, alternative)
                    for alternative in expected
                ):
                    return False
                continue
            actual = record.get(key)
            if isinstance(expected, dict) and "$in" in expected:
                if actual not in expected["$in"]:
                    return False
            elif actual != expected:
                return False
        return True


def build_catalog(monkeypatch) -> dict[str, object]:
    for model in (
        Department,
        AcademicTerm,
        Program,
        Section,
        Course,
        CourseOffering,
        Faculty,
        Room,
        RoomAllocation,
        FacultyAvailability,
        SchedulingConstraint,
        ValidationScopeRevision,
    ):
        monkeypatch.setattr(
            model,
            "get_pymongo_collection",
            classmethod(lambda cls: FakeCollection()),
        )
    department = Department(
        id=PydanticObjectId(),
        code="CSE",
        name="Computer Science",
    )
    term = AcademicTerm(
        id=PydanticObjectId(),
        code="2026-FALL",
        name="Fall 2026",
        start_date="2026-08-01",
        end_date="2026-12-15",
        timezone="Asia/Kolkata",
        status=AcademicTermStatus.ACTIVE,
    )
    program = Program(
        id=PydanticObjectId(),
        department_id=department.id,
        code="BTECH-CSE",
        name="B.Tech CSE",
        normal_duration_semesters=8,
    )
    section = Section(
        id=PydanticObjectId(),
        program_id=program.id,
        academic_term_id=term.id,
        semester_number=3,
        section_code="A",
        is_active=True,
        student_count=60,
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
            )
        ],
        status=ActiveStatus.ACTIVE,
        instructor_ids=[faculty.id],
        expected_enrollment=60,
        allowed_room_types=[RoomType.CLASSROOM],
    )
    room = Room(
        id=PydanticObjectId(),
        room_identity_key="main-cse-101",
        room_code="CSE-101",
        room_type=RoomType.CLASSROOM,
        capacity=80,
        default_allocation_policy=AllocationPolicy.SHARED,
        is_active=True,
        department_id=department.id,
    )
    allocation = RoomAllocation(
        id=PydanticObjectId(),
        room_id=room.id,
        academic_term_id=term.id,
        allocation_key="shared-main",
        scope_key="department:" + str(department.id),
        allocation_policy=AllocationPolicy.SHARED,
        weekdays=[Weekday.MONDAY, Weekday.TUESDAY],
        start_minute=480,
        end_minute=1020,
        status=ActiveStatus.ACTIVE,
        department_id=department.id,
        allowed_semester_numbers=[3],
    )
    availability = FacultyAvailability(
        id=PydanticObjectId(),
        faculty_id=faculty.id,
        academic_term_id=term.id,
        availability_key="faculty-main",
        availability_type=AvailabilityType.AVAILABLE,
        weekdays=[Weekday.MONDAY, Weekday.TUESDAY],
        start_minute=480,
        end_minute=1020,
        status=ActiveStatus.ACTIVE,
    )
    return {
        "department": department,
        "term": term,
        "program": program,
        "section": section,
        "course": course,
        "faculty": faculty,
        "offering": offering,
        "room": room,
        "allocation": allocation,
        "availability": availability,
    }


def model_record(model: object) -> dict[str, object]:
    record = model.model_dump(mode="python", exclude={"id"})
    record["_id"] = model.id
    return record


def install_collections(monkeypatch, catalog: dict[str, object]) -> None:
    department = catalog["department"]
    term = catalog["term"]
    program = catalog["program"]
    section = catalog["section"]
    course = catalog["course"]
    faculty = catalog["faculty"]
    offering = catalog["offering"]
    room = catalog["room"]
    allocation = catalog["allocation"]
    availability = catalog["availability"]

    collections = {
        Department: FakeCollection([model_record(department)]),
        AcademicTerm: FakeCollection([model_record(term)]),
        Program: FakeCollection([model_record(program)]),
        Section: FakeCollection([model_record(section)]),
        Course: FakeCollection([model_record(course)]),
        CourseOffering: FakeCollection([model_record(offering)]),
        Faculty: FakeCollection([model_record(faculty)]),
        Room: FakeCollection([model_record(room)]),
        RoomAllocation: FakeCollection([model_record(allocation)]),
        FacultyAvailability: FakeCollection([model_record(availability)]),
        SchedulingConstraint: FakeCollection([]),
        ValidationScopeRevision: FakeCollection([]),
    }
    for model, collection in collections.items():
        monkeypatch.setattr(
            model,
            "get_pymongo_collection",
            classmethod(lambda cls, _collection=collection: _collection),
        )


def test_generation_scope_request_rejects_unknown_fields() -> None:
    with pytest.raises(ValueError):
        GenerationScopeRequest(
            department_id=PydanticObjectId(),
            academic_term_id=PydanticObjectId(),
            semester_number=1,
            solver_option="not-supported",
        )


def test_generation_scope_loader_captures_happy_snapshot(
    monkeypatch,
) -> None:
    catalog = build_catalog(monkeypatch)
    install_collections(monkeypatch, catalog)

    async def no_reference_checks(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(
        "app.services.generation.loader.validate_document_references",
        no_reference_checks,
    )
    request = GenerationScopeRequest(
        department_id=catalog["department"].id,
        academic_term_id=catalog["term"].id,
        semester_number=3,
    )

    snapshot = asyncio.run(
        GenerationScopeLoader().load(request, session=ActiveFakeSession())
    )

    assert snapshot.department.id == catalog["department"].id
    assert snapshot.academic_term.id == catalog["term"].id
    assert snapshot.sections[0].id == catalog["section"].id
    assert snapshot.course_offerings[0].id == catalog["offering"].id
    assert snapshot.faculty[0].id == catalog["faculty"].id
    assert snapshot.rooms[0].id == catalog["room"].id
    assert snapshot.room_allocations[0].id == catalog["allocation"].id
    assert snapshot.faculty_availability[0].id == catalog["availability"].id
    assert len(snapshot.snapshot_hash) == 64
    assert snapshot.scope_revisions

    response = snapshot.to_response()
    assert response.section_ids == [catalog["section"].id]
    assert response.snapshot_hash == snapshot.snapshot_hash


def test_generation_scope_loader_rejects_missing_department(
    monkeypatch,
) -> None:
    class EmptyDepartmentCollection(FakeCollection):
        pass

    monkeypatch.setattr(
        Department,
        "get_pymongo_collection",
        classmethod(
            lambda cls: EmptyDepartmentCollection()
        ),
    )
    request = GenerationScopeRequest(
        department_id=PydanticObjectId(),
        academic_term_id=PydanticObjectId(),
        semester_number=1,
    )

    with pytest.raises(GenerationServiceError, match="not found"):
        asyncio.run(
            GenerationScopeLoader().load(request, session=ActiveFakeSession())
        )


def test_generation_scope_loader_rejects_active_scope_lock(
    monkeypatch,
) -> None:
    catalog = build_catalog(monkeypatch)
    install_collections(monkeypatch, catalog)

    async def no_reference_checks(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(
        "app.services.generation.loader.validate_document_references",
        no_reference_checks,
    )

    lock = ValidationScopeRevision(
        scope_key="catalog_collection:departments",
        revision=7,
        lock_owner="staging-owner",
        lock_expires_at=utc_now() + timedelta(minutes=5),
    )
    monkeypatch.setattr(
        ValidationScopeRevision,
        "get_pymongo_collection",
        classmethod(
            lambda cls: FakeCollection([model_record(lock)])
        ),
    )
    request = GenerationScopeRequest(
        department_id=catalog["department"].id,
        academic_term_id=catalog["term"].id,
        semester_number=3,
    )

    with pytest.raises(
        GenerationServiceError,
        match="currently locked",
    ):
        asyncio.run(
            GenerationScopeLoader().load(request, session=ActiveFakeSession())
        )


def test_generation_scope_loader_rejects_offering_without_instructor(
    monkeypatch,
) -> None:
    catalog = build_catalog(monkeypatch)
    catalog["offering"].instructor_ids = []
    install_collections(monkeypatch, catalog)

    async def no_reference_checks(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(
        "app.services.generation.loader.validate_document_references",
        no_reference_checks,
    )
    request = GenerationScopeRequest(
        department_id=catalog["department"].id,
        academic_term_id=catalog["term"].id,
        semester_number=3,
    )

    with pytest.raises(
        GenerationServiceError,
        match="at least one instructor",
    ):
        asyncio.run(
            GenerationScopeLoader().load(
                request,
                session=ActiveFakeSession(),
            )
        )


def test_generation_scope_loader_requires_transaction_session(
    monkeypatch,
) -> None:
    catalog = build_catalog(monkeypatch)
    request = GenerationScopeRequest(
        department_id=catalog["department"].id,
        academic_term_id=catalog["term"].id,
        semester_number=3,
    )

    with pytest.raises(
        GenerationServiceError,
        match="transaction session",
    ):
        asyncio.run(GenerationScopeLoader().load(request, session=None))


def test_generation_scope_loader_rejects_session_without_active_transaction(
    monkeypatch,
) -> None:
    catalog = build_catalog(monkeypatch)
    request = GenerationScopeRequest(
        department_id=catalog["department"].id,
        academic_term_id=catalog["term"].id,
        semester_number=3,
    )

    with pytest.raises(
        GenerationServiceError,
        match="active MongoDB transaction",
    ):
        asyncio.run(
            GenerationScopeLoader().load(
                request,
                session=InactiveFakeSession(),
            )
        )


def test_explicit_section_from_other_department_is_rejected(
    monkeypatch,
) -> None:
    catalog = build_catalog(monkeypatch)
    other_department = Department(
        id=PydanticObjectId(),
        code="ECE",
        name="Electronics",
    )
    other_program = Program(
        id=PydanticObjectId(),
        department_id=other_department.id,
        code="BTECH-ECE",
        name="B.Tech ECE",
        normal_duration_semesters=8,
    )
    catalog["section"].program_id = other_program.id
    monkeypatch.setattr(
        Department,
        "get_pymongo_collection",
        classmethod(
            lambda cls: FakeCollection([model_record(catalog["department"]), model_record(other_department)])
        ),
    )
    monkeypatch.setattr(
        AcademicTerm,
        "get_pymongo_collection",
        classmethod(lambda cls: FakeCollection([model_record(catalog["term"])])),
    )
    monkeypatch.setattr(
        Section,
        "get_pymongo_collection",
        classmethod(lambda cls: FakeCollection([model_record(catalog["section"])])),
    )
    monkeypatch.setattr(
        Program,
        "get_pymongo_collection",
        classmethod(
            lambda cls: FakeCollection([
                model_record(catalog["program"]),
                model_record(other_program),
            ])
        ),
    )

    catalog["section"].semester_number = 3
    catalog["section"].program_id = other_program.id
    request = GenerationScopeRequest(
        department_id=catalog["department"].id,
        academic_term_id=catalog["term"].id,
        semester_number=3,
        section_ids=[catalog["section"].id],
    )

    with pytest.raises(
        GenerationServiceError,
        match="another department",
    ):
        asyncio.run(
            GenerationScopeLoader().load(
                request,
                session=ActiveFakeSession(),
            )
        )


@pytest.mark.parametrize(
    ("section_updates", "message"),
    [
        ({"semester_number": 4}, "outside the selected semester"),
        ({"academic_term_id": PydanticObjectId()}, "outside the selected academic term"),
    ],
)
def test_explicit_section_out_of_term_or_semester_is_rejected(
    monkeypatch,
    section_updates,
    message,
) -> None:
    catalog = build_catalog(monkeypatch)
    section = catalog["section"]
    for name, value in section_updates.items():
        setattr(section, name, value)
    install_collections(monkeypatch, catalog)
    request = GenerationScopeRequest(
        department_id=catalog["department"].id,
        academic_term_id=catalog["term"].id,
        semester_number=3,
        section_ids=[section.id],
    )

    with pytest.raises(GenerationServiceError, match=message):
        asyncio.run(
            GenerationScopeLoader().load(
                request,
                session=ActiveFakeSession(),
            )
        )


def test_room_allocation_semester_and_section_restrictions(
    monkeypatch,
) -> None:
    catalog = build_catalog(monkeypatch)
    allocation = catalog["allocation"]
    loader = GenerationScopeLoader()

    assert loader._allocation_applies(
        allocation,
        catalog["department"],
        3,
        {catalog["section"].id},
    )
    allocation.allowed_semester_numbers = [4]
    assert not loader._allocation_applies(
        allocation,
        catalog["department"],
        3,
        {catalog["section"].id},
    )


def test_room_allocation_shared_and_exclusive_department_permissions(
    monkeypatch,
) -> None:
    catalog = build_catalog(monkeypatch)
    allocation = catalog["allocation"]
    loader = GenerationScopeLoader()
    other_department = Department(
        id=PydanticObjectId(),
        code="ECE",
        name="Electronics",
    )

    allocation.allocation_policy = AllocationPolicy.SHARED
    allocation.allowed_department_ids = [other_department.id]
    allocation.department_id = None
    assert not loader._allocation_applies(
        allocation,
        catalog["department"],
        3,
        {catalog["section"].id},
    )
    allocation.allowed_department_ids = [catalog["department"].id]
    assert loader._allocation_applies(
        allocation,
        catalog["department"],
        3,
        {catalog["section"].id},
    )

    allocation.allowed_department_ids = None
    allocation.department_id = catalog["department"].id
    allocation.allocation_policy = AllocationPolicy.DEPARTMENT_EXCLUSIVE
    assert loader._allocation_applies(
        allocation,
        catalog["department"],
        3,
        {catalog["section"].id},
    )
    assert not loader._allocation_applies(
        allocation,
        other_department,
        3,
        {catalog["section"].id},
    )
    allocation.allowed_semester_numbers = [3]
    allocation.allowed_section_ids = [PydanticObjectId()]
    assert not loader._allocation_applies(
        allocation,
        catalog["department"],
        3,
        {catalog["section"].id},
    )


def test_ownership_validation_checks_all_allocations_availability_and_rooms(
    monkeypatch,
) -> None:
    catalog = build_catalog(monkeypatch)
    catalog["allocation"].allowed_section_ids = [PydanticObjectId()]

    async def run() -> None:
        with pytest.raises(
            GenerationServiceError,
            match="room allocation references an unavailable room",
        ):
            await GenerationScopeLoader()._validate_ownership(
                catalog["department"],
                catalog["term"],
                [catalog["section"]],
                [catalog["offering"]],
                [catalog["faculty"]],
                [],
                [catalog["allocation"]],
                [catalog["availability"]],
            )

    asyncio.run(run())

    async def availability_outside_scope() -> None:
        with pytest.raises(
            GenerationServiceError,
            match="outside the selected generation scope",
        ):
            await GenerationScopeLoader()._validate_ownership(
                catalog["department"],
                catalog["term"],
                [catalog["section"]],
                [catalog["offering"]],
                [catalog["faculty"]],
                [catalog["room"]],
                [],
                [
                    FacultyAvailability(
                        faculty_id=PydanticObjectId(),
                        academic_term_id=catalog["term"].id,
                        availability_key="outside",
                        availability_type=AvailabilityType.AVAILABLE,
                        weekdays=[Weekday.MONDAY],
                        start_minute=480,
                        end_minute=600,
                        status=ActiveStatus.ACTIVE,
                    )
                ],
            )

    asyncio.run(availability_outside_scope())


def test_cross_department_faculty_assignment_is_allowed(monkeypatch) -> None:
    catalog = build_catalog(monkeypatch)
    cross_department = Department(
        id=PydanticObjectId(),
        code="ECE",
        name="Electronics",
    )
    catalog["faculty"].department_id = cross_department.id
    catalog["faculty"].eligible_course_ids = [catalog["course"].id]
    install_collections(monkeypatch, catalog)

    collections = {
        Department: FakeCollection([
            model_record(catalog["department"]),
            model_record(cross_department),
        ]),
    }
    monkeypatch.setattr(
        Department,
        "get_pymongo_collection",
        classmethod(lambda cls: collections[Department]),
    )
    monkeypatch.setattr(
        "app.services.generation.loader.validate_document_references",
        lambda *_args, **_kwargs: None,
    )
    request = GenerationScopeRequest(
        department_id=catalog["department"].id,
        academic_term_id=catalog["term"].id,
        semester_number=3,
    )

    async def no_reference_checks(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(
        "app.services.generation.loader.validate_document_references",
        no_reference_checks,
    )
    snapshot = asyncio.run(
        GenerationScopeLoader().load(
            request,
            session=ActiveFakeSession(),
        )
    )
    assert snapshot.faculty[0].department_id == cross_department.id


def test_missing_and_unconfigured_availability_default_is_not_inferred(
    monkeypatch,
) -> None:
    catalog = build_catalog(monkeypatch)
    install_collections(monkeypatch, catalog)

    async def no_reference_checks(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(
        "app.services.generation.loader.validate_document_references",
        no_reference_checks,
    )
    request = GenerationScopeRequest(
        department_id=catalog["department"].id,
        academic_term_id=catalog["term"].id,
        semester_number=3,
    )
    snapshot = asyncio.run(
        GenerationScopeLoader().load(
            request,
            session=ActiveFakeSession(),
        )
    )
    assert snapshot.policy_snapshot["faculty_availability_default"] is None
    revision_keys = {
        revision.scope_key for revision in snapshot.scope_revisions
    }
    assert faculty_availability_default_scope_key() in revision_keys
    assert section_membership_scope_key(
        catalog["section"].id,
        catalog["term"].id,
    ) in revision_keys


def install_confirmed_allocation_scope(monkeypatch, catalog):
    from uuid import uuid4

    monkeypatch.setattr(
        Document,
        "get_pymongo_collection",
        classmethod(lambda _cls: None),
    )
    original_section = catalog["section"]
    second_section = Section(
        id=PydanticObjectId(),
        program_id=catalog["program"].id,
        academic_term_id=catalog["term"].id,
        semester_number=5,
        section_code="B",
        is_active=True,
        student_count=48,
    )
    original_offering = catalog["offering"]
    second_offering = CourseOffering(
        id=PydanticObjectId(),
        section_id=second_section.id,
        course_id=catalog["course"].id,
        component_code="LECTURE",
        meeting_requirements=[
            MeetingRequirement(
                component_code="LECTURE",
                weekly_meetings=1,
                duration_minutes=60,
            )
        ],
        status=ActiveStatus.ACTIVE,
        instructor_ids=[catalog["faculty"].id],
        expected_enrollment=48,
        allowed_room_types=[RoomType.CLASSROOM],
    )
    catalog["allocation"].allowed_semester_numbers = [3, 5]
    install_collections(monkeypatch, catalog)

    for model, records in (
        (Section, [original_section, second_section]),
        (CourseOffering, [original_offering, second_offering]),
    ):
        collection = FakeCollection([model_record(item) for item in records])
        monkeypatch.setattr(
            model,
            "get_pymongo_collection",
            classmethod(lambda cls, _collection=collection: _collection),
        )

    import_id = PydanticObjectId()
    draft_revision_id = PydanticObjectId()
    snapshot_id = PydanticObjectId()
    row_data = (
        ConfirmedAllocationRowData(
            row_id=uuid4(),
            source_record_id=uuid4(),
            department_id=catalog["department"].id,
            academic_term_id=catalog["term"].id,
            program_id=catalog["program"].id,
            section_id=original_section.id,
            course_id=catalog["course"].id,
            course_offering_id=original_offering.id,
            teacher_ids=(catalog["faculty"].id,),
            semester_number=3,
            component_code="LECTURE",
            component_type=AllocationComponentType.THEORY,
            weekly_meetings=1,
            duration_minutes=60,
            enrollment=60,
            room_requirements=AllocationRoomRequirements(),
            general_room_ids=(catalog["room"].id,),
        ),
        ConfirmedAllocationRowData(
            row_id=uuid4(),
            source_record_id=uuid4(),
            department_id=catalog["department"].id,
            academic_term_id=catalog["term"].id,
            program_id=catalog["program"].id,
            section_id=second_section.id,
            course_id=catalog["course"].id,
            course_offering_id=second_offering.id,
            teacher_ids=(catalog["faculty"].id,),
            semester_number=5,
            component_code="LECTURE",
            component_type=AllocationComponentType.THEORY,
            weekly_meetings=1,
            duration_minutes=60,
            enrollment=48,
            room_requirements=AllocationRoomRequirements(),
            specific_room_id=catalog["room"].id,
        ),
    )
    snapshot = ConfirmedAllocationSnapshot.build_for_rows(
        id=snapshot_id,
        import_id=import_id,
        draft_revision_id=draft_revision_id,
        department_id=catalog["department"].id,
        academic_term_id=catalog["term"].id,
        snapshot_revision=1,
        semester_off_day_preferences=(
            SemesterOffDayPreference(semester_number=3, off_days=1),
            SemesterOffDayPreference(semester_number=5, off_days=1),
        ),
        working_weekdays=(Weekday.MONDAY, Weekday.TUESDAY),
        rows=row_data,
    )
    import_record = TimetableImport(
        id=import_id,
        status=ImportStatus.COMPLETED,
        source_format=ImportFormat.XLSX,
        content_sha256="a" * 64,
        department_id=catalog["department"].id,
        academic_term_id=catalog["term"].id,
    )
    revision = AllocationDraftRevision(
        id=draft_revision_id,
        import_id=import_id,
        revision=1,
        status=AllocationDraftRevisionStatus.CONFIRMED,
        row_count=len(row_data),
        content_sha256="b" * 64,
    )
    confirmed_rows = [
        ConfirmedAllocationRow(
            id=PydanticObjectId(),
            snapshot_id=snapshot.id,
            data=data,
        )
        for data in row_data
    ]
    for model, records in (
        (TimetableImport, [model_record(import_record)]),
        (AllocationDraftRevision, [model_record(revision)]),
        (ConfirmedAllocationSnapshot, [model_record(snapshot)]),
        (
            ConfirmedAllocationRow,
            [model_record(item) for item in confirmed_rows],
        ),
    ):
        collection = FakeCollection(records)
        monkeypatch.setattr(
            model,
            "get_pymongo_collection",
            classmethod(lambda cls, _collection=collection: _collection),
        )
    return snapshot, revision, confirmed_rows


def test_confirmed_generation_loader_verifies_snapshot_and_loads_every_semester(
    monkeypatch,
) -> None:
    catalog = build_catalog(monkeypatch)
    snapshot, _, _ = install_confirmed_allocation_scope(monkeypatch, catalog)

    async def no_reference_checks(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(
        "app.services.generation.loader.validate_document_references",
        no_reference_checks,
    )
    request = GenerationScopeRequest(
        department_id=catalog["department"].id,
        academic_term_id=catalog["term"].id,
        confirmed_snapshot_id=snapshot.id,
    )

    result = asyncio.run(
        GenerationScopeLoader().load(
            request,
            session=ActiveFakeSession(),
        )
    )

    assert result.confirmed_snapshot_id == snapshot.id
    assert result.allocation_snapshot_hash == snapshot.content_sha256
    assert result.semester_numbers == (3, 5)
    assert result.confirmed_working_weekdays == (
        Weekday.MONDAY,
        Weekday.TUESDAY,
    )
    assert len(result.confirmed_rows) == snapshot.row_count == 2
    assert {section.semester_number for section in result.sections} == {3, 5}
    assert len(result.course_offerings) == 2
    solver_input = GenerationSolverInputBuilder().build(result)
    assert len(solver_input.meetings) == len(result.confirmed_rows)
    assert {meeting.semester_number for meeting in solver_input.meetings} == {3, 5}


@pytest.mark.parametrize(
    ("revision_status", "include_rows"),
    (
        (AllocationDraftRevisionStatus.DRAFT, True),
        (AllocationDraftRevisionStatus.CONFIRMED, False),
    ),
)
def test_confirmed_generation_loader_rejects_unconfirmed_or_incomplete_snapshot(
    monkeypatch,
    revision_status,
    include_rows,
) -> None:
    catalog = build_catalog(monkeypatch)
    snapshot, revision, rows = install_confirmed_allocation_scope(
        monkeypatch,
        catalog,
    )
    revision.status = revision_status
    revision_collection = FakeCollection([model_record(revision)])
    monkeypatch.setattr(
        AllocationDraftRevision,
        "get_pymongo_collection",
        classmethod(lambda cls: revision_collection),
    )
    if not include_rows:
        monkeypatch.setattr(
            ConfirmedAllocationRow,
            "get_pymongo_collection",
            classmethod(lambda cls: FakeCollection([])),
        )

    async def no_reference_checks(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(
        "app.services.generation.loader.validate_document_references",
        no_reference_checks,
    )

    with pytest.raises(GenerationServiceError, match="confirmed"):
        asyncio.run(
            GenerationScopeLoader().load(
                GenerationScopeRequest(
                    department_id=catalog["department"].id,
                    academic_term_id=catalog["term"].id,
                    confirmed_snapshot_id=snapshot.id,
                ),
                session=ActiveFakeSession(),
            )
        )


@pytest.mark.parametrize("scope_field", ("department_id", "academic_term_id"))
def test_confirmed_generation_loader_rejects_snapshot_for_another_scope(
    monkeypatch,
    scope_field,
) -> None:
    catalog = build_catalog(monkeypatch)
    snapshot, _, _ = install_confirmed_allocation_scope(monkeypatch, catalog)

    async def no_reference_checks(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(
        "app.services.generation.loader.validate_document_references",
        no_reference_checks,
    )
    values = {
        "department_id": catalog["department"].id,
        "academic_term_id": catalog["term"].id,
        "confirmed_snapshot_id": snapshot.id,
    }
    values[scope_field] = PydanticObjectId()

    with pytest.raises(GenerationServiceError, match="different department or academic term"):
        asyncio.run(
            GenerationScopeLoader().load(
                GenerationScopeRequest(**values),
                session=ActiveFakeSession(),
            )
        )


def test_confirmed_generation_loader_rejects_invalid_content_hash(monkeypatch) -> None:
    catalog = build_catalog(monkeypatch)
    snapshot, _, rows = install_confirmed_allocation_scope(monkeypatch, catalog)
    tampered = rows[0].model_copy(
        update={
            "data": rows[0].data.model_copy(update={"course_name": "Modified"}),
        }
    )
    row_collection = FakeCollection(
        [model_record(tampered), model_record(rows[1])]
    )
    monkeypatch.setattr(
        ConfirmedAllocationRow,
        "get_pymongo_collection",
        classmethod(lambda cls: row_collection),
    )

    with pytest.raises(GenerationServiceError, match="content hash is invalid"):
        asyncio.run(
            GenerationScopeLoader().load(
                GenerationScopeRequest(
                    department_id=catalog["department"].id,
                    academic_term_id=catalog["term"].id,
                    confirmed_snapshot_id=snapshot.id,
                ),
                session=ActiveFakeSession(),
            )
        )

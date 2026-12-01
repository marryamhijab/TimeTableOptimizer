import asyncio
import copy
from datetime import date
from types import SimpleNamespace
from uuid import uuid4

import pytest
from beanie import Document, PydanticObjectId

from app.core.exceptions import AllocationImportServiceError
from app.models.base import (
    AllocationPolicy,
    RoomType,
    Weekday,
)
from app.models.catalog import (
    AcademicTerm,
    Course,
    Department,
    Faculty,
    Program,
    Room,
    Section,
)
from app.models.imports import (
    AllocationComponentType,
    AllocationDraftRevision,
    AllocationDraftRevisionStatus,
    AllocationDraftRow,
    AllocationEntityMapping,
    AllocationIssueSeverity,
    AllocationMatchMethod,
    AllocationMatchStatus,
    AllocationValidationIssue,
    ConfirmedAllocationRow,
    ConfirmedAllocationSnapshot,
    ExternalEntityType,
    ImportFormat,
    ImportStatus,
    SemesterOffDayPreference,
    TimetableImport,
    compute_allocation_draft_content_sha256,
)
from app.models.validation import ValidationScopeRevision
from app.schemas.allocation_import import (
    AllocationConfirmationRequest,
    AllocationDraftRowFields,
    AllocationDraftRowPatchRequest,
    AllocationGeneralRoomSettingsRequest,
)
from app.services.allocation_import.confirmation import (
    AllocationConfirmationService,
)
from app.services.allocation_import.service import AllocationImportService
from app.services.references import InvalidDocumentRelationshipError


class FakeCursor:
    def __init__(self, documents):
        self.documents = list(documents)

    def sort(self, fields, *_args, **_kwargs):
        for field, direction in reversed(fields):
            self.documents.sort(
                key=lambda item: (
                    _get_path(item, field) is None,
                    str(_get_path(item, field)),
                ),
                reverse=direction < 0,
            )
        return self

    def skip(self, count):
        self.documents = self.documents[count:]
        return self

    def limit(self, count):
        self.documents = self.documents[:count]
        return self

    async def to_list(self, length=None):
        return self.documents[:length] if length is not None else self.documents


class FakeCollection:
    def __init__(self, events):
        self.documents = []
        self.events = events

    async def find_one(self, query, projection=None, sort=None, **_kwargs):
        found = [doc for doc in self.documents if _matches(doc, query)]
        if sort:
            for field, direction in reversed(sort):
                found.sort(
                    key=lambda item: (
                        _get_path(item, field) is None,
                        str(_get_path(item, field)),
                    ),
                    reverse=direction < 0,
                )
        return found[0] if found else None

    def find(self, query, *_args, **_kwargs):
        return FakeCursor(
            doc for doc in self.documents if _matches(doc, query)
        )

    async def update_one(self, query, update, **_kwargs):
        self.events.append(("update", query, update))
        for document in self.documents:
            if _matches(document, query):
                document.update(update.get("$set", {}))
                return SimpleNamespace(matched_count=1)
        return SimpleNamespace(matched_count=0)

    def add(self, document, *, collection_name=None):
        values = document.model_dump(
            mode="python",
            by_alias=True,
            exclude_none=True,
        )
        self.documents.append(values)
        self.events.append(("insert", collection_name, values))


class FakeTransaction:
    def __init__(self, collections, events):
        self.collections = collections
        self.events = events
        self.before = None

    async def __aenter__(self):
        self.before = {
            model: copy.deepcopy(collection.documents)
            for model, collection in self.collections.items()
        }
        self.events.append(("transaction", "begin"))
        return self

    async def __aexit__(self, exc_type, *_args):
        if exc_type is not None:
            for model, documents in self.before.items():
                self.collections[model].documents = documents
            self.events.append(("transaction", "rollback"))
        else:
            self.events.append(("transaction", "commit"))
        return False


class FakeSession:
    def __init__(self, collections, events):
        self.collections = collections
        self.events = events

    async def start_transaction(self):
        return FakeTransaction(self.collections, self.events)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False


class FakeClient:
    def __init__(self, collections, events):
        self.collections = collections
        self.events = events

    def start_session(self):
        return FakeSession(self.collections, self.events)


class FakeDatabaseManager:
    def __init__(self, collections, events):
        self.client = FakeClient(collections, events)


def _get_path(document, path):
    value = document
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def _matches(document, query):
    for field, expected in query.items():
        actual = _get_path(document, field)
        if isinstance(expected, dict) and "$in" in expected:
            if actual not in expected["$in"]:
                return False
        elif actual != expected:
            return False
    return True


@pytest.fixture
def confirmation_state(monkeypatch, tmp_path):
    events = []
    model_types = (
        TimetableImport,
        AllocationDraftRevision,
        AllocationDraftRow,
        ConfirmedAllocationSnapshot,
        ConfirmedAllocationRow,
        ValidationScopeRevision,
        Department,
        AcademicTerm,
        Program,
        Section,
        Course,
        Faculty,
        Room,
    )
    collections = {
        model: FakeCollection(events)
        for model in model_types
    }
    monkeypatch.setattr(
        Document,
        "get_pymongo_collection",
        classmethod(lambda model: collections[model]),
    )

    async def insert_snapshot(snapshot, **_kwargs):
        collections[ConfirmedAllocationSnapshot].add(
            snapshot,
            collection_name="snapshot",
        )
        return snapshot

    async def insert_revision(revision, **_kwargs):
        collections[AllocationDraftRevision].add(
            revision,
            collection_name="draft_revision",
        )
        return revision

    async def insert_rows(_model, documents, **_kwargs):
        for document in documents:
            if document.id is None:
                document.id = PydanticObjectId()
            collection_name = (
                "confirmed_row"
                if isinstance(document, ConfirmedAllocationRow)
                else "draft_row"
            )
            target = (
                ConfirmedAllocationRow
                if isinstance(document, ConfirmedAllocationRow)
                else AllocationDraftRow
            )
            collections[target].add(
                document,
                collection_name=collection_name,
            )

    monkeypatch.setattr(ConfirmedAllocationSnapshot, "insert", insert_snapshot)
    monkeypatch.setattr(AllocationDraftRevision, "insert", insert_revision)
    monkeypatch.setattr(
        AllocationDraftRow,
        "insert_many",
        classmethod(insert_rows),
    )
    monkeypatch.setattr(
        ConfirmedAllocationRow,
        "insert_many",
        classmethod(insert_rows),
    )

    department_id = PydanticObjectId()
    term_id = PydanticObjectId()
    program_id = PydanticObjectId()
    section_id = PydanticObjectId()
    course_id = PydanticObjectId()
    faculty_id = PydanticObjectId()
    general_room_id = PydanticObjectId()
    specific_room_id = PydanticObjectId()
    import_id = PydanticObjectId()
    revision_id = PydanticObjectId()

    department = Department(
        id=department_id,
        code="SCI",
        name="Science",
    )
    term = AcademicTerm(
        id=term_id,
        code="2026S",
        name="Spring 2026",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 6, 1),
        timezone="UTC",
    )
    program = Program(
        id=program_id,
        department_id=department_id,
        code="BSCS",
        name="Computer Science",
        normal_duration_semesters=8,
    )
    section = Section(
        id=section_id,
        program_id=program_id,
        academic_term_id=term_id,
        semester_number=1,
        section_code="A",
    )
    course = Course(
        id=course_id,
        course_code="CS101",
        title="Programming Fundamentals",
        credits=3,
    )
    faculty = Faculty(
        id=faculty_id,
        employee_code="T001",
        given_name="Ada",
        family_name="Lovelace",
        department_id=department_id,
    )
    general_room = Room(
        id=general_room_id,
        room_identity_key="sci-101",
        room_code="SCI-101",
        room_type=RoomType.CLASSROOM,
        capacity=40,
        default_allocation_policy=AllocationPolicy.SHARED,
    )
    specific_room = Room(
        id=specific_room_id,
        room_identity_key="sci-lab-1",
        room_code="SCI-LAB-1",
        room_type=RoomType.LABORATORY,
        capacity=24,
        default_allocation_policy=AllocationPolicy.SHARED,
    )
    for model, document in (
        (Department, department),
        (AcademicTerm, term),
        (Program, program),
        (Section, section),
        (Course, course),
        (Faculty, faculty),
        (Room, general_room),
        (Room, specific_room),
    ):
        collections[model].add(document)

    import_document = TimetableImport(
        id=import_id,
        status=ImportStatus.VALIDATED,
        source_format=ImportFormat.XLSX,
        content_sha256="a" * 64,
        department_id=department_id,
        academic_term_id=term_id,
    )
    collections[TimetableImport].add(import_document)

    row = AllocationDraftRow(
        id=PydanticObjectId(),
        import_id=import_id,
        draft_revision_id=revision_id,
        row_id=uuid4(),
        source_record_id=uuid4(),
        source_sheet="Semester 1",
        source_row=4,
        raw_extracted_values={"course": "CS101", "room": "B-12"},
        department_id=department_id,
        academic_term_id=term_id,
        program_id=program_id,
        section_id=section_id,
        course_id=course_id,
        teacher_ids=(faculty_id,),
        department_label="Science",
        program_label="BSCS",
        semester_number=1,
        section_label="A",
        course_code="CS101",
        course_name="Programming Fundamentals",
        teacher_labels=("Ada Lovelace",),
        credit_notation="3(2+1)",
        course_credit_hours=3,
        component_code="THEORY",
        component_type=AllocationComponentType.THEORY,
        component_credit_hours=2,
        weekly_meetings=2,
        duration_minutes=60,
        room_label="B-12",
        general_room_ids=(general_room_id,),
        specific_room_id=specific_room_id,
        fixed_weekday=Weekday.TUESDAY,
        fixed_start_minute=540,
        fixed_end_minute=600,
        entity_mappings=(
            AllocationEntityMapping(
                entity_type=ExternalEntityType.PROGRAM,
                source_identifier="BSCS",
                canonical_id=program_id,
            ),
            AllocationEntityMapping(
                entity_type=ExternalEntityType.SECTION,
                source_identifier="A",
                canonical_id=section_id,
            ),
            AllocationEntityMapping(
                entity_type=ExternalEntityType.COURSE,
                source_identifier="CS101",
                canonical_id=course_id,
            ),
            AllocationEntityMapping(
                entity_type=ExternalEntityType.FACULTY,
                source_identifier="Ada Lovelace",
                canonical_id=faculty_id,
            ),
        ),
    )
    revision = AllocationDraftRevision(
        id=revision_id,
        import_id=import_id,
        revision=1,
        status=AllocationDraftRevisionStatus.DRAFT,
        row_count=1,
        content_sha256=compute_allocation_draft_content_sha256([row]),
    )
    collections[AllocationDraftRevision].add(revision)
    collections[AllocationDraftRow].add(row)

    manager = FakeDatabaseManager(collections, events)
    confirmation_service = AllocationConfirmationService(manager)
    state = {
        "collections": collections,
        "events": events,
        "manager": manager,
        "service": confirmation_service,
        "import_id": import_id,
        "revision_id": revision_id,
        "revision": revision,
        "row": row,
        "department_id": department_id,
        "term_id": term_id,
        "program_id": program_id,
        "section_id": section_id,
        "course_id": course_id,
        "faculty_id": faculty_id,
        "general_room_id": general_room_id,
        "specific_room_id": specific_room_id,
        "tmp_path": tmp_path,
    }
    return state


def _request(expected_revision=1):
    return AllocationConfirmationRequest(
        expected_revision=expected_revision,
        semester_off_day_preferences=[
            SemesterOffDayPreference(semester_number=1, off_days=1)
        ],
        working_weekdays=[
            Weekday.MONDAY,
            Weekday.TUESDAY,
            Weekday.WEDNESDAY,
            Weekday.THURSDAY,
            Weekday.FRIDAY,
        ],
    )


def _replace_record(collection, document):
    identifier = document.id
    for index, record in enumerate(collection.documents):
        if record.get("_id") == identifier:
            collection.documents[index] = document.model_dump(
                mode="python",
                by_alias=True,
                exclude_none=True,
            )
            return
    raise AssertionError("Document to replace was not found.")


def _replace_matching_metadata(
    state,
    *,
    status,
    errors=(),
    warnings=(),
    assigned_hall_label=None,
):
    row = state["row"].model_copy(
        update={
            "matching_status": status,
            "matching_method": (
                AllocationMatchMethod.SUBJECT_NAME
                if status == AllocationMatchStatus.MATCHED_BY_SUBJECT_NAME
                else None
            ),
            "matching_errors": errors,
            "matching_warnings": warnings,
            "assigned_hall_label": assigned_hall_label,
        }
    )
    revision = state["revision"].model_copy(
        update={
            "content_sha256": compute_allocation_draft_content_sha256([row])
        }
    )
    _replace_record(state["collections"][AllocationDraftRow], row)
    _replace_record(state["collections"][AllocationDraftRevision], revision)
    state["row"] = row
    state["revision"] = revision
    return row


def _assert_matching_confirmation_error(
    state,
    matching_issue,
    *,
    matching_issues=None,
):
    _replace_matching_metadata(
        state,
        status=AllocationMatchStatus.MATCH_ERROR,
        errors=matching_issues or (matching_issue,),
    )
    with pytest.raises(AllocationImportServiceError) as error:
        asyncio.run(state["service"].confirm(state["import_id"], _request()))

    assert error.value.status_code == 422
    matching_errors = [
        issue
        for issue in error.value.errors
        if issue["code"] == matching_issue.code
    ]
    assert len(matching_errors) == 1
    return matching_errors[0]


@pytest.mark.parametrize("room_field", ["general_room_ids", "specific_room_id"])
def test_draft_validation_rejects_inactive_rooms(
    confirmation_state,
    room_field,
):
    state = confirmation_state
    room_records = state["collections"][Room].documents
    for record in room_records:
        target_id = (
            state["general_room_id"]
            if room_field == "general_room_ids"
            else state["specific_room_id"]
        )
        if record["_id"] == target_id:
            record["is_active"] = False

    response = asyncio.run(
        state["service"].validate_draft(state["import_id"], _request())
    )

    codes = {issue.code for issue in response.errors}
    assert response.valid is False
    assert "room_inactive" in codes
    assert all(
        issue.row_id == state["row"].row_id
        for issue in response.errors
        if issue.code == "room_inactive"
    )


def _prepare_unassigned_room_assignment_row(state):
    collection = state["collections"][AllocationDraftRow]
    original = AllocationDraftRow.model_validate(collection.documents[0])
    warning = AllocationValidationIssue(
        code="subject_name_fallback",
        severity=AllocationIssueSeverity.WARNING,
        message="Subject name matching was used.",
    )
    error = AllocationValidationIssue(
        code="hall_record_unmatched",
        severity=AllocationIssueSeverity.ERROR,
        message="No Hall source record matched this department row.",
    )
    row = original.model_copy(
        update={
            "specific_room_id": None,
            "matching_status": AllocationMatchStatus.UNASSIGNED,
            "matching_method": None,
            "matching_warnings": (warning,),
            "matching_errors": (error,),
            "assigned_hall_label": None,
            "source_filename": "department.csv",
        }
    )
    collection.documents[0] = row.model_dump(
        mode="python",
        by_alias=True,
        exclude_none=True,
    )
    revision = next(
        document
        for document in state["collections"][AllocationDraftRevision].documents
        if document["_id"] == state["revision_id"]
    )
    revision["content_sha256"] = compute_allocation_draft_content_sha256([row])
    return row


def test_specific_room_assignment_creates_revision_and_preserves_matching_data(
    confirmation_state,
    monkeypatch,
):
    state = confirmation_state
    original_row = _prepare_unassigned_room_assignment_row(state)
    original_row_record = copy.deepcopy(
        state["collections"][AllocationDraftRow].documents[0]
    )
    original_revision = copy.deepcopy(
        state["collections"][AllocationDraftRevision].documents[0]
    )
    assigned_room_id = PydanticObjectId()
    state["collections"][Room].add(
        Room(
            id=assigned_room_id,
            room_identity_key="sci-202",
            room_code="SCI-202",
            room_type=RoomType.CLASSROOM,
            capacity=32,
            default_allocation_policy=AllocationPolicy.SHARED,
        )
    )

    async def skip_reference_validation(*_args, **_kwargs):
        return None

    monkeypatch.setattr(
        "app.services.allocation_import.service.validate_document_references",
        skip_reference_validation,
    )
    service = AllocationImportService(
        state["manager"],
        state["tmp_path"],
        max_upload_bytes=100_000,
    )
    response = asyncio.run(
        service.update_row(
            state["import_id"],
            original_row.row_id,
            AllocationDraftRowPatchRequest(
                expected_revision=1,
                changes=AllocationDraftRowFields(
                    specific_room_id=assigned_room_id,
                ),
            ),
        )
    )

    rows = state["collections"][AllocationDraftRow].documents
    old_row_record = next(
        item
        for item in rows
        if item["draft_revision_id"] == state["revision_id"]
    )
    new_row = AllocationDraftRow.model_validate(
        next(
            item
            for item in rows
            if item["draft_revision_id"] != state["revision_id"]
        )
    )
    revisions = state["collections"][AllocationDraftRevision].documents
    old_revision = next(item for item in revisions if item["revision"] == 1)
    new_revision = next(item for item in revisions if item["revision"] == 2)

    assert response.current_revision == 2
    assert old_revision["status"] == AllocationDraftRevisionStatus.SUPERSEDED
    assert old_revision["content_sha256"] == original_revision["content_sha256"]
    assert old_row_record == original_row_record
    assert new_row.specific_room_id == assigned_room_id
    assert new_row.matching_status == AllocationMatchStatus.UNASSIGNED
    assert new_row.matching_method == original_row.matching_method
    assert new_row.matching_warnings == original_row.matching_warnings
    assert new_row.matching_errors == original_row.matching_errors
    assert new_row.room_label == original_row.room_label
    assert new_row.assigned_hall_label == original_row.assigned_hall_label
    assert new_row.source_role == original_row.source_role
    assert new_row.source_filename == original_row.source_filename
    assert new_row.source_record_id == original_row.source_record_id
    assert new_row.source_sheet == original_row.source_sheet
    assert new_row.source_row == original_row.source_row
    assert new_row.fixed_weekday == original_row.fixed_weekday
    assert new_row.fixed_start_minute == original_row.fixed_start_minute
    assert new_row.fixed_end_minute == original_row.fixed_end_minute
    assert new_revision["content_sha256"] == compute_allocation_draft_content_sha256(
        [new_row]
    )
    assert new_revision["content_sha256"] != old_revision["content_sha256"]


@pytest.mark.parametrize("room_state", ["inactive", "missing"])
def test_specific_room_assignment_rejects_invalid_room_without_new_revision(
    confirmation_state,
    monkeypatch,
    room_state,
):
    state = confirmation_state
    row = _prepare_unassigned_room_assignment_row(state)
    room_id = PydanticObjectId()
    if room_state == "inactive":
        state["collections"][Room].add(
            Room(
                id=room_id,
                room_identity_key="sci-202",
                room_code="SCI-202",
                room_type=RoomType.CLASSROOM,
                capacity=32,
                default_allocation_policy=AllocationPolicy.SHARED,
            )
        )
        next(
            room
            for room in state["collections"][Room].documents
            if room["_id"] == room_id
        )["is_active"] = False

    rows_before = copy.deepcopy(
        state["collections"][AllocationDraftRow].documents
    )
    revisions_before = copy.deepcopy(
        state["collections"][AllocationDraftRevision].documents
    )

    async def skip_reference_validation(*_args, **_kwargs):
        return None

    monkeypatch.setattr(
        "app.services.allocation_import.service.validate_document_references",
        skip_reference_validation,
    )
    service = AllocationImportService(
        state["manager"],
        state["tmp_path"],
        max_upload_bytes=100_000,
    )
    with pytest.raises(AllocationImportServiceError) as error:
        asyncio.run(
            service.update_row(
                state["import_id"],
                row.row_id,
                AllocationDraftRowPatchRequest(
                    expected_revision=1,
                    changes=AllocationDraftRowFields(
                        specific_room_id=room_id,
                    ),
                ),
            )
        )

    assert error.value.status_code == 422
    assert "exist and be active" in error.value.detail
    assert state["collections"][AllocationDraftRow].documents == rows_before
    assert (
        state["collections"][AllocationDraftRevision].documents
        == revisions_before
    )


def test_general_room_update_creates_revision_and_preserves_specific_pin(
    confirmation_state,
    monkeypatch,
):
    state = confirmation_state
    new_room_id = PydanticObjectId()
    state["collections"][Room].add(
        Room(
            id=new_room_id,
            room_identity_key="sci-202",
            room_code="SCI-202",
            room_type=RoomType.CLASSROOM,
            capacity=32,
            default_allocation_policy=AllocationPolicy.SHARED,
        )
    )

    async def skip_reference_validation(*_args, **_kwargs):
        return None

    monkeypatch.setattr(
        "app.services.allocation_import.service.validate_document_references",
        skip_reference_validation,
    )
    service = AllocationImportService(
        state["manager"],
        state["tmp_path"],
        max_upload_bytes=100_000,
    )
    request = AllocationGeneralRoomSettingsRequest(
        expected_revision=1,
        room_ids=(new_room_id,),
    )
    response = asyncio.run(
        service.update_general_rooms(
            state["import_id"],
            room_ids=request.room_ids,
            expected_revision=request.expected_revision,
        )
    )

    assert response.current_revision == 2
    current_rows = state["collections"][AllocationDraftRow].documents
    current_row = next(
        row
        for row in current_rows
        if row["draft_revision_id"] != state["revision_id"]
    )
    assert current_row["general_room_ids"] == (new_room_id,)
    assert current_row["specific_room_id"] == state["specific_room_id"]
    assert current_row["room_label"] == "B-12"


def test_general_room_update_rejects_inactive_room_without_new_revision(
    confirmation_state,
    monkeypatch,
):
    state = confirmation_state
    for record in state["collections"][Room].documents:
        if record["_id"] == state["general_room_id"]:
            record["is_active"] = False

    async def skip_reference_validation(*_args, **_kwargs):
        return None

    monkeypatch.setattr(
        "app.services.allocation_import.service.validate_document_references",
        skip_reference_validation,
    )
    service = AllocationImportService(
        state["manager"],
        state["tmp_path"],
        max_upload_bytes=100_000,
    )
    with pytest.raises(AllocationImportServiceError) as error:
        asyncio.run(
            service.update_general_rooms(
                state["import_id"],
                room_ids=(state["general_room_id"],),
                expected_revision=1,
            )
        )

    assert error.value.status_code == 422
    assert len(state["collections"][AllocationDraftRevision].documents) == 1
    assert len(state["collections"][AllocationDraftRow].documents) == 1


def test_draft_validation_rejects_missing_mapping_and_incomplete_duration(
    confirmation_state,
):
    state = confirmation_state
    row = state["row"].model_copy(
        update={
            "duration_minutes": None,
            "entity_mappings": tuple(
                mapping
                for mapping in state["row"].entity_mappings
                if mapping.entity_type != ExternalEntityType.COURSE
            ),
        }
    )
    revision = state["revision"].model_copy(
        update={
            "content_sha256": compute_allocation_draft_content_sha256([row])
        }
    )
    _replace_record(state["collections"][AllocationDraftRow], row)
    _replace_record(state["collections"][AllocationDraftRevision], revision)

    response = asyncio.run(
        state["service"].validate_draft(state["import_id"], _request())
    )

    errors = {(issue.code, issue.field_path) for issue in response.errors}
    assert ("required_field_missing", "duration_minutes") in errors
    assert ("required_mapping_missing", "entity_mappings.course") in errors


def test_draft_validation_detects_changed_content_and_off_day_mismatch(
    confirmation_state,
):
    state = confirmation_state
    row = state["row"].model_copy(update={"course_name": "Changed course"})
    _replace_record(state["collections"][AllocationDraftRow], row)
    request = AllocationConfirmationRequest(
        expected_revision=1,
        semester_off_day_preferences=[
            SemesterOffDayPreference(semester_number=2, off_days=1)
        ],
        working_weekdays=[Weekday.MONDAY, Weekday.TUESDAY],
    )

    response = asyncio.run(
        state["service"].validate_draft(state["import_id"], request)
    )

    codes = {issue.code for issue in response.errors}
    assert "draft_content_hash_mismatch" in codes
    assert "semester_off_day_preferences_mismatch" in codes


def test_draft_validation_rejects_duplicate_row_ids(confirmation_state):
    state = confirmation_state
    duplicate = state["row"].model_copy(
        update={"id": PydanticObjectId(), "source_row": 5}
    )
    state["collections"][AllocationDraftRow].add(duplicate)
    revision = state["revision"].model_copy(
        update={
            "row_count": 2,
            "content_sha256": compute_allocation_draft_content_sha256(
                [state["row"], duplicate]
            ),
        }
    )
    _replace_record(state["collections"][AllocationDraftRevision], revision)
    request = AllocationConfirmationRequest(
        expected_revision=1,
        semester_off_day_preferences=[
            SemesterOffDayPreference(semester_number=1, off_days=1)
        ],
        working_weekdays=[Weekday.MONDAY, Weekday.TUESDAY],
    )

    response = asyncio.run(
        state["service"].validate_draft(state["import_id"], request)
    )

    assert any(issue.code == "duplicate_row_identity" for issue in response.errors)


def test_conflicting_course_codes_block_confirmation_with_source_details(
    confirmation_state,
):
    state = confirmation_state
    issue = AllocationValidationIssue(
        code="course_code_conflict",
        severity=AllocationIssueSeverity.ERROR,
        message=(
            "Course Codes conflict: department 'CS101' and hall 'CS102'. "
            "Subject Name fallback is not allowed."
        ),
        field_path="course_code",
    )

    returned = _assert_matching_confirmation_error(state, issue)

    assert returned["message"] == issue.message
    assert returned["field_path"] == "course_code"
    assert returned["row_id"] == str(state["row"].row_id)
    assert returned["source_sheet"] == state["row"].source_sheet
    assert returned["source_row"] == state["row"].source_row
    assert not state["collections"][ConfirmedAllocationSnapshot].documents
    assert not state["collections"][ConfirmedAllocationRow].documents
    assert (
        state["collections"][AllocationDraftRevision].documents[0]["status"]
        == AllocationDraftRevisionStatus.DRAFT
    )
    assert state["events"][-1] == ("transaction", "rollback")


def test_ambiguous_matching_error_blocks_confirmation(confirmation_state):
    state = confirmation_state
    issue = AllocationValidationIssue(
        code="multiple_hall_matches",
        severity=AllocationIssueSeverity.ERROR,
        message="More than one Hall Allocation record could match this subject.",
        field_path="course_name",
    )

    returned = _assert_matching_confirmation_error(
        state,
        issue,
        matching_issues=(issue, issue),
    )

    assert returned["code"] == issue.code
    assert returned["message"] == issue.message
    assert returned["field_path"] == "course_name"
    assert state["events"][-1] == ("transaction", "rollback")


def test_missing_matching_identifiers_block_confirmation(confirmation_state):
    state = confirmation_state
    issue = AllocationValidationIssue(
        code="missing_subject_identifiers",
        severity=AllocationIssueSeverity.ERROR,
        message=(
            "Both Course Code and Subject Name are missing from the required "
            "Department Allocation source row."
        ),
        field_path="course_code",
    )

    returned = _assert_matching_confirmation_error(state, issue)

    assert returned["code"] == "missing_subject_identifiers"
    assert returned["message"] == issue.message
    assert returned["row_id"] == str(state["row"].row_id)


def test_matching_warning_does_not_block_confirmation(confirmation_state):
    state = confirmation_state
    warning = AllocationValidationIssue(
        code="subject_name_fallback",
        severity=AllocationIssueSeverity.WARNING,
        message=(
            "Matched by normalized Subject Name because a Course Code was "
            "missing."
        ),
        field_path="course_name",
    )
    _replace_matching_metadata(
        state,
        status=AllocationMatchStatus.MATCHED_BY_SUBJECT_NAME,
        warnings=(warning,),
        assigned_hall_label="Hall 2",
    )

    response = asyncio.run(
        state["service"].confirm(state["import_id"], _request())
    )

    assert response.row_count == 1
    persisted_row = AllocationDraftRow.model_validate(
        state["collections"][AllocationDraftRow].documents[0]
    )
    assert persisted_row.matching_warnings == (warning,)
    assert persisted_row.matching_errors == ()
    assert state["events"][-1] == ("transaction", "commit")


def test_unassigned_subject_without_matching_error_remains_confirmable(
    confirmation_state,
):
    state = confirmation_state
    row = _replace_matching_metadata(
        state,
        status=AllocationMatchStatus.UNASSIGNED,
    ).model_copy(
        update={
            "room_label": None,
            "specific_room_id": None,
            "general_room_ids": (),
        }
    )
    revision = state["revision"].model_copy(
        update={
            "content_sha256": compute_allocation_draft_content_sha256([row])
        }
    )
    _replace_record(state["collections"][AllocationDraftRow], row)
    _replace_record(state["collections"][AllocationDraftRevision], revision)
    state["row"] = row
    state["revision"] = revision

    response = asyncio.run(
        state["service"].confirm(state["import_id"], _request())
    )

    assert response.row_count == 1
    assert state["row"].matching_status == AllocationMatchStatus.UNASSIGNED
    assert state["row"].specific_room_id is None
    assert state["row"].general_room_ids == ()
    confirmed_row = state["collections"][ConfirmedAllocationRow].documents[0]
    assert confirmed_row["data"].get("specific_room_id") is None
    assert confirmed_row["data"]["general_room_ids"] == ()


def test_legacy_draft_without_matching_metadata_still_confirms(
    confirmation_state,
):
    state = confirmation_state
    stored_row = state["collections"][AllocationDraftRow].documents[0]
    for field in (
        "matching_status",
        "matching_method",
        "matching_warnings",
        "matching_errors",
    ):
        stored_row.pop(field, None)

    response = asyncio.run(
        state["service"].confirm(state["import_id"], _request())
    )

    assert response.row_count == 1
    assert state["events"][-1] == ("transaction", "commit")


def test_existing_validation_errors_still_block_confirmation(confirmation_state):
    state = confirmation_state
    row = state["row"].model_copy(
        update={
            "validation_issues": (
                AllocationValidationIssue(
                    code="invalid_source_value",
                    severity=AllocationIssueSeverity.ERROR,
                    message="The source value is invalid.",
                    field_path="course_code",
                ),
            )
        }
    )
    revision = state["revision"].model_copy(
        update={
            "content_sha256": compute_allocation_draft_content_sha256([row])
        }
    )
    _replace_record(state["collections"][AllocationDraftRow], row)
    _replace_record(state["collections"][AllocationDraftRevision], revision)

    with pytest.raises(AllocationImportServiceError) as error:
        asyncio.run(state["service"].confirm(state["import_id"], _request()))

    assert error.value.status_code == 422
    assert any(issue["code"] == "draft_row_has_errors" for issue in error.value.errors)
    assert not state["collections"][ConfirmedAllocationSnapshot].documents
    assert state["events"][-1] == ("transaction", "rollback")


def test_confirm_persists_verified_snapshot_and_retrieves_rows(
    confirmation_state,
    monkeypatch,
):
    state = confirmation_state
    operations = []
    from app.services.references import validate_allocation_persistence_operation

    def record_operation(document, operation):
        operations.append((type(document), operation))
        validate_allocation_persistence_operation(document, operation)

    monkeypatch.setattr(
        "app.services.allocation_import.confirmation.validate_allocation_persistence_operation",
        record_operation,
    )
    response = asyncio.run(
        state["service"].confirm(state["import_id"], _request())
    )

    assert response.snapshot_revision == 1
    assert response.row_count == 1
    assert state["collections"][ConfirmedAllocationSnapshot].documents
    assert len(state["collections"][ConfirmedAllocationRow].documents) == 1
    stored_row = state["collections"][ConfirmedAllocationRow].documents[0]
    assert stored_row["data"]["specific_room_id"] == state["specific_room_id"]
    assert stored_row["data"]["general_room_ids"] == (state["general_room_id"],)
    assert stored_row["data"]["fixed_start_minute"] == 540
    assert state["collections"][AllocationDraftRevision].documents[0][
        "status"
    ] == AllocationDraftRevisionStatus.CONFIRMED
    assert state["events"][-1] == ("transaction", "commit")
    assert operations == [
        (ConfirmedAllocationSnapshot, "insert"),
        (ConfirmedAllocationRow, "insert"),
    ]

    page = asyncio.run(
        state["service"].get_confirmed_snapshot(
            state["import_id"],
            snapshot_revision=1,
            page=1,
            page_size=10,
        )
    )
    assert page.total == 1
    assert len(page.items) == 1
    assert page.items[0].data.specific_room_id == state["specific_room_id"]


def test_confirmation_verification_failure_rolls_back_partial_snapshot(
    confirmation_state,
    monkeypatch,
):
    state = confirmation_state

    async def fail_verification(*_args, **_kwargs):
        raise InvalidDocumentRelationshipError("snapshot rows do not match")

    monkeypatch.setattr(
        "app.services.allocation_import.confirmation.validate_confirmed_allocation_snapshot_rows",
        fail_verification,
    )
    with pytest.raises(AllocationImportServiceError) as error:
        asyncio.run(state["service"].confirm(state["import_id"], _request()))

    assert error.value.status_code == 503
    assert not state["collections"][ConfirmedAllocationSnapshot].documents
    assert not state["collections"][ConfirmedAllocationRow].documents
    assert (
        state["collections"][AllocationDraftRevision].documents[0]["status"]
        == AllocationDraftRevisionStatus.DRAFT
    )
    assert state["events"][-1] == ("transaction", "rollback")


def test_duplicate_confirmation_is_idempotent(confirmation_state):
    state = confirmation_state
    first = asyncio.run(
        state["service"].confirm(state["import_id"], _request())
    )
    second = asyncio.run(
        state["service"].confirm(state["import_id"], _request())
    )
    assert second.id == first.id
    with pytest.raises(AllocationImportServiceError) as error:
        asyncio.run(
            state["service"].confirm(
                state["import_id"],
                AllocationConfirmationRequest(
                    expected_revision=1,
                    semester_off_day_preferences=[
                        SemesterOffDayPreference(
                            semester_number=1,
                            off_days=0,
                        )
                    ],
                    working_weekdays=_request().working_weekdays,
                ),
            )
        )
    assert error.value.status_code == 409


def test_snapshot_retrieval_rejects_modified_confirmed_content(
    confirmation_state,
):
    state = confirmation_state
    asyncio.run(state["service"].confirm(state["import_id"], _request()))
    stored_row = state["collections"][ConfirmedAllocationRow].documents[0]
    stored_row["data"]["course_name"] = "Tampered"

    with pytest.raises(AllocationImportServiceError) as error:
        asyncio.run(
            state["service"].get_confirmed_snapshot(
                state["import_id"],
                snapshot_revision=1,
                page=1,
                page_size=10,
            )
        )

    assert error.value.status_code == 503


def test_snapshot_retrieval_checks_import_scope_ownership(
    confirmation_state,
):
    state = confirmation_state
    asyncio.run(state["service"].confirm(state["import_id"], _request()))
    state["collections"][TimetableImport].documents[0][
        "department_id"
    ] = PydanticObjectId()

    with pytest.raises(AllocationImportServiceError) as error:
        asyncio.run(
            state["service"].get_confirmed_snapshot(
                state["import_id"],
                snapshot_revision=1,
                page=1,
                page_size=10,
            )
        )

    assert error.value.status_code == 503


def test_concurrent_confirmation_write_loser_is_rejected(
    confirmation_state,
    monkeypatch,
):
    state = confirmation_state
    revisions = state["collections"][AllocationDraftRevision]

    async def lose_race(_query, _update, **_kwargs):
        return SimpleNamespace(matched_count=0)

    monkeypatch.setattr(revisions, "update_one", lose_race)
    with pytest.raises(AllocationImportServiceError) as error:
        asyncio.run(state["service"].confirm(state["import_id"], _request()))
    assert error.value.status_code == 409
    assert not state["collections"][ConfirmedAllocationSnapshot].documents
    assert not state["collections"][ConfirmedAllocationRow].documents

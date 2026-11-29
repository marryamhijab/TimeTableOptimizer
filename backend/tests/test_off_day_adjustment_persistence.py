"""Mocked transaction tests for immutable off-day timetable versions."""

from collections import defaultdict
from copy import deepcopy
from dataclasses import replace
import asyncio
from uuid import uuid4
from types import SimpleNamespace

import pytest
from beanie import PydanticObjectId
from pymongo.errors import PyMongoError

from app.core.exceptions import GenerationServiceError
from app.models.timetable import (
    VersionChangeType,
    Timetable,
    TimetableAuditEvent,
    TimetableEntry,
    TimetableGenerationRun,
    TimetableVersion,
    TimetableVersionPolicySnapshot,
)
from app.models.imports import ConfirmedAllocationSnapshot
from app.schemas.generation_api import SemesterActualOffDays
from app.services.generation.off_day_adjustment import (
    OffDayAdjustmentService,
    compute_timetable_entries_sha256,
)
from app.services.generation.orchestrator import OffDayAdjustmentSolveResult
from app.services.generation.solver.feasibility import SelectedMeetingAssignment
from app.services.references import (
    TimetableVersionMutationError,
    _dynamic_reference_rules,
    validate_timetable_persistence_operation,
)


class MemoryCursor:
    def __init__(self, rows):
        self.rows = rows

    async def to_list(self, length=None):
        return list(self.rows if length is None else self.rows[:length])


class MemoryCollection:
    def __init__(self, database, name):
        self.database = database
        self.name = name

    def _rows(self, session):
        return session.working[self.name]

    async def count_documents(self, query, *, session):
        return len(
            [
                row
                for row in self._rows(session)
                if all(row.get(key) == value for key, value in query.items())
            ]
        )

    def find(self, query, *, session):
        return MemoryCursor(
            [
                row
                for row in self._rows(session)
                if all(row.get(key) == value for key, value in query.items())
            ]
        )

    async def find_one(self, query, *, session):
        for row in self._rows(session):
            if all(row.get(key) == value for key, value in query.items()):
                return row
        return None

    async def update_one(self, query, update, *, session):
        for row in self._rows(session):
            if all(row.get(key) == value for key, value in query.items()):
                row.update(update.get("$set", {}))
                return SimpleNamespace(matched_count=1, modified_count=1)
        return SimpleNamespace(matched_count=0, modified_count=0)


class MemoryTransaction:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        self.session.working = deepcopy(self.session.database.documents)
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        if exc_type is None:
            self.session.database.documents = self.session.working
        return False


class MemorySession:
    def __init__(self, database):
        self.database = database
        self.working = defaultdict(list)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def start_transaction(self):
        return MemoryTransaction(self)

    def insert(self, collection_name, document):
        self.working[collection_name].append(
            document.model_dump(mode="python", by_alias=True)
        )


class MemoryClient:
    def __init__(self, database):
        self.database = database

    def start_session(self):
        return MemorySession(self.database)


class MemoryDatabaseManager:
    def __init__(self):
        self.documents = defaultdict(list)
        self.fail_entry_insert = False
        self.client = MemoryClient(self)


def _assignment(weekday: str) -> SelectedMeetingAssignment:
    return SelectedMeetingAssignment(
        meeting_key="row-1:lecture:1",
        offering_id=str(PydanticObjectId()),
        section_id=str(PydanticObjectId()),
        course_id=str(PydanticObjectId()),
        component_code="LECTURE",
        weekly_meeting_index=1,
        weekday=weekday,
        start_minute=480,
        end_minute=540,
        instructor_id=str(PydanticObjectId()),
        room_id=str(PydanticObjectId()),
    )


def _solve_result():
    department_id = PydanticObjectId()
    term_id = PydanticObjectId()
    snapshot_id = PydanticObjectId()
    meeting = _assignment("monday")
    adjusted = replace(meeting, weekday="tuesday")
    solver_input = SimpleNamespace(
        semester_numbers=(1,),
        sections=(
            SimpleNamespace(
                section_id=meeting.section_id,
                semester_number=1,
            ),
        ),
        rooms=(SimpleNamespace(room_id=meeting.room_id, room_code="R1"),),
        faculty=(
            SimpleNamespace(
                faculty_id=meeting.instructor_id,
                employee_code="F001",
            ),
        ),
    )
    snapshot = SimpleNamespace(
        confirmed_snapshot_id=snapshot_id,
        allocation_snapshot_hash="b" * 64,
        snapshot_hash="a" * 64,
        department=SimpleNamespace(id=department_id),
        academic_term=SimpleNamespace(id=term_id),
        scope_revisions=(),
    )
    return OffDayAdjustmentSolveResult(
        snapshot=snapshot,
        solver_input=solver_input,
        selected_assignments=(meeting,),
        adjusted_assignments=(adjusted,),
        working_weekdays=("monday", "tuesday"),
        candidate_count=4,
        elapsed_seconds=0.1,
    )


def _install_memory_persistence(monkeypatch, database):
    models = (
        Timetable,
        TimetableGenerationRun,
        TimetableVersion,
        TimetableEntry,
        TimetableVersionPolicySnapshot,
        TimetableAuditEvent,
    )

    async def insert(document, *, session=None):
        session.insert(document.Settings.name, document)
        return document

    for model in models:
        monkeypatch.setattr(model, "insert", insert)
        monkeypatch.setattr(
            model,
            "get_pymongo_collection",
            classmethod(
                lambda cls: MemoryCollection(database, cls.Settings.name)
            ),
        )

    async def insert_many(cls, documents, *, session=None):
        for index, document in enumerate(documents):
            session.insert(cls.Settings.name, document)
            if database.fail_entry_insert and index == 0:
                raise PyMongoError("injected partial entry write")
        return SimpleNamespace(inserted_ids=[item.id for item in documents])

    monkeypatch.setattr(TimetableEntry, "insert_many", classmethod(insert_many))

    async def validate_references(*args, **kwargs):
        return None

    monkeypatch.setattr(
        "app.services.generation.off_day_adjustment.validate_document_references",
        validate_references,
    )


def test_adjustment_persists_baseline_and_new_version_with_hashes(monkeypatch):
    database = MemoryDatabaseManager()
    _install_memory_persistence(monkeypatch, database)
    service = OffDayAdjustmentService(database, orchestrator=None)
    generation_run_id = PydanticObjectId()

    timetable, original, adjusted = asyncio.run(
        service._persist(
            result=_solve_result(),
            alternative_id="c" * 64,
            generation_run_id=generation_run_id,
            semester_off_days=[
                SemesterActualOffDays(
                    semester_number=1,
                    off_day_count=1,
                    off_weekdays=["monday"],
                )
            ],
        )
    )

    assert original.version_number == 1
    assert adjusted.version_number == 2
    assert adjusted.parent_version_id == original.id
    assert (
        adjusted.metadata_snapshot["generation_run_id"]
        == str(generation_run_id)
    )
    assert (
        adjusted.metadata_snapshot["selected_alternative_id"] == "c" * 64
    )
    assert original.snapshot_hash != adjusted.snapshot_hash
    assert len(database.documents["timetable_versions"]) == 2
    entries = database.documents["timetable_entries"]
    assert len(entries) == 2
    assert {
        row["version_id"] for row in entries
    } == {original.id, adjusted.id}
    assert database.documents["timetables"][0]["current_version_id"] == adjusted.id
    assert database.documents["timetables"][0]["version_counter"] == 2
    original_rows = [
        TimetableEntry.model_validate(row)
        for row in entries
        if row["version_id"] == original.id
    ]
    adjusted_rows = [
        TimetableEntry.model_validate(row)
        for row in entries
        if row["version_id"] == adjusted.id
    ]
    assert compute_timetable_entries_sha256(original_rows) == original.snapshot_hash
    assert compute_timetable_entries_sha256(adjusted_rows) == adjusted.snapshot_hash


def test_confirmed_snapshot_is_supported_version_policy_provenance():
    policy = TimetableVersionPolicySnapshot.model_construct(
        version_id=PydanticObjectId(),
        input_key="confirmed_allocation_generation_scope",
        input_type="confirmed_allocation_snapshot",
        snapshot={},
        snapshot_hash="a" * 64,
        source_id=PydanticObjectId(),
        source_collection="confirmed_allocation_snapshots",
    )

    rules = _dynamic_reference_rules(policy)

    assert any(
        rule.field_name == "source_id"
        and rule.target is ConfirmedAllocationSnapshot
        for rule in rules
    )


def test_failed_partial_entry_write_rolls_back_all_version_documents(monkeypatch):
    database = MemoryDatabaseManager()
    database.fail_entry_insert = True
    _install_memory_persistence(monkeypatch, database)
    service = OffDayAdjustmentService(database, orchestrator=None)

    with pytest.raises(GenerationServiceError, match="could not be saved"):
        asyncio.run(
            service._persist(
                result=_solve_result(),
                alternative_id="c" * 64,
                semester_off_days=[
                    SemesterActualOffDays(
                        semester_number=1,
                        off_day_count=1,
                        off_weekdays=["monday"],
                    )
                ],
            )
        )

    assert all(not documents for documents in database.documents.values())


def test_adjusted_version_retrieval_verifies_and_returns_saved_preferences(
    monkeypatch,
):
    database = MemoryDatabaseManager()
    _install_memory_persistence(monkeypatch, database)
    service = OffDayAdjustmentService(database, orchestrator=None)
    _, _, adjusted = asyncio.run(
        service._persist(
            result=_solve_result(),
            alternative_id="c" * 64,
            semester_off_days=[
                SemesterActualOffDays(
                    semester_number=1,
                    off_day_count=1,
                    off_weekdays=["monday"],
                )
            ],
        )
    )

    response = asyncio.run(service.get_version(adjusted.id))

    assert response.version_id == str(adjusted.id)
    assert response.entry_count == 1
    assert response.semester_off_days[0].off_day_count == 1
    assert response.entries[0].day_of_week == "tuesday"


def test_version_retrieval_rejects_modified_persisted_entries(monkeypatch):
    database = MemoryDatabaseManager()
    _install_memory_persistence(monkeypatch, database)
    service = OffDayAdjustmentService(database, orchestrator=None)
    _, _, adjusted = asyncio.run(
        service._persist(
            result=_solve_result(),
            alternative_id="c" * 64,
            semester_off_days=[
                SemesterActualOffDays(
                    semester_number=1,
                    off_day_count=1,
                    off_weekdays=["monday"],
                )
            ],
        )
    )
    adjusted_row = next(
        row
        for row in database.documents["timetable_entries"]
        if row["version_id"] == adjusted.id
    )
    adjusted_row["day_of_week"] = "monday"

    with pytest.raises(GenerationServiceError, match="integrity verification"):
        asyncio.run(service.get_version(adjusted.id))


@pytest.mark.parametrize("operation", ("update", "replace", "delete"))
def test_version_content_and_policy_are_append_only(operation, monkeypatch):
    for model in (
        TimetableVersion,
        TimetableEntry,
        TimetableVersionPolicySnapshot,
    ):
        monkeypatch.setattr(
            model,
            "get_pymongo_collection",
            classmethod(lambda cls: object()),
        )
    timetable_id = PydanticObjectId()
    version_id = PydanticObjectId()
    version = TimetableVersion(
        timetable_id=timetable_id,
        version_number=1,
        change_type=VersionChangeType.GENERATED,
        entry_count=0,
        snapshot_hash="a" * 64,
        snapshot_schema_version=1,
    )
    entry = TimetableEntry(
        timetable_id=timetable_id,
        version_id=version_id,
        entry_key=uuid4(),
        course_offering_id=PydanticObjectId(),
        section_id=PydanticObjectId(),
        component_code="LECTURE",
        meeting_index=1,
        day_of_week="monday",
        start_minute=480,
        end_minute=540,
    )
    policy = TimetableVersionPolicySnapshot(
        version_id=version_id,
        input_key="generation_scope",
        input_type="confirmed_snapshot",
        snapshot={},
        snapshot_hash="b" * 64,
    )

    for document in (version, entry, policy):
        validate_timetable_persistence_operation(document, "insert")
        with pytest.raises(TimetableVersionMutationError):
            validate_timetable_persistence_operation(document, operation)

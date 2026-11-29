import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID

import pytest
from beanie import Document, PydanticObjectId
from pydantic import ValidationError
from beanie.odm import documents as beanie_documents

from app.models import (
    AllocationDraftRevision,
    AllocationDraftRow,
    ConfirmedAllocationRow,
    ConfirmedAllocationSnapshot,
)
from app.models.base import Weekday
from app.models.imports import (
    AllocationComponentType,
    AllocationDraftRevisionStatus,
    AllocationEntityMapping,
    AllocationScopeRevision,
    AllocationValidationIssue,
    ExternalEntityType,
    ImportFormat,
    ConfirmedAllocationRowData,
    SemesterOffDayPreference,
    TimetableImport,
    compute_confirmed_allocation_content_sha256,
    verify_confirmed_allocation_content,
)
from app.models.catalog import AcademicTerm, Department, Program, Section
from app.services.references import (
    ConfirmedAllocationMutationError,
    InvalidDocumentRelationshipError,
    MissingDocumentReferenceError,
    validate_confirmed_allocation_snapshot_rows,
    validate_document_references,
    validate_document_relationships,
    validate_allocation_persistence_operation,
)


@pytest.fixture(autouse=True)
def construct_documents_without_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        Document,
        "get_pymongo_collection",
        classmethod(lambda _cls: None),
    )


def _make_snapshot(
    *,
    import_id: PydanticObjectId | None = None,
    draft_revision_id: PydanticObjectId | None = None,
    **overrides: object,
) -> ConfirmedAllocationSnapshot:
    department_id = overrides.pop("department_id", PydanticObjectId())
    academic_term_id = overrides.pop("academic_term_id", PydanticObjectId())
    rows = overrides.pop(
        "rows",
        (
            _make_confirmed_row_data(
                department_id=department_id,
                academic_term_id=academic_term_id,
            ),
        ),
    )
    values: dict[str, object] = {
        "import_id": import_id or PydanticObjectId(),
        "draft_revision_id": draft_revision_id or PydanticObjectId(),
        "department_id": department_id,
        "academic_term_id": academic_term_id,
        "snapshot_revision": 1,
        "semester_off_day_preferences": [
            SemesterOffDayPreference(semester_number=1, off_days=1),
            SemesterOffDayPreference(semester_number=2, off_days=2),
        ],
        "working_weekdays": [
            Weekday.MONDAY,
            Weekday.TUESDAY,
            Weekday.WEDNESDAY,
        ],
        "catalog_scope_revisions": [
            AllocationScopeRevision(
                scope_key="department:1",
                revision=2,
                fencing_token=3,
            )
        ],
    }
    values.update(overrides)
    return ConfirmedAllocationSnapshot.build_for_rows(rows=rows, **values)


def _make_confirmed_row_data(
    *,
    row_id: UUID | None = None,
    department_id: PydanticObjectId | None = None,
    academic_term_id: PydanticObjectId | None = None,
    raw_extracted_values: dict[str, object] | None = None,
    **updates: object,
) -> ConfirmedAllocationRowData:
    values: dict[str, object] = {
        "import_id": PydanticObjectId(),
        "draft_revision_id": PydanticObjectId(),
        "row_id": row_id or UUID("f63f989b-9d98-42fa-84d2-8b2f6d2d3e51"),
        "raw_extracted_values": raw_extracted_values or {"credit": "4(2+2)"},
        "department_id": department_id,
        "academic_term_id": academic_term_id,
        "semester_number": 1,
        "course_code": "CS101",
        "course_name": "Algorithms",
        "credit_notation": "4(2+2)",
        "course_credit_hours": "4",
        "component_code": "THEORY",
        "component_type": AllocationComponentType.THEORY,
        "component_credit_hours": "2",
        "weekly_meetings": 2,
        "duration_minutes": 60,
        "fixed_weekday": Weekday.MONDAY,
        "fixed_start_minute": 540,
        "fixed_end_minute": 600,
    }
    values.update(updates)
    row = AllocationDraftRow(**values)
    return ConfirmedAllocationRowData.from_draft_row(row)


def test_allocation_models_register_unique_collections_and_indexes() -> None:
    expected = {
        AllocationDraftRevision: (
            "allocation_draft_revisions",
            "uq_allocation_draft_import_revision",
            [("import_id", 1), ("revision", 1)],
        ),
        AllocationDraftRow: (
            "allocation_draft_rows",
            "uq_allocation_draft_revision_row",
            [("draft_revision_id", 1), ("row_id", 1)],
        ),
        ConfirmedAllocationRow: (
            "confirmed_allocation_rows",
            "uq_allocation_snapshot_row",
            [("snapshot_id", 1), ("data.row_id", 1)],
        ),
        ConfirmedAllocationSnapshot: (
            "confirmed_allocation_snapshots",
            "uq_allocation_snapshot_import_revision",
            [("import_id", 1), ("snapshot_revision", 1)],
        ),
    }

    for model, (collection_name, index_name, expected_key) in expected.items():
        assert model.Settings.name == collection_name
        matching = [
            index.document
            for index in model.Settings.indexes
            if index.document.get("name") == index_name
        ]
        assert len(matching) == 1
        assert matching[0]["unique"] is True
        assert list(matching[0]["key"].items()) == expected_key


def test_draft_revision_validates_hash_revision_and_utc_timestamp() -> None:
    import_id = PydanticObjectId()
    revision = AllocationDraftRevision(
        import_id=import_id,
        revision=1,
        status=AllocationDraftRevisionStatus.VALIDATED,
        row_count=2,
        content_sha256="b" * 64,
        created_at=datetime(
            2026,
            1,
            1,
            5,
            30,
            tzinfo=timezone(timedelta(hours=5, minutes=30)),
        ),
    )

    assert revision.import_id == import_id
    assert revision.created_at.isoformat() == "2026-01-01T00:00:00+00:00"

    with pytest.raises(ValidationError):
        AllocationDraftRevision(
            import_id=import_id,
            revision=0,
            row_count=0,
            content_sha256="invalid",
        )

    with pytest.raises(ValidationError):
        AllocationDraftRevision(
            import_id=import_id,
            revision=1,
            row_count=0,
            content_sha256="b" * 64,
            created_at=datetime(2026, 1, 1),
        )


def test_draft_row_carries_component_room_pins_and_canonical_references() -> None:
    row = AllocationDraftRow(
        import_id=PydanticObjectId(),
        draft_revision_id=PydanticObjectId(),
        source_sheet="Semester 1",
        source_row=8,
        raw_extracted_values={"credit": "4(2+2)"},
        semester_number=1,
        course_code="CS101",
        credit_notation="4(2+2)",
        course_credit_hours="4",
        component_code="LAB",
        component_type=AllocationComponentType.LAB,
        component_credit_hours="2",
        weekly_meetings=1,
        specific_room_id=PydanticObjectId(),
        general_room_ids=[PydanticObjectId()],
        fixed_weekday=Weekday.TUESDAY,
        fixed_start_minute=600,
        fixed_end_minute=720,
        entity_mappings=[
            AllocationEntityMapping(
                entity_type=ExternalEntityType.COURSE,
                source_identifier="CS101",
                canonical_id=PydanticObjectId(),
            )
        ],
        validation_issues=[
            AllocationValidationIssue(
                code="review",
                severity="warning",
                message="Verify the extracted component.",
                field_path="component_code",
            )
        ],
    )

    assert isinstance(row.row_id, UUID)
    assert row.credit_notation == "4(2+2)"
    assert row.duration_minutes is None
    assert row.specific_room_id not in row.general_room_ids
    row.semester_number = 2
    assert row.semester_number == 2


def test_draft_row_copy_preserves_identity_across_revisions() -> None:
    import_id = PydanticObjectId()
    revision_id = PydanticObjectId()
    row = AllocationDraftRow(
        import_id=import_id,
        draft_revision_id=PydanticObjectId(),
        row_id=UUID("17a6aeb3-3203-43c6-bc03-9ca13e8c9692"),
        source_record_id=UUID("9d378f30-7adf-44f2-840a-88d752e97bf8"),
        course_code="CS101",
    )

    revised = row.copy_to_revision(
        draft_revision_id=revision_id,
        updates={"course_code": "CS102"},
    )

    assert revised.import_id == import_id
    assert revised.draft_revision_id == revision_id
    assert revised.row_id == row.row_id
    assert revised.source_record_id == row.source_record_id
    assert revised.course_code == "CS102"

    with pytest.raises(ValueError, match="preserve its import and row identity"):
        row.copy_to_revision(
            draft_revision_id=revision_id,
            updates={"row_id": UUID("ea1043c2-0650-41fb-b7f3-0a6fbf3b4ea8")},
        )


def test_confirmed_row_data_has_no_mutable_raw_value_containers() -> None:
    data = _make_confirmed_row_data(
        raw_extracted_values={"nested": {"items": ["one", "two"]}}
    )

    assert data.raw_extracted_values_json == (
        '{"nested":{"items":["one","two"]}}'
    )
    with pytest.raises(ValidationError, match="frozen"):
        data.course_code = "CHANGED"
    with pytest.raises(ValidationError, match="frozen"):
        data.room_requirements.minimum_capacity = 10


@pytest.mark.parametrize(
    ("fixed_start_minute", "fixed_end_minute"),
    [(600, None), (720, 600)],
)
def test_draft_row_rejects_incomplete_or_reversed_fixed_times(
    fixed_start_minute: int,
    fixed_end_minute: int | None,
) -> None:
    with pytest.raises(ValidationError):
        AllocationDraftRow(
            import_id=PydanticObjectId(),
            draft_revision_id=PydanticObjectId(),
            fixed_start_minute=fixed_start_minute,
            fixed_end_minute=fixed_end_minute,
        )


def test_draft_row_rejects_malformed_object_id_references() -> None:
    with pytest.raises(ValidationError):
        AllocationDraftRow(
            import_id="not-an-object-id",
            draft_revision_id=PydanticObjectId(),
        )


def test_snapshot_validates_independent_off_days_and_immutable_values() -> None:
    snapshot = _make_snapshot()

    assert [item.off_days for item in snapshot.semester_off_day_preferences] == [
        1,
        2,
    ]
    assert not hasattr(snapshot.semester_off_day_preferences[0], "weekdays")
    snapshot.snapshot_revision = 2
    assert snapshot.snapshot_revision == 2
    with pytest.raises(ValidationError, match="frozen"):
        snapshot.semester_off_day_preferences[0].off_days = 0
    with pytest.raises(AttributeError):
        snapshot.semester_off_day_preferences.append(
            SemesterOffDayPreference(semester_number=3, off_days=0)
        )
    with pytest.raises(ValidationError, match="frozen"):
        snapshot.confirmed_by.actor_id = "changed"

    with pytest.raises(ValidationError, match="off-day count"):
        _make_snapshot(
            semester_off_day_preferences=[
                SemesterOffDayPreference(semester_number=1, off_days=4)
            ]
        )

    with pytest.raises(ValidationError, match="exactly one"):
        _make_snapshot(
            semester_off_day_preferences=[
                SemesterOffDayPreference(semester_number=1, off_days=0),
                SemesterOffDayPreference(semester_number=1, off_days=1),
            ]
        )

    with pytest.raises(ValidationError, match="duplicates"):
        _make_snapshot(
            working_weekdays=[Weekday.MONDAY, Weekday.MONDAY]
        )


def test_confirmed_hash_is_canonical_and_detects_content_changes() -> None:
    import_id = PydanticObjectId()
    revision_id = PydanticObjectId()
    department_id = PydanticObjectId()
    term_id = PydanticObjectId()
    first_id = UUID("f63f989b-9d98-42fa-84d2-8b2f6d2d3e51")
    second_id = UUID("de207646-7058-45b7-965f-4a0f4e48d54d")
    first_source_id = UUID("5f32ec66-6cac-4e8c-ae73-04b4ab3f3cfe")

    first = _make_confirmed_row_data(
        row_id=first_id,
        department_id=department_id,
        academic_term_id=term_id,
        source_record_id=first_source_id,
        raw_extracted_values={"course": "CS101", "credit": "4(2+2)"},
    )
    second = _make_confirmed_row_data(
        row_id=second_id,
        department_id=department_id,
        academic_term_id=term_id,
        raw_extracted_values={"credit": "3(2+1)", "course": "CS102"},
        course_code="CS102",
    )
    reversed_first = _make_confirmed_row_data(
        row_id=first_id,
        department_id=department_id,
        academic_term_id=term_id,
        source_record_id=first_source_id,
        raw_extracted_values={"credit": "4(2+2)", "course": "CS101"},
    )
    changed = _make_confirmed_row_data(
        row_id=first_id,
        department_id=department_id,
        academic_term_id=term_id,
        source_record_id=first_source_id,
        raw_extracted_values={"course": "CS101", "credit": "4(2+2)"},
        course_code="CS999",
    )

    common = {
        "import_id": import_id,
        "draft_revision_id": revision_id,
        "department_id": department_id,
        "academic_term_id": term_id,
    }
    original = _make_snapshot(rows=(first, second), **common)
    reordered = _make_snapshot(rows=(second, reversed_first), **common)
    changed_snapshot = _make_snapshot(rows=(changed,), **common)

    assert first.raw_extracted_values_json == reversed_first.raw_extracted_values_json
    assert original.content_sha256 == reordered.content_sha256
    assert verify_confirmed_allocation_content(original, [first, second])
    assert not verify_confirmed_allocation_content(original, [changed, second])
    assert not verify_confirmed_allocation_content(
        original.model_copy(update={"content_sha256": "0" * 64}),
        [first, second],
    )
    assert changed_snapshot.content_sha256 != _make_snapshot(
        rows=(first,), **common
    ).content_sha256
    assert compute_confirmed_allocation_content_sha256(
        original, [second, first]
    ) == original.content_sha256


def test_confirmed_row_documents_reconstruct_and_verify_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _make_confirmed_row_data()
    snapshot = _make_snapshot(rows=(data,))
    snapshot.id = PydanticObjectId()
    row = ConfirmedAllocationRow(snapshot_id=snapshot.id, data=data)
    assert not verify_confirmed_allocation_content(
        snapshot,
        [ConfirmedAllocationRow(snapshot_id=PydanticObjectId(), data=data)],
    )

    class FakeCursor:
        def __init__(self, rows) -> None:
            self.rows = rows

        async def to_list(self, length=None):
            return self.rows

    class FakeCollection:
        def __init__(self, rows) -> None:
            self.rows = rows

        def find(self, query, **_kwargs):
            return FakeCursor(
                [item for item in self.rows if item.snapshot_id == query["snapshot_id"]]
            )

    monkeypatch.setattr(
        ConfirmedAllocationRow,
        "get_pymongo_collection",
        classmethod(lambda _cls: FakeCollection([row])),
    )
    asyncio.run(validate_confirmed_allocation_snapshot_rows(snapshot))

    altered_data = ConfirmedAllocationRowData.model_validate(
        {**data.model_dump(), "course_code": "CHANGED"}
    )
    altered = ConfirmedAllocationRow(snapshot_id=snapshot.id, data=altered_data)
    monkeypatch.setattr(
        ConfirmedAllocationRow,
        "get_pymongo_collection",
        classmethod(lambda _cls: FakeCollection([altered])),
    )
    with pytest.raises(InvalidDocumentRelationshipError, match="content hash"):
        asyncio.run(validate_confirmed_allocation_snapshot_rows(snapshot))


def test_allocation_row_checks_catalog_ownership_relationships(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    program_id = PydanticObjectId()
    section_id = PydanticObjectId()
    term_id = PydanticObjectId()
    row = AllocationDraftRow(
        import_id=PydanticObjectId(),
        draft_revision_id=PydanticObjectId(),
        program_id=program_id,
        section_id=section_id,
        academic_term_id=term_id,
        semester_number=2,
    )

    class FakeCollection:
        def __init__(self, record) -> None:
            self.record = record

        async def find_one(self, query, *_args, **_kwargs):
            return self.record if query["_id"] == self.record["_id"] else None

    monkeypatch.setattr(
        Program,
        "get_pymongo_collection",
        classmethod(
            lambda _cls: FakeCollection(
                {"_id": program_id, "department_id": PydanticObjectId()}
            )
        ),
    )
    monkeypatch.setattr(
        AllocationDraftRevision,
        "get_pymongo_collection",
        classmethod(
            lambda _cls: FakeCollection(
                {"_id": row.draft_revision_id, "import_id": row.import_id}
            )
        ),
    )
    monkeypatch.setattr(
        Section,
        "get_pymongo_collection",
        classmethod(
            lambda _cls: FakeCollection(
                {
                    "_id": section_id,
                    "program_id": PydanticObjectId(),
                    "academic_term_id": term_id,
                    "semester_number": 2,
                }
            )
        ),
    )

    with pytest.raises(
        InvalidDocumentRelationshipError,
        match="section must belong to its program",
    ):
        asyncio.run(validate_document_relationships(row))


def test_confirmed_row_must_match_snapshot_department_and_term(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = _make_snapshot()
    wrong_department_id = PydanticObjectId()
    row = ConfirmedAllocationRow(
        snapshot_id=PydanticObjectId(),
        data=_make_confirmed_row_data(
            department_id=wrong_department_id,
            academic_term_id=snapshot.academic_term_id,
        ),
    )

    class FakeCollection:
        async def find_one(self, query, *_args, **_kwargs):
            if query["_id"] == row.snapshot_id:
                return {
                    "_id": row.snapshot_id,
                    "department_id": snapshot.department_id,
                    "academic_term_id": snapshot.academic_term_id,
                }
            return None

    monkeypatch.setattr(
        ConfirmedAllocationSnapshot,
        "get_pymongo_collection",
        classmethod(lambda _cls: FakeCollection()),
    )
    with pytest.raises(
        InvalidDocumentRelationshipError,
        match="department must match its snapshot",
    ):
        asyncio.run(validate_document_relationships(row))


@pytest.mark.parametrize("operation", ["update", "replace", "delete"])
def test_confirmed_allocation_persistence_is_append_only(operation: str) -> None:
    snapshot = _make_snapshot()
    row = ConfirmedAllocationRow(
        snapshot_id=PydanticObjectId(),
        data=_make_confirmed_row_data(),
    )

    validate_allocation_persistence_operation(snapshot, "insert")
    validate_allocation_persistence_operation(row, "insert")
    with pytest.raises(ConfirmedAllocationMutationError, match="only be inserted"):
        validate_allocation_persistence_operation(snapshot, operation)
    with pytest.raises(ConfirmedAllocationMutationError, match="only be inserted"):
        validate_allocation_persistence_operation(row, operation)


def test_beanie_insert_assigns_ids_for_allocation_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inserted_ids = iter(PydanticObjectId() for _ in range(3))

    class FakeCollection:
        async def insert_one(self, *_args, **_kwargs):
            return SimpleNamespace(inserted_id=next(inserted_ids))

    collection = FakeCollection()
    settings = SimpleNamespace(
        use_revision=False,
        keep_nulls=False,
        validate_on_save=False,
        use_state_management=False,
    )
    monkeypatch.setattr(
        beanie_documents,
        "get_dict",
        lambda *_args, **_kwargs: {},
    )

    data = _make_confirmed_row_data()
    snapshot = _make_snapshot(rows=(data,))
    documents = [
        AllocationDraftRow(
            import_id=PydanticObjectId(),
            draft_revision_id=PydanticObjectId(),
        ),
        snapshot,
        ConfirmedAllocationRow(
            snapshot_id=PydanticObjectId(),
            data=data,
        ),
    ]
    for document in documents:
        model = type(document)
        monkeypatch.setattr(
            model,
            "get_settings",
            classmethod(lambda _cls: settings),
        )
        monkeypatch.setattr(
            model,
            "get_pymongo_collection",
            classmethod(lambda _cls: collection),
        )

    async def insert_documents() -> None:
        for document in documents:
            await document.insert()

    asyncio.run(insert_documents())
    assert all(document.id is not None for document in documents)


def test_confirmed_snapshot_requires_aware_confirmation_time() -> None:
    offset = datetime(
        2026,
        1,
        1,
        5,
        30,
        tzinfo=timezone(timedelta(hours=5, minutes=30)),
    )
    snapshot = _make_snapshot(confirmed_at=offset)
    assert snapshot.confirmed_at.isoformat() == "2026-01-01T00:00:00+00:00"

    with pytest.raises(ValidationError, match="timezone"):
        _make_snapshot(confirmed_at=datetime(2026, 1, 1))


def test_import_format_addition_preserves_existing_values() -> None:
    assert ImportFormat.CSV.value == "csv"
    assert ImportFormat.XLSX.value == "xlsx"
    assert ImportFormat.XLS.value == "xls"
    assert ImportFormat.PDF.value == "pdf"
    assert ImportFormat.DOCX.value == "docx"


def test_allocation_row_validates_embedded_entity_mapping_references(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import_id = PydanticObjectId()
    revision_id = PydanticObjectId()
    department_id = PydanticObjectId()
    row = AllocationDraftRow(
        import_id=import_id,
        draft_revision_id=revision_id,
        entity_mappings=[
            AllocationEntityMapping(
                entity_type=ExternalEntityType.DEPARTMENT,
                source_identifier="SCI",
                canonical_id=department_id,
            )
        ],
    )

    records = {
        TimetableImport: {import_id: {"_id": import_id}},
        AllocationDraftRevision: {
            revision_id: {"_id": revision_id, "import_id": import_id}
        },
        Department: {},
    }

    class FakeCursor:
        def __init__(self, rows: dict[PydanticObjectId, dict[str, object]], query):
            identifiers = query["_id"]["$in"]
            self.rows = [
                rows[item] for item in identifiers if item in rows
            ]

        async def to_list(self, length=None):
            return self.rows

    class FakeCollection:
        def __init__(self, rows: dict[PydanticObjectId, dict[str, object]]) -> None:
            self.rows = rows

        def find(self, query, *_args, **_kwargs):
            return FakeCursor(self.rows, query)

        async def find_one(self, query, *_args, **_kwargs):
            return self.rows.get(query["_id"])

    for model, model_records in records.items():
        monkeypatch.setattr(
            model,
            "get_pymongo_collection",
            classmethod(
                lambda _cls, model_records=model_records: FakeCollection(
                    model_records
                )
            ),
        )

    with pytest.raises(MissingDocumentReferenceError, match="departments"):
        asyncio.run(validate_document_references(row))


def test_snapshot_reference_must_match_import_and_row_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import_id = PydanticObjectId()
    revision_id = PydanticObjectId()
    snapshot = _make_snapshot(import_id=import_id, draft_revision_id=revision_id)

    records = {
        TimetableImport: {import_id: {"_id": import_id}},
        AllocationDraftRevision: {
            revision_id: {
                "_id": revision_id,
                "import_id": import_id,
                "row_count": 2,
            }
        },
        Department: {
            snapshot.department_id: {"_id": snapshot.department_id}
        },
        AcademicTerm: {
            snapshot.academic_term_id: {"_id": snapshot.academic_term_id}
        },
    }

    class FakeCursor:
        def __init__(self, rows: dict[PydanticObjectId, dict[str, object]], query):
            identifiers = query["_id"]["$in"]
            self.rows = [
                rows[item] for item in identifiers if item in rows
            ]

        async def to_list(self, length=None):
            return self.rows

    class FakeCollection:
        def __init__(self, rows: dict[PydanticObjectId, dict[str, object]]) -> None:
            self.rows = rows

        def find(self, query, *_args, **_kwargs):
            return FakeCursor(self.rows, query)

        async def find_one(self, query, *_args, **_kwargs):
            return self.rows.get(query["_id"])

    for model, model_records in records.items():
        monkeypatch.setattr(
            model,
            "get_pymongo_collection",
            classmethod(
                lambda _cls, model_records=model_records: FakeCollection(
                    model_records
                )
            ),
        )

    with pytest.raises(
        InvalidDocumentRelationshipError,
        match="row_count must match",
    ):
        asyncio.run(validate_document_references(snapshot))

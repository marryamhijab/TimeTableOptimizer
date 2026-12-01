import asyncio
import io
import types

import pytest
from beanie import PydanticObjectId
from fastapi import FastAPI, Request, UploadFile
from httpx import ASGITransport, AsyncClient

from app.api.routes.allocation_imports import router
from app.core.exceptions import (
    AllocationImportServiceError,
    register_exception_handlers,
)
from app.core.middleware import AllocationUploadSizeLimitMiddleware
from app.models.imports import (
    AllocationMatchMethod,
    AllocationMatchStatus,
    AllocationDraftRevision,
    AllocationDraftRow,
    AllocationImportSourceRow,
    AllocationSourceRole,
    TimetableImport,
    compute_allocation_draft_content_sha256,
    compute_allocation_source_content_sha256,
)
from app.schemas.allocation_import import (
    AllocationDraftRowCreateRequest,
    AllocationDraftRowFields,
    AllocationDraftRowPatchRequest,
)
from app.services.allocation_import.service import AllocationImportService


class FakeCursor:
    def __init__(self, documents):
        self.documents = list(documents)

    def sort(self, fields, *_args, **_kwargs):
        for field, direction in reversed(fields):
            self.documents.sort(
                key=lambda item: (item.get(field) is None, item.get(field)),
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
    def __init__(self):
        self.documents = []

    async def find_one(self, query, sort=None, **_kwargs):
        found = [doc for doc in self.documents if self._matches(doc, query)]
        if sort:
            for field, direction in reversed(sort):
                found.sort(
                    key=lambda item: (item.get(field) is None, item.get(field)),
                    reverse=direction < 0,
                )
        return found[0] if found else None

    def find(self, query, **_kwargs):
        return FakeCursor(
            doc for doc in self.documents if self._matches(doc, query)
        )

    async def count_documents(self, query):
        return sum(self._matches(doc, query) for doc in self.documents)

    async def update_one(self, query, update, **_kwargs):
        for document in self.documents:
            if self._matches(document, query):
                document.update(update.get("$set", {}))
                return types.SimpleNamespace(matched_count=1)
        return types.SimpleNamespace(matched_count=0)

    def add(self, document):
        values = document.model_dump(
            mode="python",
            by_alias=True,
            exclude_none=True,
        )
        self.documents.append(values)

    @staticmethod
    def _matches(document, query):
        def field_exists(field_path):
            current = document
            for part in field_path.split("."):
                if isinstance(current, dict):
                    if part not in current:
                        return False
                    current = current[part]
                elif isinstance(current, (list, tuple)):
                    if not part.isdigit():
                        return False
                    index = int(part)
                    if index >= len(current):
                        return False
                    current = current[index]
                else:
                    return False
            return True

        for key, value in query.items():
            if key == "$or":
                if not any(
                    FakeCollection._matches(document, condition)
                    for condition in value
                ):
                    return False
                continue
            if isinstance(value, dict):
                if "$in" in value and document.get(key) not in value["$in"]:
                    return False
                if "$exists" in value:
                    exists = field_exists(key)
                    if exists != value["$exists"]:
                        return False
                continue
            if document.get(key) != value:
                return False
        return True


def test_fake_collection_exists_matches_field_presence():
    cases = (
        ({"values": [1]}, "values", True),
        ({"values": []}, "values", True),
        ({"values": ()}, "values", True),
        ({"value": None}, "value", True),
        ({}, "value", False),
        ({"matching_errors": [{"code": "invalid"}]}, "matching_errors.0", True),
        ({"matching_errors": []}, "matching_errors.0", False),
        (
            {"details": {"matching_errors": [{"code": "invalid"}]}},
            "details.matching_errors.0.code",
            True,
        ),
        (
            {"details": {"matching_errors": [{"code": None}]}},
            "details.matching_errors.0.code",
            True,
        ),
        ({}, "details.matching_errors.0", False),
    )

    for document, field_path, exists in cases:
        assert FakeCollection._matches(
            document,
            {field_path: {"$exists": exists}},
        ) is True
        assert FakeCollection._matches(
            document,
            {field_path: {"$exists": not exists}},
        ) is False


class FakeTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False


class FakeSession:
    async def start_transaction(self):
        return FakeTransaction()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False


class FakeClient:
    def start_session(self):
        return FakeSession()


class FakeDatabaseManager:
    client = FakeClient()


@pytest.fixture
def workflow(monkeypatch, tmp_path):
    imports = FakeCollection()
    revisions = FakeCollection()
    rows = FakeCollection()
    source_rows = FakeCollection()

    monkeypatch.setattr(
        TimetableImport,
        "get_pymongo_collection",
        classmethod(lambda _cls: imports),
    )
    monkeypatch.setattr(
        AllocationDraftRevision,
        "get_pymongo_collection",
        classmethod(lambda _cls: revisions),
    )
    monkeypatch.setattr(
        AllocationDraftRow,
        "get_pymongo_collection",
        classmethod(lambda _cls: rows),
    )
    monkeypatch.setattr(
        AllocationImportSourceRow,
        "get_pymongo_collection",
        classmethod(lambda _cls: source_rows),
    )

    async def insert_import(document, **_kwargs):
        imports.add(document)
        return document

    async def insert_revision(document, **_kwargs):
        revisions.add(document)
        return document

    async def insert_rows(_cls, documents, **_kwargs):
        for document in documents:
            rows.add(document)

    async def insert_source_rows(_cls, documents, **_kwargs):
        for document in documents:
            source_rows.add(document)

    async def skip_reference_validation(*_args, **_kwargs):
        return None

    monkeypatch.setattr(TimetableImport, "insert", insert_import)
    monkeypatch.setattr(AllocationDraftRevision, "insert", insert_revision)
    monkeypatch.setattr(
        AllocationDraftRow,
        "insert_many",
        classmethod(insert_rows),
    )
    monkeypatch.setattr(
        AllocationImportSourceRow,
        "insert_many",
        classmethod(insert_source_rows),
    )
    monkeypatch.setattr(
        "app.services.allocation_import.service.validate_document_references",
        skip_reference_validation,
    )

    service = AllocationImportService(
        FakeDatabaseManager(),
        tmp_path,
        max_upload_bytes=100_000,
    )
    return service, imports, revisions, rows, source_rows


def _upload(filename="allocations.csv"):
    content = (
        "Semester,Course Name,Course Code,Teacher,Credits\n"
        "1,Programming,CS101,Dr X,3(2+1)\n"
    )
    return UploadFile(filename=filename, file=io.BytesIO(content.encode()))


def _hall_upload(filename="halls.csv"):
    content = (
        "Course Code,Subject Name,Hall\n"
        "CS101,Programming,Main Hall\n"
    )
    return UploadFile(filename=filename, file=io.BytesIO(content.encode()))


def _csv_upload(filename, content):
    return UploadFile(filename=filename, file=io.BytesIO(content.encode()))


def test_upload_preview_and_summary_preserve_safe_metadata(workflow):
    async def run():
        service, imports, revisions, rows, source_rows = workflow
        department_id = PydanticObjectId()
        term_id = PydanticObjectId()

        result = await service.upload(
            _upload(),
            _hall_upload(),
            department_id=department_id,
            academic_term_id=term_id,
        )
        preview = await service.get_preview(result.id, page=1, page_size=20)
        summary = await service.get_summary(result.id)

        assert result.status == "validated"
        assert result.current_revision == 1
        assert result.file_size_bytes > 0
        assert not hasattr(result, "storage_uri")
        assert len(preview.items) == 2
        assert len({item.component_type for item in preview.items}) == 2
        assert len({item.source_record_id for item in preview.items}) == 1
        assert all(
            item.source_role == AllocationSourceRole.DEPARTMENT
            and item.source_filename == "allocations.csv"
            for item in preview.items
        )
        assert all(
            item.matching_status == AllocationMatchStatus.MATCHED_BY_COURSE_CODE
            and item.matching_method == AllocationMatchMethod.COURSE_CODE
            and item.assigned_hall_label == "Main Hall"
            for item in preview.items
        )
        assert preview.items[0].department_id == department_id
        assert preview.items[0].academic_term_id == term_id
        assert summary.semesters[0].semester_number == 1
        assert summary.semesters[0].row_count == 2
        assert len(imports.documents) == 1
        stored_import = TimetableImport.model_validate(imports.documents[0])
        assert {
            source.source_role for source in stored_import.source_files
        } == {AllocationSourceRole.DEPARTMENT, AllocationSourceRole.HALL}
        assert stored_import.source_format == "csv"
        assert stored_import.original_filename == "allocations.csv"
        assert all(source.file_size_bytes > 0 for source in stored_import.source_files)
        assert all(len(source.content_sha256) == 64 for source in stored_import.source_files)
        assert all(
            service.storage.resolve(source.storage_key).is_file()
            for source in stored_import.source_files
        )
        assert len(rows.documents) == 2
        assert all(row["import_id"] == result.id for row in rows.documents)
        assert all(
            row["source_role"] == AllocationSourceRole.DEPARTMENT
            and row["source_filename"] == "allocations.csv"
            for row in rows.documents
        )
        assert len(
            {row["source_record_id"] for row in rows.documents}
        ) == 1
        assert all(
            row["matching_status"] == AllocationMatchStatus.MATCHED_BY_COURSE_CODE
            and row["matching_method"] == AllocationMatchMethod.COURSE_CODE
            and row["assigned_hall_label"] == "Main Hall"
            for row in rows.documents
        )
        assert len(source_rows.documents) == 1
        hall_source = AllocationImportSourceRow.model_validate(
            source_rows.documents[0]
        )
        assert hall_source.import_id == result.id
        assert hall_source.source_role == AllocationSourceRole.HALL
        assert hall_source.source_filename == "halls.csv"
        assert hall_source.source_row == 2
        assert hall_source.raw_extracted_values["Hall"] == "Main Hall"
        assert hall_source.related_department_source_record_ids

        revision = AllocationDraftRevision.model_validate(revisions.documents[0])
        persisted_rows = [
            AllocationDraftRow.model_validate(row) for row in rows.documents
        ]
        assert revision.content_sha256 == compute_allocation_draft_content_sha256(
            persisted_rows,
            source_content_sha256=compute_allocation_source_content_sha256(
                stored_import.source_files
            ),
        )

    asyncio.run(run())


def test_upload_preserves_unassigned_department_and_unmatched_hall_records(workflow):
    async def run():
        service, _imports, _revisions, rows, source_rows = workflow
        imported = await service.upload(
            _csv_upload(
                "department.csv",
                "Course Name,Course Code,Teacher,Credits\n"
                "Math,M101,Dr X,3\n"
                "Physics,P101,Dr Y,3\n",
            ),
            _csv_upload(
                "halls.csv",
                "Course Name,Course Code,Hall\n"
                "Math,M101,Room A\n"
                "Algebra,A101,Room Z\n",
            ),
            department_id=PydanticObjectId(),
            academic_term_id=PydanticObjectId(),
        )

        assert imported.row_counts["department_rows"] == 2
        assert imported.row_counts["hall_rows"] == 2
        department_rows = [
            AllocationDraftRow.model_validate(item) for item in rows.documents
        ]
        physics = next(row for row in department_rows if row.course_code == "P101")
        math = next(row for row in department_rows if row.course_code == "M101")
        assert physics.matching_status == AllocationMatchStatus.UNASSIGNED
        assert physics.assigned_hall_label is None
        assert math.matching_status == AllocationMatchStatus.MATCHED_BY_COURSE_CODE
        preview = await service.get_preview(imported.id, page=1, page_size=20)
        assert len(preview.items) == 2
        assert any(
            row.course_code == "P101"
            and row.matching_status == AllocationMatchStatus.UNASSIGNED
            for row in preview.items
        )
        assert len(source_rows.documents) == 2
        unmatched_hall = next(
            AllocationImportSourceRow.model_validate(item)
            for item in source_rows.documents
            if item["normalized_values"]["course_code"] == "A101"
        )
        assert unmatched_hall.import_id == imported.id
        assert unmatched_hall.matching_status == AllocationMatchStatus.MATCH_ERROR
        assert unmatched_hall.matching_errors
        unmatched_response = await service.get_unmatched_hall_records(
            imported.id,
            page=1,
            page_size=10,
        )
        assert unmatched_response.total == 1
        assert len(unmatched_response.items) == 1
        unmatched_item = unmatched_response.items[0]
        assert unmatched_item.source_role == AllocationSourceRole.HALL
        assert unmatched_item.source_filename == "halls.csv"
        assert unmatched_item.source_record_id == unmatched_hall.source_record_id
        assert unmatched_item.source_sheet == unmatched_hall.source_sheet
        assert unmatched_item.source_row == unmatched_hall.source_row
        assert unmatched_item.raw_extracted_values == unmatched_hall.raw_extracted_values
        assert (
            unmatched_item.normalized_values["course_code"]
            == unmatched_hall.normalized_values["course_code"]
        )
        assert (
            unmatched_item.normalized_values["department_id"]
            == str(unmatched_hall.normalized_values["department_id"])
        )
        assert unmatched_item.matching_errors == unmatched_hall.matching_errors
        assert (
            unmatched_item.related_department_source_record_ids
            == unmatched_hall.related_department_source_record_ids
        )

    asyncio.run(run())


def test_upload_persists_name_fallback_status_and_warning(workflow):
    async def run():
        service, _imports, _revisions, rows, source_rows = workflow
        imported = await service.upload(
            _csv_upload(
                "department.csv",
                "Course Name,Teacher,Credits,Room\n"
                "Math,Dr X,3,Department Room\n",
            ),
            _csv_upload(
                "halls.csv",
                "Course Code,Subject Name,Hall\nM101,Math,Room A\n",
            ),
            department_id=PydanticObjectId(),
            academic_term_id=PydanticObjectId(),
        )

        assert imported.current_revision == 1
        preview = await service.get_preview(imported.id, page=1, page_size=10)
        department_row = AllocationDraftRow.model_validate(rows.documents[0])
        hall_row = AllocationImportSourceRow.model_validate(
            source_rows.documents[0]
        )
        for row in (department_row, hall_row):
            assert row.matching_status == AllocationMatchStatus.MATCHED_BY_SUBJECT_NAME
            assert row.matching_method == AllocationMatchMethod.SUBJECT_NAME
            assert any(
                issue.code == "subject_name_fallback"
                for issue in row.matching_warnings
            )
        preview_row = preview.items[0]
        assert preview_row.source_role == AllocationSourceRole.DEPARTMENT
        assert preview_row.source_filename == "department.csv"
        assert (
            preview_row.matching_status
            == AllocationMatchStatus.MATCHED_BY_SUBJECT_NAME
        )
        assert preview_row.matching_method == AllocationMatchMethod.SUBJECT_NAME
        assert preview_row.assigned_hall_label == "Room A"
        assert preview_row.room_label == "Room A"
        assert preview_row.raw_extracted_values["Room"] == "Department Room"
        assert preview_row.matching_warnings
        assert preview_row.matching_errors == ()

    asyncio.run(run())


def test_department_only_upload_preserves_all_subjects_and_empty_room_numbers(
    workflow,
):
    async def run():
        service, imports, revisions, rows, source_rows = workflow
        imported = await service.upload(
            _csv_upload(
                "department.csv",
                "Semester,Course Name,Course Code,Teacher,Credits\n"
                "1,Math,M101,Dr X,3\n"
                "1,Physics,P101,Dr Y,3\n",
            ),
            department_id=PydanticObjectId(),
            academic_term_id=PydanticObjectId(),
        )

        preview = await service.get_preview(imported.id, page=1, page_size=20)
        stored_import = TimetableImport.model_validate(imports.documents[0])

        assert imported.current_revision == 1
        assert imported.row_counts["department_rows"] == 2
        assert imported.row_counts["hall_rows"] == 0
        assert preview.total == 2
        assert {row.course_code for row in preview.items} == {"M101", "P101"}
        assert all(
            row.matching_status == AllocationMatchStatus.UNASSIGNED
            and row.matching_errors == ()
            and row.assigned_hall_label is None
            and row.room_label is None
            for row in preview.items
        )
        assert len(rows.documents) == 2
        assert source_rows.documents == []
        assert len(stored_import.source_files) == 1
        assert stored_import.source_files[0].source_role == AllocationSourceRole.DEPARTMENT
        assert stored_import.content_sha256 == compute_allocation_source_content_sha256(
            stored_import.source_files
        )
        assert len(revisions.documents) == 1

    asyncio.run(run())


def test_department_only_multipart_upload_succeeds(workflow):
    async def run():
        service, *_ = workflow
        app = FastAPI()
        app.include_router(router, prefix="/api/v1")
        app.state.allocation_import_service = service
        register_exception_handlers(app)
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            response = await client.post(
                "/api/v1/allocation-imports",
                data={
                    "department_id": str(PydanticObjectId()),
                    "academic_term_id": str(PydanticObjectId()),
                },
                files={
                    "department_file": (
                        "department.csv",
                        b"Semester,Course Name,Course Code,Teacher,Credits\n"
                        b"1,Math,M101,Dr X,3\n",
                        "text/csv",
                    )
                },
            )

        assert response.status_code == 201
        assert response.json()["current_revision"] == 1

    asyncio.run(run())


def test_preview_exposes_matching_errors_and_hall_lineage(workflow):
    async def run():
        service, _imports, _revisions, _rows, _source_rows = workflow
        imported = await service.upload(
            _csv_upload(
                "department.csv",
                "Course Name,Course Code,Teacher,Credits\n"
                "Math,M101,Dr X,3\n",
            ),
            _csv_upload(
                "halls.csv",
                "Course Code,Subject Name,Hall\n"
                "X999,Math,Room X\n",
            ),
            department_id=PydanticObjectId(),
            academic_term_id=PydanticObjectId(),
        )

        preview = await service.get_preview(imported.id, page=1, page_size=10)
        assert preview.items
        assert all(
            row.matching_status == AllocationMatchStatus.MATCH_ERROR
            and row.matching_errors
            for row in preview.items
        )
        unmatched = await service.get_unmatched_hall_records(
            imported.id,
            page=1,
            page_size=10,
        )
        assert unmatched.total == 1
        assert unmatched.items[0].source_filename == "halls.csv"
        assert unmatched.items[0].matching_errors
        assert unmatched.items[0].related_department_source_record_ids

    asyncio.run(run())


def test_preview_supports_legacy_rows_without_matching_metadata(workflow):
    async def run():
        service, _imports, _revisions, rows, _source_rows = workflow
        imported = await service.upload(
            _upload(),
            _hall_upload(),
            department_id=PydanticObjectId(),
            academic_term_id=PydanticObjectId(),
        )
        for row in rows.documents:
            for field in (
                "source_role",
                "source_filename",
                "matching_status",
                "matching_method",
                "assigned_hall_label",
                "matching_warnings",
                "matching_errors",
            ):
                row.pop(field, None)

        preview = await service.get_preview(imported.id, page=1, page_size=10)

        assert len(preview.items) == 2
        assert all(
            row.source_role == AllocationSourceRole.DEPARTMENT
            and row.source_filename is None
            and row.matching_status is None
            and row.matching_method is None
            and row.assigned_hall_label is None
            and row.matching_warnings == ()
            and row.matching_errors == ()
            for row in preview.items
        )

    asyncio.run(run())


@pytest.mark.parametrize(
    ("files", "missing_field"),
    [
        (
            {
                "hall_file": (
                    "halls.csv",
                    b"Course Name,Course Code,Hall\nMath,M101,Room A\n",
                    "text/csv",
                )
            },
            "department_file",
        ),
    ],
)
def test_multipart_api_requires_department_file(workflow, files, missing_field):
    async def run():
        service, *_ = workflow
        app = FastAPI()
        app.include_router(router, prefix="/api/v1")
        app.state.allocation_import_service = service
        register_exception_handlers(app)
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            response = await client.post(
                "/api/v1/allocation-imports",
                data={
                    "department_id": str(PydanticObjectId()),
                    "academic_term_id": str(PydanticObjectId()),
                },
                files=files,
            )
        assert response.status_code == 422
        assert any(
            missing_field in error["location"]
            for error in response.json()["errors"]
        )

    asyncio.run(run())


@pytest.mark.parametrize("unsupported_role", ["department", "hall"])
def test_upload_rejects_unsupported_source_type_and_cleans_prior_file(
    workflow,
    unsupported_role,
):
    async def run():
        service, *_ = workflow
        department_file = (
            _upload("department.docx")
            if unsupported_role == "department"
            else _upload()
        )
        hall_file = (
            _hall_upload("halls.docx")
            if unsupported_role == "hall"
            else _hall_upload()
        )
        with pytest.raises(AllocationImportServiceError) as error:
            await service.upload(
                department_file,
                hall_file,
                department_id=PydanticObjectId(),
                academic_term_id=PydanticObjectId(),
            )
        assert error.value.status_code == 415
        assert list(service.storage.directory.iterdir()) == []

    asyncio.run(run())


@pytest.mark.parametrize("failure_call", [1, 2])
def test_parse_failure_in_either_source_cleans_both_stored_files(
    workflow,
    monkeypatch,
    failure_call,
):
    async def run():
        service, *_ = workflow
        parse = service.parser.parse
        calls = 0

        def fail_selected_source(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == failure_call:
                raise AllocationImportServiceError(
                    422,
                    "Synthetic source parser failure.",
                )
            return parse(*args, **kwargs)

        monkeypatch.setattr(service.parser, "parse", fail_selected_source)
        with pytest.raises(AllocationImportServiceError) as error:
            await service.upload(
                _upload(),
                _hall_upload(),
                department_id=PydanticObjectId(),
                academic_term_id=PydanticObjectId(),
            )
        assert error.value.status_code == 422
        assert calls == failure_call
        assert list(service.storage.directory.iterdir()) == []

    asyncio.run(run())


def test_second_file_storage_failure_cleans_department_file(workflow, monkeypatch):
    async def run():
        service, *_ = workflow
        store = service.storage.store
        calls = 0

        async def fail_hall_store(upload, *, source_role):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise AllocationImportServiceError(
                    503,
                    "Synthetic Hall storage failure.",
                )
            return await store(upload, source_role=source_role)

        monkeypatch.setattr(service.storage, "store", fail_hall_store)
        with pytest.raises(AllocationImportServiceError) as error:
            await service.upload(
                _upload(),
                _hall_upload(),
                department_id=PydanticObjectId(),
                academic_term_id=PydanticObjectId(),
            )
        assert error.value.status_code == 503
        assert calls == 2
        assert list(service.storage.directory.iterdir()) == []

    asyncio.run(run())


def test_row_mutations_create_revisions_and_keep_row_identity(workflow):
    async def run():
        service, imports, revisions, rows, _source_rows = workflow
        imported = await service.upload(
            _upload(),
            _hall_upload(),
            department_id=PydanticObjectId(),
            academic_term_id=PydanticObjectId(),
        )
        initial = await service.get_preview(imported.id, page=1, page_size=10)
        original_row = initial.items[0]

        updated = await service.update_row(
            imported.id,
            original_row.row_id,
            AllocationDraftRowPatchRequest(
                expected_revision=1,
                changes=AllocationDraftRowFields(
                    course_name="Advanced Programming"
                ),
            ),
        )
        added = await service.add_row(
            imported.id,
            AllocationDraftRowCreateRequest(
                expected_revision=updated.current_revision,
                row=AllocationDraftRowFields(
                    semester_number=2,
                    course_name="Algorithms",
                    course_code="CS202",
                ),
            ),
        )
        deleted = await service.delete_row(
            imported.id,
            added.row_id,
            expected_revision=added.current_revision,
        )
        final_preview = await service.get_preview(
            imported.id, page=1, page_size=10
        )

        assert updated.current_revision == 2
        assert updated.row_id == original_row.row_id
        first_revision = next(
            revision
            for revision in revisions.documents
            if revision["revision"] == 1
        )
        assert first_revision["status"] == "superseded"
        assert added.current_revision == 3
        assert deleted.current_revision == 4
        assert deleted.row_count == 2
        assert final_preview.items[0].row_id == original_row.row_id
        assert final_preview.items[0].course_name == "Advanced Programming"
        latest_revision = max(
            (
                AllocationDraftRevision.model_validate(item)
                for item in revisions.documents
            ),
            key=lambda item: item.revision,
        )
        import_document = TimetableImport.model_validate(imports.documents[0])
        latest_rows = [
            AllocationDraftRow.model_validate(item)
            for item in rows.documents
            if item["draft_revision_id"] == latest_revision.id
        ]
        assert latest_revision.content_sha256 == (
            compute_allocation_draft_content_sha256(
                latest_rows,
                source_content_sha256=compute_allocation_source_content_sha256(
                    import_document.source_files
                ),
            )
        )

    asyncio.run(run())


def test_stale_revision_is_rejected_without_writing(workflow):
    async def run():
        service, _imports, revisions, _rows, _source_rows = workflow
        imported = await service.upload(
            _upload(),
            _hall_upload(),
            department_id=PydanticObjectId(),
            academic_term_id=PydanticObjectId(),
        )
        preview = await service.get_preview(imported.id, page=1, page_size=10)
        await service.update_row(
            imported.id,
            preview.items[0].row_id,
            AllocationDraftRowPatchRequest(
                expected_revision=1,
                changes=AllocationDraftRowFields(course_name="Changed"),
            ),
        )
        revision_count = len(revisions.documents)

        with pytest.raises(AllocationImportServiceError) as error:
            await service.delete_row(
                imported.id,
                preview.items[0].row_id,
                expected_revision=1,
            )

        assert error.value.status_code == 409
        assert len(revisions.documents) == revision_count

    asyncio.run(run())


def test_multipart_api_exposes_status_and_paginated_preview(workflow):
    async def run():
        service, _imports, _revisions, _rows, source_rows = workflow
        app = FastAPI()
        app.include_router(router, prefix="/api/v1")
        app.state.allocation_import_service = service
        register_exception_handlers(app)
        department_id = PydanticObjectId()
        term_id = PydanticObjectId()

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            response = await client.post(
                "/api/v1/allocation-imports",
                data={
                    "department_id": str(department_id),
                    "academic_term_id": str(term_id),
                },
                files={
                    "department_file": (
                        "allocations.csv",
                        b"Course Name,Course Code,Teacher,Credits\nMath,M101,Dr X,3\n",
                        "text/csv",
                    ),
                    "hall_file": (
                        "halls.csv",
                        b"Course Name,Course Code,Hall\n"
                        b"Math,M101,Room A\n"
                        b"Algebra,A101,Room Z\n",
                        "text/csv",
                    ),
                },
            )
            assert response.status_code == 201
            import_id = response.json()["id"]
            assert "storage_uri" not in response.json()
            assert "storage" not in response.text.lower()
            erroneous_hall_record = next(
                item
                for item in source_rows.documents
                if item["matching_errors"]
            )
            erroneous_hall_record["matching_status"] = (
                AllocationMatchStatus.MATCHED_BY_COURSE_CODE
            )

            status_response = await client.get(
                f"/api/v1/allocation-imports/{import_id}"
            )
            preview_response = await client.get(
                f"/api/v1/allocation-imports/{import_id}/preview?page=1&page_size=10"
            )
            unmatched_response = await client.get(
                f"/api/v1/allocation-imports/{import_id}/unmatched-hall-records"
                "?page=1&page_size=10"
            )
            missing_import_response = await client.get(
                f"/api/v1/allocation-imports/{PydanticObjectId()}"
                "/unmatched-hall-records"
            )
            row_id = preview_response.json()["items"][0]["row_id"]
            patch_response = await client.patch(
                f"/api/v1/allocation-imports/{import_id}/rows/{row_id}",
                json={
                    "expected_revision": 1,
                    "changes": {"course_name": "Updated Math"},
                },
            )
            add_response = await client.post(
                f"/api/v1/allocation-imports/{import_id}/rows",
                json={
                    "expected_revision": 2,
                    "row": {
                        "semester_number": 2,
                        "course_name": "Algorithms",
                        "course_code": "CS202",
                    },
                },
            )
            added_row_id = add_response.json()["row_id"]
            delete_response = await client.delete(
                f"/api/v1/allocation-imports/{import_id}/rows/{added_row_id}",
                params={"expected_revision": 3},
            )
            stale_response = await client.delete(
                f"/api/v1/allocation-imports/{import_id}/rows/{added_row_id}",
                params={"expected_revision": 1},
            )

        assert status_response.status_code == 200
        assert status_response.json()["status"] == "validated"
        assert preview_response.status_code == 200
        assert preview_response.json()["total"] == 1
        assert len(preview_response.json()["items"]) == 1
        preview_row = preview_response.json()["items"][0]
        assert preview_row["source_role"] == AllocationSourceRole.DEPARTMENT
        assert preview_row["source_filename"] == "allocations.csv"
        assert preview_row["matching_status"] == AllocationMatchStatus.MATCHED_BY_COURSE_CODE
        assert preview_row["matching_method"] == AllocationMatchMethod.COURSE_CODE
        assert preview_row["assigned_hall_label"] == "Room A"
        assert preview_row["room_label"] == "Room A"
        assert isinstance(preview_row["matching_warnings"], list)
        assert preview_row["matching_errors"] == []
        assert unmatched_response.status_code == 200
        unmatched_payload = unmatched_response.json()
        assert unmatched_payload["total"] == 1
        assert unmatched_payload["page"] == 1
        assert unmatched_payload["page_size"] == 10
        assert unmatched_payload["items"][0]["source_role"] == AllocationSourceRole.HALL
        assert unmatched_payload["items"][0]["source_filename"] == "halls.csv"
        assert unmatched_payload["items"][0]["raw_extracted_values"]["Hall"] == "Room Z"
        assert unmatched_payload["items"][0]["normalized_values"]["course_code"] == "A101"
        assert (
            unmatched_payload["items"][0]["matching_status"]
            == AllocationMatchStatus.MATCHED_BY_COURSE_CODE
        )
        assert (
            unmatched_payload["items"][0]["normalized_values"]["department_id"]
            == str(department_id)
        )
        assert (
            unmatched_payload["items"][0]["normalized_values"]["academic_term_id"]
            == str(term_id)
        )
        assert unmatched_payload["items"][0]["matching_errors"]
        assert missing_import_response.status_code == 404
        assert patch_response.status_code == 200
        assert add_response.status_code == 201
        assert delete_response.status_code == 200
        assert delete_response.json()["current_revision"] == 4
        assert stale_response.status_code == 409

    asyncio.run(run())


def test_upload_request_body_limit_is_checked_before_form_parsing():
    async def run():
        app = FastAPI()
        app.add_middleware(
            AllocationUploadSizeLimitMiddleware,
            upload_path="/api/v1/allocation-imports",
            max_file_bytes=1,
            multipart_overhead_bytes=0,
        )

        @app.post("/api/v1/allocation-imports")
        async def receive_upload(request: Request):
            return {"size": len(await request.body())}

        register_exception_handlers(app)
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            response = await client.post(
                "/api/v1/allocation-imports",
                content=b"larger than the configured maximum",
            )
        assert response.status_code == 413

    asyncio.run(run())


def test_upload_request_body_limit_accounts_for_two_per_file_limits():
    async def run():
        app = FastAPI()
        app.add_middleware(
            AllocationUploadSizeLimitMiddleware,
            upload_path="/api/v1/allocation-imports",
            max_file_bytes=10,
            max_file_count=2,
            multipart_overhead_bytes=0,
        )

        @app.post("/api/v1/allocation-imports")
        async def receive_upload(request: Request):
            return {"size": len(await request.body())}

        register_exception_handlers(app)
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            response = await client.post(
                "/api/v1/allocation-imports",
                content=b"x" * 21,
            )
        assert response.status_code == 413

    asyncio.run(run())


def test_database_failure_removes_stored_source_file(workflow, monkeypatch):
    async def run():
        service, *_ = workflow
        stored_count = 0

        async def fail_insert(_document, **_kwargs):
            nonlocal stored_count
            from pymongo.errors import PyMongoError

            stored_count = len(
                [
                    path
                    for path in service.storage.directory.iterdir()
                    if not path.name.startswith(".")
                ]
            )
            raise PyMongoError("synthetic database failure")

        monkeypatch.setattr(TimetableImport, "insert", fail_insert)
        with pytest.raises(AllocationImportServiceError) as error:
            await service.upload(
                _upload(),
                _hall_upload(),
                department_id=PydanticObjectId(),
                academic_term_id=PydanticObjectId(),
            )

        assert error.value.status_code == 503
        assert stored_count == 2
        assert list(service.storage.directory.iterdir()) == []

    asyncio.run(run())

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
    AllocationDraftRevision,
    AllocationDraftRow,
    TimetableImport,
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
        return all(document.get(key) == value for key, value in query.items())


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

    async def insert_import(document, **_kwargs):
        imports.add(document)
        return document

    async def insert_revision(document, **_kwargs):
        revisions.add(document)
        return document

    async def insert_rows(_cls, documents, **_kwargs):
        for document in documents:
            rows.add(document)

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
        "app.services.allocation_import.service.validate_document_references",
        skip_reference_validation,
    )

    service = AllocationImportService(
        FakeDatabaseManager(),
        tmp_path,
        max_upload_bytes=100_000,
    )
    return service, imports, revisions, rows


def _upload(filename="allocations.csv"):
    content = (
        "Semester,Course Name,Course Code,Teacher,Credits\n"
        "1,Programming,CS101,Dr X,3(2+1)\n"
    )
    return UploadFile(filename=filename, file=io.BytesIO(content.encode()))


def test_upload_preview_and_summary_preserve_safe_metadata(workflow):
    async def run():
        service, _imports, _revisions, _rows = workflow
        department_id = PydanticObjectId()
        term_id = PydanticObjectId()

        result = await service.upload(
            _upload(),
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
        assert preview.items[0].department_id == department_id
        assert preview.items[0].academic_term_id == term_id
        assert summary.semesters[0].semester_number == 1
        assert summary.semesters[0].row_count == 2

    asyncio.run(run())


def test_row_mutations_create_revisions_and_keep_row_identity(workflow):
    async def run():
        service, _imports, revisions, _rows = workflow
        imported = await service.upload(
            _upload(),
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

    asyncio.run(run())


def test_stale_revision_is_rejected_without_writing(workflow):
    async def run():
        service, _imports, revisions, _rows = workflow
        imported = await service.upload(
            _upload(),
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
        service, *_ = workflow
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
                    "file": (
                        "allocations.csv",
                        b"Course Name,Course Code,Teacher,Credits\nMath,M101,Dr X,3\n",
                        "text/csv",
                    )
                },
            )
            assert response.status_code == 201
            import_id = response.json()["id"]
            assert "storage_uri" not in response.json()
            assert "storage" not in response.text.lower()

            status_response = await client.get(
                f"/api/v1/allocation-imports/{import_id}"
            )
            preview_response = await client.get(
                f"/api/v1/allocation-imports/{import_id}/preview?page=1&page_size=10"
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


def test_database_failure_removes_stored_source_file(workflow, monkeypatch):
    async def run():
        service, *_ = workflow

        async def fail_insert(_document, **_kwargs):
            from pymongo.errors import PyMongoError

            raise PyMongoError("synthetic database failure")

        monkeypatch.setattr(TimetableImport, "insert", fail_insert)
        with pytest.raises(AllocationImportServiceError) as error:
            await service.upload(
                _upload(),
                department_id=PydanticObjectId(),
                academic_term_id=PydanticObjectId(),
            )

        assert error.value.status_code == 503
        assert list(service.storage.directory.iterdir()) == []

    asyncio.run(run())

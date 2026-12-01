"""Application workflows for allocation uploads and editable draft revisions."""

import logging
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from beanie import PydanticObjectId
from beanie.exceptions import CollectionWasNotInitialized
from fastapi import UploadFile
from pydantic import ValidationError
from pymongo.errors import DuplicateKeyError, OperationFailure, PyMongoError

from app.core.exceptions import (
    AllocationImportServiceError,
    DatabaseConnectionError,
)
from app.models.imports import (
    AllocationDraftRevision,
    AllocationDraftRevisionStatus,
    AllocationDraftRow,
    AllocationImportFileSource,
    AllocationImportSourceRow,
    AllocationIssueSeverity,
    AllocationMatchMethod,
    AllocationMatchStatus,
    AllocationRoomRequirements,
    AllocationSourceRole,
    AllocationValidationIssue,
    ImportStatus,
    TimetableImport,
    compute_allocation_draft_content_sha256,
    compute_allocation_source_content_sha256,
)
from app.models.catalog import Room
from app.schemas.allocation_import import (
    AllocationDraftMutationResponse,
    AllocationDraftPreviewResponse,
    AllocationDraftRowCreateRequest,
    AllocationDraftRowFields,
    AllocationDraftRowPatchRequest,
    AllocationDraftRowResponse,
    AllocationImportResponse,
    AllocationImportSummaryResponse,
    AllocationSemesterSummary,
    AllocationUnmatchedHallRecordsResponse,
    AllocationUnmatchedHallSourceRowResponse,
)
from app.services.allocation_import.parser import (
    PARSER_VERSION,
    AllocationWorkbookParser,
    ParsedAllocationRow,
)
from app.services.allocation_import.matching import (
    AllocationMatchingResult,
    MatchedAllocationSubject,
    match_allocation_sources,
)
from app.services.allocation_import.storage import (
    AllocationFileStorage,
    StoredAllocationFile,
)
from app.services.references import (
    InvalidDocumentRelationshipError,
    MissingDocumentReferenceError,
    validate_document_references,
)

logger = logging.getLogger(__name__)
_MAX_PREVIEW_OFFSET = 100_000


def _json_safe_source_value(value: Any) -> Any:
    if isinstance(value, PydanticObjectId):
        return str(value)
    if isinstance(value, dict):
        return {
            key: _json_safe_source_value(item)
            for key, item in value.items()
        }
    if isinstance(value, tuple):
        return tuple(_json_safe_source_value(item) for item in value)
    if isinstance(value, list):
        return [_json_safe_source_value(item) for item in value]
    return value


class AllocationImportService:
    def __init__(
        self,
        database_manager: Any,
        storage_directory: Path,
        max_upload_bytes: int,
        *,
        parser: AllocationWorkbookParser | None = None,
        storage: AllocationFileStorage | None = None,
    ) -> None:
        self.database_manager = database_manager
        self.parser = parser or AllocationWorkbookParser()
        self.storage = storage or AllocationFileStorage(
            storage_directory, max_upload_bytes
        )

    async def upload(
        self,
        department_file: UploadFile,
        hall_file: UploadFile | None = None,
        *,
        department_id: PydanticObjectId,
        academic_term_id: PydanticObjectId,
    ) -> AllocationImportResponse:
        stored_files: list[StoredAllocationFile] = []
        persisted = False
        try:
            department_stored = await self.storage.store(
                department_file,
                source_role=AllocationSourceRole.DEPARTMENT,
            )
            stored_files.append(department_stored)
            hall_stored = None
            if hall_file is not None:
                hall_stored = await self.storage.store(
                    hall_file,
                    source_role=AllocationSourceRole.HALL,
                )
                stored_files.append(hall_stored)

            department_parsed = self.parser.parse(
                self.storage.resolve(department_stored.storage_key),
                department_stored.format,
                department_id=department_id,
                academic_term_id=academic_term_id,
                content_sha256=department_stored.sha256,
            )
            hall_parsed = (
                self.parser.parse(
                    self.storage.resolve(hall_stored.storage_key),
                    hall_stored.format,
                    department_id=department_id,
                    academic_term_id=academic_term_id,
                    content_sha256=hall_stored.sha256,
                )
                if hall_stored is not None
                else None
            )
            matching = match_allocation_sources(
                department_parsed.rows,
                hall_parsed.rows if hall_parsed is not None else (),
            )
            source_files = (self._build_file_source(department_stored),)
            if hall_stored is not None:
                source_files += (self._build_file_source(hall_stored),)
            source_content_sha256 = compute_allocation_source_content_sha256(
                source_files
            )
            import_id = PydanticObjectId()
            import_document = TimetableImport(
                id=import_id,
                status=ImportStatus.VALIDATED,
                source_format=department_stored.format,
                content_sha256=source_content_sha256,
                original_filename=department_stored.original_filename,
                storage_uri=department_stored.storage_key,
                file_size_bytes=department_stored.size_bytes,
                department_id=department_id,
                academic_term_id=academic_term_id,
                parser_version=PARSER_VERSION,
                source_files=source_files,
                row_counts={
                    "rows": len(department_parsed.rows),
                    "department_rows": len(department_parsed.rows),
                    "hall_rows": (
                        len(hall_parsed.rows) if hall_parsed is not None else 0
                    ),
                    "sheets": department_parsed.sheet_count
                    + (
                        hall_parsed.sheet_count
                        if hall_parsed is not None
                        else 0
                    ),
                    "warnings": sum(
                        len(row.validation_issues)
                        for row in (
                            *department_parsed.rows,
                            *(hall_parsed.rows if hall_parsed is not None else ()),
                        )
                    )
                    + len(department_parsed.parser_warnings)
                    + (
                        len(hall_parsed.parser_warnings)
                        if hall_parsed is not None
                        else 0
                    )
                    + sum(
                        len(subject.validation_warnings)
                        for subject in matching.department_subjects
                    ),
                    "matching_errors": sum(
                        len(subject.validation_errors)
                        for subject in matching.department_subjects
                    )
                    + sum(
                        len(record.validation_errors)
                        for record in matching.unmatched_hall_records
                    ),
                    "unmatched_hall_records": len(
                        matching.unmatched_hall_records
                    ),
                },
                parser_warnings=tuple(
                    f"Department file: {warning}"
                    for warning in department_parsed.parser_warnings
                )
                + (
                    tuple(
                        f"Hall file: {warning}"
                        for warning in hall_parsed.parser_warnings
                    )
                    if hall_parsed is not None
                    else ()
                ),
            )
            revision_id = PydanticObjectId()
            department_matches = {
                row.source_record_id: subject
                for subject in matching.department_subjects
                for row in subject.department_rows
            }
            draft_rows = [
                self._build_draft_row(
                    parsed_row,
                    import_id=import_id,
                    revision_id=revision_id,
                    source_filename=department_stored.original_filename,
                    matched_subject=department_matches[
                        parsed_row.source_record_id
                    ],
                )
                for parsed_row in department_parsed.rows
            ]
            hall_source_rows = (
                self._build_hall_source_rows(
                    hall_parsed.rows,
                    matching,
                    import_id=import_id,
                    source_file=hall_stored,
                )
                if hall_parsed is not None and hall_stored is not None
                else []
            )
            revision = self._build_revision(
                import_id=import_id,
                revision_id=revision_id,
                revision_number=1,
                rows=draft_rows,
                source_content_sha256=source_content_sha256,
            )
            await self._persist_upload(
                import_document,
                revision,
                draft_rows,
                hall_source_rows,
            )
            persisted = True
            return self._import_response(
                import_document,
                current_revision=revision.revision,
            )
        except DuplicateKeyError as exc:
            raise AllocationImportServiceError(
                409,
                "The allocation import conflicted with an existing record.",
            ) from exc
        except (MissingDocumentReferenceError, InvalidDocumentRelationshipError) as exc:
            raise AllocationImportServiceError(
                422,
                "The selected department or academic term is invalid.",
            ) from exc
        except (
            DatabaseConnectionError,
            PyMongoError,
            CollectionWasNotInitialized,
            NotImplementedError,
        ) as exc:
            logger.error(
                "Allocation import persistence failed (%s)",
                type(exc).__name__,
            )
            raise AllocationImportServiceError(
                503,
                "The allocation import could not be saved.",
            ) from exc
        except ValidationError as exc:
            raise AllocationImportServiceError(
                422,
                "Parsed allocation data failed validation.",
            ) from exc
        finally:
            if not persisted:
                for stored_file in stored_files:
                    self.storage.delete(stored_file.storage_key)

    async def get_import(
        self, import_id: PydanticObjectId
    ) -> AllocationImportResponse:
        import_document = await self._get_import(import_id)
        revision = await self._latest_revision(import_id)
        return self._import_response(
            import_document,
            current_revision=revision.revision if revision else None,
        )

    async def get_preview(
        self,
        import_id: PydanticObjectId,
        *,
        page: int,
        page_size: int,
    ) -> AllocationDraftPreviewResponse:
        if (page - 1) * page_size > _MAX_PREVIEW_OFFSET:
            raise AllocationImportServiceError(
                422,
                "Requested preview page exceeds the maximum offset.",
            )
        revision = await self._require_latest_revision(import_id)
        collection = AllocationDraftRow.get_pymongo_collection()
        query = {
            "import_id": import_id,
            "draft_revision_id": revision.id,
        }
        try:
            actual_count = await collection.count_documents(query)
            if actual_count != revision.row_count:
                raise AllocationImportServiceError(
                    503,
                    "The current draft revision is incomplete.",
                )
            cursor = (
                collection.find(query)
                .sort([("source_row", 1), ("row_id", 1)])
                .skip((page - 1) * page_size)
                .limit(page_size)
            )
            documents = await cursor.to_list(length=page_size)
            rows = [AllocationDraftRow(**item) for item in documents]
        except AllocationImportServiceError:
            raise
        except (PyMongoError, CollectionWasNotInitialized) as exc:
            logger.error("Allocation preview read failed (%s)", type(exc).__name__)
            raise AllocationImportServiceError(
                503,
                "The allocation preview could not be loaded.",
            ) from exc
        return AllocationDraftPreviewResponse(
            import_id=import_id,
            current_revision=revision.revision,
            items=[AllocationDraftRowResponse.model_validate(row) for row in rows],
            total=actual_count,
            page=page,
            page_size=page_size,
        )

    async def get_unmatched_hall_records(
        self,
        import_id: PydanticObjectId,
        *,
        page: int,
        page_size: int,
    ) -> AllocationUnmatchedHallRecordsResponse:
        if (page - 1) * page_size > _MAX_PREVIEW_OFFSET:
            raise AllocationImportServiceError(
                422,
                "Requested Hall-record page exceeds the maximum offset.",
            )
        await self._get_import(import_id)
        collection = AllocationImportSourceRow.get_pymongo_collection()
        query = {
            "import_id": import_id,
            "source_role": AllocationSourceRole.HALL,
            "$or": [
                {
                    "matching_status": {
                        "$in": [
                            AllocationMatchStatus.UNASSIGNED,
                            AllocationMatchStatus.MATCH_ERROR,
                        ]
                    }
                },
                {"matching_errors.0": {"$exists": True}},
            ],
        }
        try:
            actual_count = await collection.count_documents(query)
            cursor = (
                collection.find(query)
                .sort([("source_row", 1), ("row_id", 1)])
                .skip((page - 1) * page_size)
                .limit(page_size)
            )
            documents = await cursor.to_list(length=page_size)
            rows = [
                AllocationImportSourceRow(**item) for item in documents
            ]
        except (PyMongoError, CollectionWasNotInitialized) as exc:
            logger.error(
                "Unmatched Hall source-row read failed (%s)",
                type(exc).__name__,
            )
            raise AllocationImportServiceError(
                503,
                "Unmatched Hall source records could not be loaded.",
            ) from exc
        return AllocationUnmatchedHallRecordsResponse(
            import_id=import_id,
            items=[
                AllocationUnmatchedHallSourceRowResponse.model_validate(
                    row
                ).model_copy(
                    update={
                        "normalized_values": _json_safe_source_value(
                            row.normalized_values
                        )
                    }
                )
                for row in rows
            ],
            total=actual_count,
            page=page,
            page_size=page_size,
        )

    async def get_summary(
        self, import_id: PydanticObjectId
    ) -> AllocationImportSummaryResponse:
        revision = await self._require_latest_revision(import_id)
        rows = await self._load_rows(import_id, revision.id)
        if len(rows) != revision.row_count:
            raise AllocationImportServiceError(
                503,
                "The current draft revision is incomplete.",
            )
        counts: dict[int, Counter[str]] = defaultdict(Counter)
        without_semester = 0
        warning_count = 0
        for row in rows:
            if row.semester_number is None:
                without_semester += 1
            else:
                component = (
                    row.component_type.value
                    if row.component_type is not None
                    else "unspecified"
                )
                counts[row.semester_number][component] += 1
            warning_count += sum(
                issue.severity in (
                    AllocationIssueSeverity.WARNING,
                    AllocationIssueSeverity.ERROR,
                )
                for issue in row.validation_issues
            )
        import_document = await self._get_import(import_id)
        warning_count += len(import_document.parser_warnings)
        return AllocationImportSummaryResponse(
            import_id=import_id,
            current_revision=revision.revision,
            row_count=len(rows),
            warning_count=warning_count,
            semesters=[
                AllocationSemesterSummary(
                    semester_number=semester,
                    row_count=sum(component_counts.values()),
                    component_counts=dict(component_counts),
                )
                for semester, component_counts in sorted(counts.items())
            ],
            rows_without_semester=without_semester,
        )

    async def add_row(
        self,
        import_id: PydanticObjectId,
        request: AllocationDraftRowCreateRequest,
    ) -> AllocationDraftMutationResponse:
        fields = self._normalize_editable_values(
            request.row.model_dump(exclude_unset=True)
        )

        def mutate(
            current_rows: list[AllocationDraftRow],
            import_document: TimetableImport,
            revision_id: PydanticObjectId,
        ) -> tuple[list[AllocationDraftRow], UUID]:
            row = AllocationDraftRow(
                import_id=import_id,
                draft_revision_id=revision_id,
                department_id=import_document.department_id,
                academic_term_id=import_document.academic_term_id,
                row_id=uuid4(),
                source_record_id=uuid4(),
                **fields,
            )
            row.validation_issues = self._remaining_issues(row, fields)
            current_rows.append(row)
            return current_rows, row.row_id

        return await self._mutate_revision(
            import_id,
            request.expected_revision,
            mutate,
            new_or_changed_row=lambda rows, row_id: next(
                row for row in rows if row.row_id == row_id
            ),
        )

    async def update_row(
        self,
        import_id: PydanticObjectId,
        row_id: UUID,
        request: AllocationDraftRowPatchRequest,
    ) -> AllocationDraftMutationResponse:
        changes = request.changes.model_dump(exclude_unset=True)
        changes = self._normalize_editable_values(changes)

        def mutate(
            current_rows: list[AllocationDraftRow],
            _: TimetableImport,
            revision_id: PydanticObjectId,
        ) -> tuple[list[AllocationDraftRow], UUID]:
            existing = next(
                (row for row in current_rows if row.row_id == row_id),
                None,
            )
            if existing is None:
                raise AllocationImportServiceError(
                    404,
                    "Draft row not found in the current revision.",
                )
            revised = existing.copy_to_revision(
                draft_revision_id=revision_id,
                updates=changes,
            )
            revised.validation_issues = self._remaining_issues(
                revised, changes
            )
            current_rows = [
                revised if row.row_id == row_id else row
                for row in current_rows
            ]
            return current_rows, row_id

        async def validate_room_assignment(
            _rows: list[AllocationDraftRow],
            _import_document: TimetableImport,
            session: Any,
        ) -> None:
            room_id = changes.get("specific_room_id")
            if room_id is not None:
                await self._validate_active_rooms(
                    (room_id,),
                    session=session,
                )

        return await self._mutate_revision(
            import_id,
            request.expected_revision,
            mutate,
            new_or_changed_row=lambda rows, target: next(
                row for row in rows if row.row_id == target
            ),
            pre_persist=validate_room_assignment,
        )

    async def delete_row(
        self,
        import_id: PydanticObjectId,
        row_id: UUID,
        *,
        expected_revision: int,
    ) -> AllocationDraftMutationResponse:
        def mutate(
            current_rows: list[AllocationDraftRow],
            _: TimetableImport,
            __: PydanticObjectId,
        ) -> tuple[list[AllocationDraftRow], None]:
            remaining = [row for row in current_rows if row.row_id != row_id]
            if len(remaining) == len(current_rows):
                raise AllocationImportServiceError(
                    404,
                    "Draft row not found in the current revision.",
                )
            return remaining, None

        return await self._mutate_revision(
            import_id,
            expected_revision,
            mutate,
            new_or_changed_row=None,
        )

    async def update_general_rooms(
        self,
        import_id: PydanticObjectId,
        *,
        room_ids: tuple[PydanticObjectId, ...],
        expected_revision: int,
    ) -> AllocationDraftMutationResponse:
        if len(room_ids) != len(set(room_ids)):
            raise AllocationImportServiceError(
                422,
                "General room choices must not contain duplicate room IDs.",
            )

        def mutate(
            current_rows: list[AllocationDraftRow],
            _: TimetableImport,
            revision_id: PydanticObjectId,
        ) -> tuple[list[AllocationDraftRow], UUID]:
            if not current_rows:
                raise AllocationImportServiceError(
                    409,
                    "General room choices require at least one draft row.",
                )
            updated_rows = [
                row.copy_to_revision(
                    draft_revision_id=revision_id,
                    updates={"general_room_ids": room_ids},
                )
                for row in current_rows
            ]
            return updated_rows, updated_rows[0].row_id

        async def validate_rooms(
            _rows: list[AllocationDraftRow],
            _import_document: TimetableImport,
            session: Any,
        ) -> None:
            await self._validate_active_rooms(room_ids, session=session)

        return await self._mutate_revision(
            import_id,
            expected_revision,
            mutate,
            new_or_changed_row=lambda rows, _row_id: rows[0],
            pre_persist=validate_rooms,
        )

    async def _mutate_revision(
        self,
        import_id: PydanticObjectId,
        expected_revision: int,
        mutator: Any,
        *,
        new_or_changed_row: Any,
        pre_persist: Any | None = None,
    ) -> AllocationDraftMutationResponse:
        try:
            async with self.database_manager.client.start_session() as session:
                async with await session.start_transaction():
                    import_document = await self._get_import(
                        import_id, session=session
                    )
                    previous = await self._latest_revision(
                        import_id, session=session
                    )
                    if previous is None:
                        raise AllocationImportServiceError(
                            404,
                            "No draft revision exists for this import.",
                        )
                    if previous.revision != expected_revision:
                        raise AllocationImportServiceError(
                            409,
                            "The draft has changed. Reload the latest revision and retry.",
                        )
                    if previous.status not in (
                        AllocationDraftRevisionStatus.DRAFT,
                        AllocationDraftRevisionStatus.VALIDATED,
                    ):
                        raise AllocationImportServiceError(
                            409,
                            "Only the current editable draft revision can be changed.",
                        )
                    current_rows = await self._load_rows(
                        import_id,
                        previous.id,
                        session=session,
                    )
                    if len(current_rows) != previous.row_count:
                        raise AllocationImportServiceError(
                            503,
                            "The current draft revision is incomplete.",
                        )

                    revision_id = PydanticObjectId()
                    revised_rows, changed_row_id = mutator(
                        current_rows,
                        import_document,
                        revision_id,
                    )
                    revised_rows = [
                        row
                        if row.draft_revision_id == revision_id
                        else row.copy_to_revision(
                            draft_revision_id=revision_id
                        )
                        for row in revised_rows
                    ]
                    if pre_persist is not None:
                        await pre_persist(
                            revised_rows,
                            import_document,
                            session,
                        )
                    previous_result = await (
                        AllocationDraftRevision.get_pymongo_collection()
                    ).update_one(
                        {
                            "_id": previous.id,
                            "revision": previous.revision,
                            "status": previous.status,
                        },
                        {
                            "$set": {
                                "status": AllocationDraftRevisionStatus.SUPERSEDED
                            }
                        },
                        session=session,
                    )
                    if previous_result.matched_count != 1:
                        raise AllocationImportServiceError(
                            409,
                            "The draft changed concurrently. Reload and retry.",
                        )
                    revision = self._build_revision(
                        import_id=import_id,
                        revision_id=revision_id,
                        revision_number=previous.revision + 1,
                        rows=revised_rows,
                        source_content_sha256=(
                            import_document.content_sha256
                            if import_document.source_files
                            else None
                        ),
                    )
                    await validate_document_references(
                        revision, session=session
                    )
                    await revision.insert(session=session)
                    if new_or_changed_row is not None:
                        changed_row = new_or_changed_row(
                            revised_rows, changed_row_id
                        )
                        await validate_document_references(
                            changed_row, session=session
                        )
                    if revised_rows:
                        await AllocationDraftRow.insert_many(
                            revised_rows,
                            session=session,
                        )
                    return AllocationDraftMutationResponse(
                        import_id=import_id,
                        current_revision=revision.revision,
                        row_count=revision.row_count,
                        row_id=changed_row_id,
                    )
        except AllocationImportServiceError:
            raise
        except DuplicateKeyError as exc:
            raise AllocationImportServiceError(
                409,
                "The draft changed concurrently. Reload the latest revision and retry.",
            ) from exc
        except OperationFailure as exc:
            if exc.code == 112:
                raise AllocationImportServiceError(
                    409,
                    "The draft changed concurrently. Reload the latest revision and retry.",
                ) from exc
            raise AllocationImportServiceError(
                503,
                "The allocation draft could not be updated.",
            ) from exc
        except (MissingDocumentReferenceError, InvalidDocumentRelationshipError) as exc:
            raise AllocationImportServiceError(
                422,
                "One or more selected catalog references are invalid.",
            ) from exc
        except ValidationError as exc:
            raise AllocationImportServiceError(
                422,
                "The edited allocation row failed validation.",
            ) from exc
        except (
            DatabaseConnectionError,
            PyMongoError,
            CollectionWasNotInitialized,
            NotImplementedError,
        ) as exc:
            logger.error(
                "Allocation draft mutation failed (%s)",
                type(exc).__name__,
            )
            raise AllocationImportServiceError(
                503,
                "The allocation draft could not be updated.",
            ) from exc

    async def _persist_upload(
        self,
        import_document: TimetableImport,
        revision: AllocationDraftRevision,
        rows: list[AllocationDraftRow],
        source_rows: list[AllocationImportSourceRow],
    ) -> None:
        async with self.database_manager.client.start_session() as session:
            async with await session.start_transaction():
                await validate_document_references(
                    import_document, session=session
                )
                await import_document.insert(session=session)
                await validate_document_references(revision, session=session)
                await revision.insert(session=session)
                if rows:
                    await validate_document_references(rows[0], session=session)
                    await AllocationDraftRow.insert_many(
                        rows,
                        session=session,
                    )
                if source_rows:
                    await validate_document_references(
                        source_rows[0],
                        session=session,
                    )
                    await AllocationImportSourceRow.insert_many(
                        source_rows,
                        session=session,
                    )

    async def _get_import(
        self,
        import_id: PydanticObjectId,
        *,
        session: Any | None = None,
    ) -> TimetableImport:
        try:
            document = await TimetableImport.get_pymongo_collection().find_one(
                {"_id": import_id},
                session=session,
            )
        except (
            DatabaseConnectionError,
            PyMongoError,
            CollectionWasNotInitialized,
        ) as exc:
            logger.error(
                "Allocation import read failed (%s)",
                type(exc).__name__,
            )
            raise AllocationImportServiceError(
                503,
                "The allocation import could not be loaded.",
            ) from exc
        if document is None:
            raise AllocationImportServiceError(404, "Allocation import not found.")
        return TimetableImport(**document)

    async def _latest_revision(
        self,
        import_id: PydanticObjectId,
        *,
        session: Any | None = None,
    ) -> AllocationDraftRevision | None:
        try:
            document = await AllocationDraftRevision.get_pymongo_collection().find_one(
                {"import_id": import_id},
                sort=[("revision", -1)],
                session=session,
            )
        except (
            DatabaseConnectionError,
            PyMongoError,
            CollectionWasNotInitialized,
        ) as exc:
            logger.error(
                "Allocation revision read failed (%s)",
                type(exc).__name__,
            )
            raise AllocationImportServiceError(
                503,
                "The allocation revision could not be loaded.",
            ) from exc
        return AllocationDraftRevision(**document) if document else None

    async def _require_latest_revision(
        self, import_id: PydanticObjectId
    ) -> AllocationDraftRevision:
        await self._get_import(import_id)
        revision = await self._latest_revision(import_id)
        if revision is None:
            raise AllocationImportServiceError(
                404,
                "No draft revision exists for this import.",
            )
        return revision

    async def _load_rows(
        self,
        import_id: PydanticObjectId,
        revision_id: PydanticObjectId,
        *,
        session: Any | None = None,
    ) -> list[AllocationDraftRow]:
        try:
            cursor = (
                AllocationDraftRow.get_pymongo_collection()
                .find(
                    {
                        "import_id": import_id,
                        "draft_revision_id": revision_id,
                    },
                    session=session,
                )
                .sort([("source_row", 1), ("row_id", 1)])
            )
            documents = await cursor.to_list(length=None)
        except (
            DatabaseConnectionError,
            PyMongoError,
            CollectionWasNotInitialized,
        ) as exc:
            logger.error(
                "Allocation draft row read failed (%s)",
                type(exc).__name__,
            )
            raise AllocationImportServiceError(
                503,
                "The allocation draft rows could not be loaded.",
            ) from exc
        return [AllocationDraftRow(**document) for document in documents]

    @staticmethod
    async def _validate_active_rooms(
        room_ids: tuple[PydanticObjectId, ...],
        *,
        session: Any,
    ) -> None:
        if not room_ids:
            return
        cursor = Room.get_pymongo_collection().find(
            {"_id": {"$in": list(room_ids)}},
            {"_id": 1, "is_active": 1},
            session=session,
        )
        rooms = await cursor.to_list(length=len(room_ids))
        found = {room["_id"]: room for room in rooms}
        missing = [identifier for identifier in room_ids if identifier not in found]
        inactive = [
            identifier
            for identifier in room_ids
            if identifier in found and not found[identifier].get("is_active", False)
        ]
        if missing or inactive:
            raise AllocationImportServiceError(
                422,
                "Selected rooms must exist and be active.",
            )

    @staticmethod
    def _build_draft_row(
        parsed: ParsedAllocationRow,
        *,
        import_id: PydanticObjectId,
        revision_id: PydanticObjectId,
        source_filename: str,
        matched_subject: MatchedAllocationSubject,
    ) -> AllocationDraftRow:
        normalized_values = dict(parsed.normalized_values)
        normalized_values["room_label"] = matched_subject.assigned_hall_label
        return AllocationDraftRow(
            import_id=import_id,
            draft_revision_id=revision_id,
            row_id=parsed.row_id,
            source_record_id=parsed.source_record_id,
            source_role=AllocationSourceRole.DEPARTMENT,
            source_filename=source_filename,
            source_sheet=parsed.source_sheet,
            source_row=parsed.source_row,
            raw_extracted_values=parsed.raw_extracted_values,
            validation_issues=parsed.validation_issues,
            matching_status=matched_subject.status,
            matching_method=matched_subject.matching_method,
            assigned_hall_label=matched_subject.assigned_hall_label,
            matching_warnings=matched_subject.validation_warnings,
            matching_errors=matched_subject.validation_errors,
            **normalized_values,
        )

    @staticmethod
    def _build_file_source(
        stored: StoredAllocationFile,
    ) -> AllocationImportFileSource:
        return AllocationImportFileSource(
            source_role=stored.source_role,
            source_format=stored.format,
            content_sha256=stored.sha256,
            original_filename=stored.original_filename,
            file_size_bytes=stored.size_bytes,
            storage_key=stored.storage_key,
        )

    @classmethod
    def _build_hall_source_rows(
        cls,
        parsed_rows: tuple[ParsedAllocationRow, ...],
        matching: AllocationMatchingResult,
        *,
        import_id: PydanticObjectId,
        source_file: StoredAllocationFile,
    ) -> list[AllocationImportSourceRow]:
        details: dict[UUID, dict[str, Any]] = {}

        def add_match_details(
            row: ParsedAllocationRow,
            *,
            status: AllocationMatchStatus,
            method: AllocationMatchMethod | None,
            assigned_hall_label: str | None,
            warnings: tuple[AllocationValidationIssue, ...],
            errors: tuple[AllocationValidationIssue, ...],
            department_source_record_ids: tuple[UUID, ...] = (),
        ) -> None:
            detail = details.setdefault(
                row.row_id,
                {
                    "statuses": [],
                    "methods": [],
                    "labels": [],
                    "warnings": [],
                    "errors": [],
                    "department_source_record_ids": set(),
                },
            )
            detail["statuses"].append(status)
            if method is not None:
                detail["methods"].append(method)
            if assigned_hall_label is not None:
                detail["labels"].append(assigned_hall_label)
            detail["warnings"].extend(warnings)
            detail["errors"].extend(errors)
            detail["department_source_record_ids"].update(
                department_source_record_ids
            )

        for subject in matching.department_subjects:
            department_record_ids = tuple(
                dict.fromkeys(
                    row.source_record_id for row in subject.department_rows
                )
            )
            for row in subject.hall_rows:
                add_match_details(
                    row,
                    status=subject.status,
                    method=subject.matching_method,
                    assigned_hall_label=subject.assigned_hall_label,
                    warnings=subject.validation_warnings,
                    errors=subject.validation_errors,
                    department_source_record_ids=department_record_ids,
                )

        for unmatched in matching.unmatched_hall_records:
            for row in unmatched.hall_rows:
                add_match_details(
                    row,
                    status=AllocationMatchStatus.MATCH_ERROR,
                    method=None,
                    assigned_hall_label=None,
                    warnings=unmatched.validation_warnings,
                    errors=unmatched.validation_errors,
                )

        source_rows = []
        for parsed in parsed_rows:
            detail = details.get(parsed.row_id)
            if detail is None:
                errors = (
                    AllocationValidationIssue(
                        code="hall_source_not_accounted_for",
                        severity=AllocationIssueSeverity.ERROR,
                        message="The Hall Allocation source row was not represented by the matching result.",
                        field_path="source_record_id",
                    ),
                )
                status = AllocationMatchStatus.MATCH_ERROR
                method = None
                assigned_hall_label = None
                warnings = ()
                department_record_ids: tuple[UUID, ...] = ()
            else:
                errors = cls._unique_validation_issues(detail["errors"])
                warnings = cls._unique_validation_issues(detail["warnings"])
                statuses = set(detail["statuses"])
                status = (
                    AllocationMatchStatus.MATCH_ERROR
                    if errors or len(statuses) != 1
                    else next(iter(statuses))
                )
                methods = set(detail["methods"])
                method = (
                    next(iter(methods))
                    if len(methods) == 1
                    and status != AllocationMatchStatus.MATCH_ERROR
                    else None
                )
                labels = set(detail["labels"])
                assigned_hall_label = (
                    next(iter(labels))
                    if len(labels) == 1 and status != AllocationMatchStatus.MATCH_ERROR
                    else None
                )
                department_record_ids = tuple(
                    sorted(detail["department_source_record_ids"], key=str)
                )
            source_rows.append(
                AllocationImportSourceRow(
                    import_id=import_id,
                    source_role=source_file.source_role,
                    source_file_sha256=source_file.sha256,
                    source_filename=source_file.original_filename,
                    row_id=parsed.row_id,
                    source_record_id=parsed.source_record_id,
                    source_sheet=parsed.source_sheet,
                    source_row=parsed.source_row,
                    raw_extracted_values=parsed.raw_extracted_values,
                    normalized_values=parsed.normalized_values,
                    validation_issues=parsed.validation_issues,
                    matching_status=status,
                    matching_method=method,
                    assigned_hall_label=assigned_hall_label,
                    matching_warnings=warnings,
                    matching_errors=errors,
                    related_department_source_record_ids=department_record_ids,
                )
            )
        return source_rows

    @staticmethod
    def _unique_validation_issues(
        issues: list[AllocationValidationIssue],
    ) -> tuple[AllocationValidationIssue, ...]:
        unique: dict[
            tuple[str, str, str | None, str],
            AllocationValidationIssue,
        ] = {}
        for issue in issues:
            key = (
                issue.code,
                issue.severity.value,
                issue.field_path,
                issue.message,
            )
            unique.setdefault(key, issue)
        return tuple(unique.values())

    @staticmethod
    def _build_revision(
        *,
        import_id: PydanticObjectId,
        revision_id: PydanticObjectId,
        revision_number: int,
        rows: list[AllocationDraftRow],
        source_content_sha256: str | None = None,
    ) -> AllocationDraftRevision:
        content_sha256 = compute_allocation_draft_content_sha256(
            rows,
            source_content_sha256=source_content_sha256,
        )
        return AllocationDraftRevision(
            id=revision_id,
            import_id=import_id,
            revision=revision_number,
            status=AllocationDraftRevisionStatus.DRAFT,
            row_count=len(rows),
            content_sha256=content_sha256,
        )

    @staticmethod
    def _remaining_issues(
        row: AllocationDraftRow,
        changes: dict[str, object],
    ) -> tuple[AllocationValidationIssue, ...]:
        changed_fields = set(changes)
        if "fixed_start_minute" in changed_fields:
            changed_fields.add("start_time")
        if "fixed_end_minute" in changed_fields:
            changed_fields.add("end_time")
        issues = [
            issue
            for issue in row.validation_issues
            if not (
                issue.field_path in changed_fields
                or issue.code == "incomplete_allocation_row"
            )
        ]
        if not row.course_name and not row.course_code and not row.teacher_labels:
            issues.append(
                AllocationValidationIssue(
                    code="incomplete_allocation_row",
                    severity=AllocationIssueSeverity.WARNING,
                    message=(
                        "This row has no course or teacher value to identify "
                        "the allocation."
                    ),
                )
            )
        elif not row.course_name or not row.course_code or not row.teacher_labels:
            missing = [
                label
                for label, value in (
                    ("course name", row.course_name),
                    ("course code", row.course_code),
                    ("teacher", row.teacher_labels),
                )
                if not value
            ]
            issues.append(
                AllocationValidationIssue(
                    code="incomplete_allocation_row",
                    severity=AllocationIssueSeverity.WARNING,
                    message="Missing " + ", ".join(missing) + ".",
                )
            )
        return tuple(issues)

    @staticmethod
    def _normalize_editable_values(
        values: dict[str, object],
    ) -> dict[str, object]:
        for field_name in (
            "teacher_ids",
            "teacher_labels",
            "general_room_ids",
            "entity_mappings",
        ):
            if field_name in values and values[field_name] is None:
                values[field_name] = ()
        if "room_requirements" in values and values["room_requirements"] is None:
            values["room_requirements"] = AllocationRoomRequirements()
        return values

    @staticmethod
    def _import_response(
        document: TimetableImport,
        *,
        current_revision: int | None,
    ) -> AllocationImportResponse:
        return AllocationImportResponse(
            id=document.id,
            status=document.status,
            source_format=document.source_format,
            content_sha256=document.content_sha256,
            original_filename=document.original_filename,
            file_size_bytes=document.file_size_bytes,
            department_id=document.department_id,
            academic_term_id=document.academic_term_id,
            parser_version=document.parser_version,
            row_counts=document.row_counts,
            parser_warnings=document.parser_warnings,
            created_at=document.created_at,
            current_revision=current_revision,
        )

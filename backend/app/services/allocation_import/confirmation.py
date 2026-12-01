"""Validation and atomic persistence for confirmed allocation snapshots."""

import logging
from collections import defaultdict
from typing import Any
from uuid import UUID

from beanie import PydanticObjectId
from beanie.exceptions import CollectionWasNotInitialized
from pymongo.errors import DuplicateKeyError, OperationFailure, PyMongoError
from pydantic import ValidationError

from app.core.exceptions import (
    AllocationImportServiceError,
    DatabaseConnectionError,
)
from app.models.base import ActiveStatus
from app.models.catalog import (
    AcademicTerm,
    Course,
    CourseOffering,
    Department,
    Faculty,
    Program,
    Room,
    Section,
    SharedResource,
)
from app.models.imports import (
    AllocationDraftRevision,
    AllocationDraftRevisionStatus,
    AllocationDraftRow,
    AllocationIssueSeverity,
    AllocationScopeRevision,
    ConfirmedAllocationRow,
    ConfirmedAllocationRowData,
    ConfirmedAllocationSnapshot,
    ExternalEntityType,
    TimetableImport,
    compute_allocation_draft_content_sha256,
    compute_allocation_source_content_sha256,
)
from app.models.timetable import Timetable
from app.models.validation import ValidationScopeRevision
from app.schemas.allocation_import import (
    AllocationConfirmationIssue,
    AllocationConfirmationRequest,
    AllocationConfirmationResponse,
    AllocationDraftValidationResponse,
    ConfirmedAllocationRowResponse,
    ConfirmedAllocationSnapshotSummary,
    ConfirmedAllocationSnapshotResponse,
)
from app.services.references import (
    InvalidDocumentRelationshipError,
    MissingDocumentReferenceError,
    validate_allocation_persistence_operation,
    validate_confirmed_allocation_snapshot_rows,
    validate_document_references,
)
from app.services.scope_keys import (
    catalog_collection_scope_key,
    faculty_availability_default_scope_key,
)

logger = logging.getLogger(__name__)

_MAPPING_TARGETS = {
    ExternalEntityType.DEPARTMENT: Department,
    ExternalEntityType.PROGRAM: Program,
    ExternalEntityType.SECTION: Section,
    ExternalEntityType.COURSE: Course,
    ExternalEntityType.COURSE_OFFERING: CourseOffering,
    ExternalEntityType.FACULTY: Faculty,
    ExternalEntityType.ROOM: Room,
    ExternalEntityType.SHARED_RESOURCE: SharedResource,
    ExternalEntityType.TIMETABLE: Timetable,
}

_REVISION_COLLECTIONS = (
    Department,
    SharedResource,
    AcademicTerm,
    Program,
    Section,
    Course,
    CourseOffering,
    Faculty,
    Room,
)
_POLICY_COLLECTIONS = (
    "room_allocations",
    "faculty_availability",
    "scheduling_constraints",
)
_MAX_SNAPSHOT_OFFSET = 100_000


class AllocationConfirmationService:
    """Owns validation and all writes to confirmed allocation collections."""

    def __init__(self, database_manager: Any) -> None:
        self.database_manager = database_manager

    async def validate_draft(
        self,
        import_id: PydanticObjectId,
        request: AllocationConfirmationRequest,
    ) -> AllocationDraftValidationResponse:
        try:
            async with self.database_manager.client.start_session() as session:
                async with await session.start_transaction():
                    import_document, revision = await self._load_current(
                        import_id,
                        request.expected_revision,
                        session=session,
                    )
                    if revision.status not in (
                        AllocationDraftRevisionStatus.DRAFT,
                        AllocationDraftRevisionStatus.VALIDATED,
                    ):
                        raise AllocationImportServiceError(
                            409,
                            "Only the current editable draft can be validated.",
                        )
                    rows = await self._load_draft_rows(
                        import_id,
                        revision.id,
                        session=session,
                    )
                    errors = await self._validate_draft(
                        import_document,
                        revision,
                        rows,
                        request,
                        session=session,
                    )
                    return AllocationDraftValidationResponse(
                        import_id=import_id,
                        current_revision=revision.revision,
                        valid=not errors,
                        errors=errors,
                    )
        except AllocationImportServiceError:
            raise
        except ValidationError as exc:
            raise AllocationImportServiceError(
                503,
                "The stored allocation draft failed model validation.",
            ) from exc
        except (
            DatabaseConnectionError,
            PyMongoError,
            CollectionWasNotInitialized,
            NotImplementedError,
        ) as exc:
            logger.error(
                "Allocation confirmation validation failed (%s)",
                type(exc).__name__,
            )
            raise AllocationImportServiceError(
                503,
                "The allocation draft could not be validated.",
            ) from exc

    async def confirm(
        self,
        import_id: PydanticObjectId,
        request: AllocationConfirmationRequest,
    ) -> AllocationConfirmationResponse:
        try:
            async with self.database_manager.client.start_session() as session:
                async with await session.start_transaction():
                    import_document, revision = await self._load_current(
                        import_id,
                        request.expected_revision,
                        session=session,
                    )
                    if revision.status == AllocationDraftRevisionStatus.CONFIRMED:
                        snapshot = await self._snapshot_for_draft(
                            revision.id,
                            session=session,
                        )
                        if snapshot is None:
                            raise AllocationImportServiceError(
                                503,
                                "The confirmed draft has no snapshot record.",
                            )
                        if not self._same_confirmation_policy(
                            snapshot,
                            request,
                        ):
                            raise AllocationImportServiceError(
                                409,
                                "This draft revision was already confirmed with different scheduling settings.",
                            )
                        await validate_document_references(
                            snapshot,
                            session=session,
                        )
                        await self._verify_snapshot(snapshot, session=session)
                        return AllocationConfirmationResponse.model_validate(
                            snapshot
                        )
                    if revision.status not in (
                        AllocationDraftRevisionStatus.DRAFT,
                        AllocationDraftRevisionStatus.VALIDATED,
                    ):
                        raise AllocationImportServiceError(
                            409,
                            "Only the current editable draft can be confirmed.",
                        )

                    rows = await self._load_draft_rows(
                        import_id,
                        revision.id,
                        session=session,
                    )
                    errors = await self._validate_draft(
                        import_document,
                        revision,
                        rows,
                        request,
                        session=session,
                    )
                    if errors:
                        raise AllocationImportServiceError(
                            422,
                            "The allocation draft has validation errors.",
                            errors=[
                                issue.model_dump(mode="json")
                                for issue in errors
                            ],
                        )

                    row_data = tuple(
                        ConfirmedAllocationRowData.from_draft_row(row)
                        for row in rows
                    )
                    latest_snapshot = await self._latest_snapshot(
                        import_id,
                        session=session,
                    )
                    snapshot = ConfirmedAllocationSnapshot.build_for_rows(
                        id=PydanticObjectId(),
                        import_id=import_id,
                        draft_revision_id=revision.id,
                        department_id=import_document.department_id,
                        academic_term_id=import_document.academic_term_id,
                        snapshot_revision=(
                            latest_snapshot.snapshot_revision + 1
                            if latest_snapshot is not None
                            else 1
                        ),
                        semester_off_day_preferences=(
                            request.semester_off_day_preferences
                        ),
                        working_weekdays=request.working_weekdays,
                        catalog_scope_revisions=await self._capture_scope_revisions(
                            session=session,
                        ),
                        rows=row_data,
                    )
                    confirmed_rows = [
                        ConfirmedAllocationRow(
                            snapshot_id=snapshot.id,
                            data=data,
                        )
                        for data in row_data
                    ]

                    validate_allocation_persistence_operation(
                        snapshot, "insert"
                    )
                    await validate_document_references(
                        snapshot,
                        session=session,
                    )
                    await snapshot.insert(session=session)
                    for confirmed_row in confirmed_rows:
                        validate_allocation_persistence_operation(
                            confirmed_row,
                            "insert",
                        )
                    await ConfirmedAllocationRow.insert_many(
                        confirmed_rows,
                        session=session,
                    )
                    await validate_confirmed_allocation_snapshot_rows(
                        snapshot,
                        session=session,
                    )

                    result = await AllocationDraftRevision.get_pymongo_collection().update_one(
                        {
                            "_id": revision.id,
                            "revision": revision.revision,
                            "status": revision.status,
                        },
                        {
                            "$set": {
                                "status": AllocationDraftRevisionStatus.CONFIRMED
                            }
                        },
                        session=session,
                    )
                    if result.matched_count != 1:
                        raise AllocationImportServiceError(
                            409,
                            "The allocation draft was confirmed concurrently.",
                        )
                    return AllocationConfirmationResponse.model_validate(
                        snapshot
                    )
        except AllocationImportServiceError:
            raise
        except DuplicateKeyError as exc:
            raise AllocationImportServiceError(
                409,
                "The allocation draft was confirmed concurrently or already has a snapshot.",
            ) from exc
        except OperationFailure as exc:
            if exc.code in (112, 251):
                raise AllocationImportServiceError(
                    409,
                    "The allocation draft was confirmed concurrently. Reload and retry.",
                ) from exc
            logger.error(
                "Allocation confirmation transaction failed (%s)",
                type(exc).__name__,
            )
            raise AllocationImportServiceError(
                503,
                "The allocation snapshot could not be confirmed.",
            ) from exc
        except MissingDocumentReferenceError as exc:
            raise AllocationImportServiceError(
                422,
                "A required catalog reference changed or is invalid.",
            ) from exc
        except InvalidDocumentRelationshipError as exc:
            raise AllocationImportServiceError(
                503,
                "The confirmed snapshot failed persisted integrity verification.",
            ) from exc
        except ValidationError as exc:
            raise AllocationImportServiceError(
                422,
                "The confirmed allocation payload failed model validation.",
            ) from exc
        except (
            DatabaseConnectionError,
            PyMongoError,
            CollectionWasNotInitialized,
            NotImplementedError,
        ) as exc:
            logger.error(
                "Allocation confirmation persistence failed (%s)",
                type(exc).__name__,
            )
            raise AllocationImportServiceError(
                503,
                "The allocation snapshot could not be confirmed.",
            ) from exc

    async def get_confirmed_snapshot(
        self,
        import_id: PydanticObjectId,
        *,
        snapshot_revision: int | None,
        page: int,
        page_size: int,
    ) -> ConfirmedAllocationSnapshotResponse:
        if (page - 1) * page_size > _MAX_SNAPSHOT_OFFSET:
            raise AllocationImportServiceError(
                422,
                "Requested snapshot page exceeds the maximum offset.",
            )
        try:
            async with self.database_manager.client.start_session() as session:
                async with await session.start_transaction():
                    import_record = await TimetableImport.get_pymongo_collection().find_one(
                        {"_id": import_id},
                        session=session,
                    )
                    if import_record is None:
                        raise AllocationImportServiceError(
                            404,
                            "Allocation import not found.",
                        )
                    query: dict[str, object] = {"import_id": import_id}
                    if snapshot_revision is not None:
                        query["snapshot_revision"] = snapshot_revision
                    snapshot_record = await (
                        ConfirmedAllocationSnapshot.get_pymongo_collection()
                    ).find_one(
                        query,
                        sort=[("snapshot_revision", -1)],
                        session=session,
                    )
                    if snapshot_record is None:
                        raise AllocationImportServiceError(
                            404,
                            "No confirmed allocation snapshot exists for this import.",
                        )
                    snapshot = ConfirmedAllocationSnapshot.model_validate(
                        snapshot_record
                    )
                    revision_record = await (
                        AllocationDraftRevision.get_pymongo_collection()
                    ).find_one(
                        {"_id": snapshot.draft_revision_id},
                        session=session,
                    )
                    if (
                        revision_record is None
                        or revision_record.get("status")
                        != AllocationDraftRevisionStatus.CONFIRMED
                    ):
                        raise AllocationImportServiceError(
                            404,
                            "No complete confirmed allocation snapshot exists for this import.",
                        )
                    await validate_document_references(
                        snapshot,
                        session=session,
                    )
                    await self._verify_snapshot(snapshot, session=session)
                    cursor = (
                        ConfirmedAllocationRow.get_pymongo_collection()
                        .find(
                            {"snapshot_id": snapshot.id},
                            session=session,
                        )
                        .sort([("data.row_id", 1)])
                        .skip((page - 1) * page_size)
                        .limit(page_size)
                    )
                    row_records = await cursor.to_list(length=page_size)
                    summary = ConfirmedAllocationSnapshotSummary.model_validate(
                        snapshot
                    )
                    return ConfirmedAllocationSnapshotResponse(
                        **summary.model_dump(),
                        items=[
                            ConfirmedAllocationRowResponse(
                                id=record["_id"],
                                snapshot_id=record["snapshot_id"],
                                data=record["data"],
                            )
                            for record in row_records
                        ],
                        total=snapshot.row_count,
                        page=page,
                        page_size=page_size,
                    )
        except AllocationImportServiceError:
            raise
        except (
            InvalidDocumentRelationshipError,
            MissingDocumentReferenceError,
        ) as exc:
            logger.error(
                "Confirmed allocation integrity verification failed (%s)",
                type(exc).__name__,
            )
            raise AllocationImportServiceError(
                503,
                "The confirmed allocation snapshot failed integrity verification.",
            ) from exc
        except (ValidationError, ValueError) as exc:
            logger.error(
                "Confirmed allocation data validation failed (%s)",
                type(exc).__name__,
            )
            raise AllocationImportServiceError(
                503,
                "The confirmed allocation snapshot failed integrity verification.",
            ) from exc
        except (
            DatabaseConnectionError,
            PyMongoError,
            CollectionWasNotInitialized,
            NotImplementedError,
        ) as exc:
            logger.error(
                "Confirmed allocation retrieval failed (%s)",
                type(exc).__name__,
            )
            raise AllocationImportServiceError(
                503,
                "The confirmed allocation snapshot could not be loaded.",
            ) from exc

    async def _load_current(
        self,
        import_id: PydanticObjectId,
        expected_revision: int,
        *,
        session: Any,
    ) -> tuple[TimetableImport, AllocationDraftRevision]:
        import_record = await TimetableImport.get_pymongo_collection().find_one(
            {"_id": import_id},
            session=session,
        )
        if import_record is None:
            raise AllocationImportServiceError(404, "Allocation import not found.")
        revision_record = await AllocationDraftRevision.get_pymongo_collection().find_one(
            {"import_id": import_id},
            sort=[("revision", -1)],
            session=session,
        )
        if revision_record is None:
            raise AllocationImportServiceError(
                404,
                "No draft revision exists for this import.",
            )
        import_document = TimetableImport.model_validate(import_record)
        revision = AllocationDraftRevision.model_validate(revision_record)
        if revision.revision != expected_revision:
            raise AllocationImportServiceError(
                409,
                "The draft has changed. Reload the latest revision and retry.",
            )
        return import_document, revision

    async def _load_draft_rows(
        self,
        import_id: PydanticObjectId,
        revision_id: PydanticObjectId,
        *,
        session: Any,
    ) -> list[AllocationDraftRow]:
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
        records = await cursor.to_list(length=None)
        return [
            AllocationDraftRow.model_validate(record)
            for record in records
        ]

    async def _validate_draft(
        self,
        import_document: TimetableImport,
        revision: AllocationDraftRevision,
        rows: list[AllocationDraftRow],
        request: AllocationConfirmationRequest,
        *,
        session: Any,
    ) -> list[AllocationConfirmationIssue]:
        errors: list[AllocationConfirmationIssue] = []
        if import_document.department_id is None:
            errors.append(
                self._issue(
                    "department_mapping_required",
                    "A canonical department is required.",
                    "department_id",
                )
            )
        if import_document.academic_term_id is None:
            errors.append(
                self._issue(
                    "academic_term_mapping_required",
                    "A canonical academic term is required.",
                    "academic_term_id",
                )
            )
        if not rows:
            errors.append(
                self._issue(
                    "allocation_rows_required",
                    "At least one allocation row is required.",
                    "rows",
                )
            )
        if len(rows) != revision.row_count:
            errors.append(
                self._issue(
                    "draft_row_count_mismatch",
                    "Persisted draft rows do not match the revision row count.",
                    "row_count",
                )
            )
        if rows and len({row.general_room_ids for row in rows}) > 1:
            errors.append(
                self._issue(
                    "general_room_settings_inconsistent",
                    "General candidate rooms must be consistent across the allocation draft.",
                    "general_room_ids",
                )
            )
        try:
            source_content_sha256 = None
            if import_document.source_files:
                source_content_sha256 = compute_allocation_source_content_sha256(
                    import_document.source_files
                )
                if source_content_sha256 != import_document.content_sha256.lower():
                    errors.append(
                        self._issue(
                            "source_content_hash_mismatch",
                            "The stored source-file manifest does not match the import content hash.",
                            "source_files",
                        )
                    )
            if (
                compute_allocation_draft_content_sha256(
                    rows,
                    source_content_sha256=source_content_sha256,
                )
                != revision.content_sha256.lower()
            ):
                errors.append(
                    self._issue(
                        "draft_content_hash_mismatch",
                        "Persisted draft rows do not match the revision content hash.",
                        "content_sha256",
                    )
                )
        except (TypeError, ValueError):
            errors.append(
                self._issue(
                    "draft_content_not_canonical",
                    "Draft data cannot be serialized as canonical allocation content.",
                    "rows",
                )
            )

        seen_ids: set[UUID] = set()
        for row in rows:
            if row.row_id in seen_ids:
                errors.append(
                    self._row_issue(
                        row,
                        "duplicate_row_identity",
                        "Draft row identities must be unique.",
                        "row_id",
                    )
                )
            seen_ids.add(row.row_id)
            if (
                row.import_id != import_document.id
                or row.draft_revision_id != revision.id
            ):
                errors.append(
                    self._row_issue(
                        row,
                        "draft_row_ownership_mismatch",
                        "The row does not belong to this exact import revision.",
                        "draft_revision_id",
                    )
                )
            if row.department_id != import_document.department_id:
                errors.append(
                    self._row_issue(
                        row,
                        "department_mismatch",
                        "The row department must match the import department.",
                        "department_id",
                    )
                )
            if row.academic_term_id != import_document.academic_term_id:
                errors.append(
                    self._row_issue(
                        row,
                        "academic_term_mismatch",
                        "The row academic term must match the import term.",
                        "academic_term_id",
                    )
                )
            self._validate_row_fields(row, errors)
            self._validate_row_mappings(
                row,
                import_document,
                errors,
            )

        semesters = {row.semester_number for row in rows}
        preference_semesters = {
            item.semester_number
            for item in request.semester_off_day_preferences
        }
        if semesters != preference_semesters:
            errors.append(
                self._issue(
                    "semester_off_day_preferences_mismatch",
                    "Provide exactly one off-day count for every semester in the draft.",
                    "semester_off_day_preferences",
                )
            )
        if any(
            item.off_days > len(request.working_weekdays)
            for item in request.semester_off_day_preferences
        ):
            errors.append(
                self._issue(
                    "off_day_count_exceeds_working_days",
                    "A semester's off-day count cannot exceed the configured working weekdays.",
                    "semester_off_day_preferences",
                )
            )

        catalog = await self._load_catalog_context(
            import_document,
            rows,
            session=session,
        )
        self._validate_catalog_context(
            import_document,
            rows,
            catalog,
            errors,
        )
        return errors

    @staticmethod
    def _validate_row_fields(
        row: AllocationDraftRow,
        errors: list[AllocationConfirmationIssue],
    ) -> None:
        required = (
            ("program_id", row.program_id),
            ("section_id", row.section_id),
            ("course_id", row.course_id),
            ("semester_number", row.semester_number),
            ("teacher_ids", row.teacher_ids),
            ("course_credit_hours", row.course_credit_hours),
            ("component_credit_hours", row.component_credit_hours),
            ("component_type", row.component_type),
            ("weekly_meetings", row.weekly_meetings),
            ("duration_minutes", row.duration_minutes),
        )
        for field_path, value in required:
            if value is None or value == ():
                errors.append(
                    AllocationConfirmationService._row_issue(
                        row,
                        "required_field_missing",
                        f"{field_path} is required before confirmation.",
                        field_path,
                    )
                )
        if row.course_credit_hours is not None and row.course_credit_hours <= 0:
            errors.append(
                AllocationConfirmationService._row_issue(
                    row,
                    "invalid_course_credit_hours",
                    "Course credit hours must be greater than zero.",
                    "course_credit_hours",
                )
            )
        if (
            row.component_credit_hours is not None
            and row.component_credit_hours <= 0
        ):
            errors.append(
                AllocationConfirmationService._row_issue(
                    row,
                    "invalid_component_credit_hours",
                    "Component credit hours must be greater than zero.",
                    "component_credit_hours",
                )
            )
        if row.weekly_meetings is not None and row.weekly_meetings <= 0:
            errors.append(
                AllocationConfirmationService._row_issue(
                    row,
                    "invalid_weekly_meetings",
                    "Weekly meeting count must be greater than zero.",
                    "weekly_meetings",
                )
            )
        if row.duration_minutes is not None and row.duration_minutes <= 0:
            errors.append(
                AllocationConfirmationService._row_issue(
                    row,
                    "invalid_duration",
                    "Meeting duration must be greater than zero.",
                    "duration_minutes",
                )
            )
        if row.teacher_ids and len(row.teacher_ids) != len(set(row.teacher_ids)):
            errors.append(
                AllocationConfirmationService._row_issue(
                    row,
                    "duplicate_instructor",
                    "Instructor IDs must not contain duplicates.",
                    "teacher_ids",
                )
            )
        if len(row.general_room_ids) != len(set(row.general_room_ids)):
            errors.append(
                AllocationConfirmationService._row_issue(
                    row,
                    "duplicate_general_room",
                    "General candidate rooms must not contain duplicates.",
                    "general_room_ids",
                )
            )
        if any(
            issue.severity == AllocationIssueSeverity.ERROR
            for issue in row.validation_issues
        ):
            errors.append(
                AllocationConfirmationService._row_issue(
                    row,
                    "draft_row_has_errors",
                    "Resolve all parser or editing errors before confirmation.",
                    "validation_issues",
                )
            )
        AllocationConfirmationService._append_matching_errors(row, errors)

    @staticmethod
    def _append_matching_errors(
        row: AllocationDraftRow,
        errors: list[AllocationConfirmationIssue],
    ) -> None:
        seen = {
            (
                issue.code,
                issue.message,
                issue.field_path,
                issue.source_sheet,
                issue.source_row,
            )
            for issue in errors
        }
        for matching_error in getattr(row, "matching_errors", ()):
            if matching_error.severity != AllocationIssueSeverity.ERROR:
                continue
            field_path = matching_error.field_path or "matching_errors"
            key = (
                matching_error.code,
                matching_error.message,
                field_path,
                row.source_sheet,
                row.source_row,
            )
            if key in seen:
                continue
            errors.append(
                AllocationConfirmationService._row_issue(
                    row,
                    matching_error.code,
                    matching_error.message,
                    field_path,
                )
            )
            seen.add(key)

    @staticmethod
    def _validate_row_mappings(
        row: AllocationDraftRow,
        import_document: TimetableImport,
        errors: list[AllocationConfirmationIssue],
    ) -> None:
        mappings: dict[ExternalEntityType, list[Any]] = defaultdict(list)
        seen_sources: set[tuple[ExternalEntityType, str]] = set()
        for mapping in row.entity_mappings:
            mappings[mapping.entity_type].append(mapping)
            source_key = (mapping.entity_type, mapping.source_identifier.strip())
            if not mapping.source_identifier.strip():
                errors.append(
                    AllocationConfirmationService._row_issue(
                        row,
                        "mapping_source_required",
                        "Every mapping must preserve a non-empty source identifier.",
                        "entity_mappings",
                    )
                )
            elif source_key in seen_sources:
                errors.append(
                    AllocationConfirmationService._row_issue(
                        row,
                        "duplicate_mapping_source",
                        "A source identifier may appear only once per entity type.",
                        "entity_mappings",
                    )
                )
            seen_sources.add(source_key)

        expected = {
            ExternalEntityType.PROGRAM: row.program_id,
            ExternalEntityType.SECTION: row.section_id,
            ExternalEntityType.COURSE: row.course_id,
            ExternalEntityType.FACULTY: None,
        }
        for entity_type, expected_id in expected.items():
            mapping_items = mappings.get(entity_type, [])
            expected_ids = (
                set(row.teacher_ids)
                if entity_type == ExternalEntityType.FACULTY
                else ({expected_id} if expected_id is not None else set())
            )
            mapped_ids = {item.canonical_id for item in mapping_items}
            if not mapping_items:
                errors.append(
                    AllocationConfirmationService._row_issue(
                        row,
                        "required_mapping_missing",
                        f"A source-to-canonical {entity_type.value} mapping is required.",
                        f"entity_mappings.{entity_type.value}",
                    )
                )
            elif mapped_ids != expected_ids:
                errors.append(
                    AllocationConfirmationService._row_issue(
                        row,
                        "mapping_target_mismatch",
                        f"The {entity_type.value} mapping must match the canonical row reference.",
                        f"entity_mappings.{entity_type.value}",
                    )
                )

        for entity_type, expected_id in (
            (ExternalEntityType.DEPARTMENT, import_document.department_id),
        ):
            if entity_type in mappings and {
                item.canonical_id for item in mappings[entity_type]
            } != ({expected_id} if expected_id is not None else set()):
                errors.append(
                    AllocationConfirmationService._row_issue(
                        row,
                        "mapping_target_mismatch",
                        "The department mapping must match the import department.",
                        "entity_mappings.department",
                    )
                )
        if ExternalEntityType.ROOM in mappings:
            allowed_room_ids = set(row.general_room_ids)
            if row.specific_room_id is not None:
                allowed_room_ids.add(row.specific_room_id)
            if any(
                item.canonical_id not in allowed_room_ids
                for item in mappings[ExternalEntityType.ROOM]
            ):
                errors.append(
                    AllocationConfirmationService._row_issue(
                        row,
                        "room_mapping_target_mismatch",
                        (
                            "Room mapping targets must be selected general rooms "
                            "or the specific room pin."
                        ),
                        "entity_mappings.room",
                    )
                )

    async def _load_catalog_context(
        self,
        import_document: TimetableImport,
        rows: list[AllocationDraftRow],
        *,
        session: Any,
    ) -> dict[type, dict[PydanticObjectId, dict[str, Any]]]:
        identifiers: dict[type, set[PydanticObjectId]] = defaultdict(set)
        if import_document.department_id is not None:
            identifiers[Department].add(import_document.department_id)
        if import_document.academic_term_id is not None:
            identifiers[AcademicTerm].add(import_document.academic_term_id)
        for row in rows:
            for field, model in (
                (row.program_id, Program),
                (row.section_id, Section),
                (row.course_id, Course),
                (row.course_offering_id, CourseOffering),
                (row.specific_room_id, Room),
            ):
                if field is not None:
                    identifiers[model].add(field)
            identifiers[Faculty].update(row.teacher_ids)
            identifiers[Room].update(row.general_room_ids)
            for mapping in row.entity_mappings:
                target = _MAPPING_TARGETS.get(mapping.entity_type)
                if target is not None:
                    identifiers[target].add(mapping.canonical_id)

        catalog: dict[type, dict[PydanticObjectId, dict[str, Any]]] = {}
        for model, model_ids in identifiers.items():
            cursor = model.get_pymongo_collection().find(
                {"_id": {"$in": list(model_ids)}},
                session=session,
            )
            records = await cursor.to_list(length=len(model_ids))
            catalog[model] = {record["_id"]: record for record in records}
        return catalog

    def _validate_catalog_context(
        self,
        import_document: TimetableImport,
        rows: list[AllocationDraftRow],
        catalog: dict[type, dict[PydanticObjectId, dict[str, Any]]],
        errors: list[AllocationConfirmationIssue],
    ) -> None:
        department = self._record(
            catalog,
            Department,
            import_document.department_id,
        )
        if department is None:
            errors.append(
                self._issue(
                    "department_not_found",
                    "The selected department does not exist.",
                    "department_id",
                )
            )
        elif not department.get("is_active", False):
            errors.append(
                self._issue(
                    "department_inactive",
                    "The selected department is inactive.",
                    "department_id",
                )
            )
        if (
            self._record(
                catalog,
                AcademicTerm,
                import_document.academic_term_id,
            )
            is None
        ):
            errors.append(
                self._issue(
                    "academic_term_not_found",
                    "The selected academic term does not exist.",
                    "academic_term_id",
                )
            )

        for row in rows:
            program = self._record(catalog, Program, row.program_id)
            section = self._record(catalog, Section, row.section_id)
            course = self._record(catalog, Course, row.course_id)
            offering = self._record(
                catalog,
                CourseOffering,
                row.course_offering_id,
            )
            if row.program_id is not None:
                if program is None:
                    errors.append(
                        self._row_issue(
                            row,
                            "program_not_found",
                            "Program does not exist.",
                            "program_id",
                        )
                    )
                elif not program.get("is_active", False):
                    errors.append(
                        self._row_issue(
                            row,
                            "program_inactive",
                            "Program is inactive.",
                            "program_id",
                        )
                    )
                elif (
                    import_document.department_id is not None
                    and program.get("department_id") != import_document.department_id
                ):
                    errors.append(
                        self._row_issue(
                            row,
                            "program_department_mismatch",
                            "Program does not belong to the import department.",
                            "program_id",
                        )
                    )
            if row.section_id is not None:
                if section is None:
                    errors.append(
                        self._row_issue(
                            row,
                            "section_not_found",
                            "Section does not exist.",
                            "section_id",
                        )
                    )
                else:
                    if not section.get("is_active", False):
                        errors.append(
                            self._row_issue(
                                row,
                                "section_inactive",
                                "Section is inactive.",
                                "section_id",
                            )
                        )
                    if (
                        row.program_id is not None
                        and section.get("program_id") != row.program_id
                    ):
                        errors.append(
                            self._row_issue(
                                row,
                                "section_program_mismatch",
                                "Section does not belong to the selected program.",
                                "section_id",
                            )
                        )
                    if (
                        row.academic_term_id is not None
                        and section.get("academic_term_id")
                        != row.academic_term_id
                    ):
                        errors.append(
                            self._row_issue(
                                row,
                                "section_term_mismatch",
                                "Section does not belong to the selected academic term.",
                                "section_id",
                            )
                        )
                    if (
                        row.semester_number is not None
                        and section.get("semester_number")
                        != row.semester_number
                    ):
                        errors.append(
                            self._row_issue(
                                row,
                                "section_semester_mismatch",
                                "Semester does not match the selected section.",
                                "semester_number",
                            )
                        )
            if row.course_id is not None:
                if course is None:
                    errors.append(
                        self._row_issue(
                            row,
                            "course_not_found",
                            "Course does not exist.",
                            "course_id",
                        )
                    )
                elif not course.get("is_active", False):
                    errors.append(
                        self._row_issue(
                            row,
                            "course_inactive",
                            "Course is inactive.",
                            "course_id",
                        )
                    )
            if row.course_offering_id is not None:
                if offering is None:
                    errors.append(
                        self._row_issue(
                            row,
                            "course_offering_not_found",
                            "Course offering does not exist.",
                            "course_offering_id",
                        )
                    )
                else:
                    if offering.get("status") != ActiveStatus.ACTIVE:
                        errors.append(
                            self._row_issue(
                                row,
                                "course_offering_inactive",
                                "Course offering is inactive.",
                                "course_offering_id",
                            )
                        )
                    if (
                        row.section_id is not None
                        and offering.get("section_id") != row.section_id
                    ):
                        errors.append(
                            self._row_issue(
                                row,
                                "offering_section_mismatch",
                                "Course offering does not belong to the selected section.",
                                "course_offering_id",
                            )
                        )
                    if (
                        row.course_id is not None
                        and offering.get("course_id") != row.course_id
                    ):
                        errors.append(
                            self._row_issue(
                                row,
                                "offering_course_mismatch",
                                "Course offering does not match the selected course.",
                                "course_offering_id",
                            )
                        )
                    offering_instructors = set(
                        offering.get("instructor_ids", [])
                    )
                    if (
                        offering_instructors
                        and not set(row.teacher_ids).issubset(
                            offering_instructors
                        )
                    ):
                        errors.append(
                            self._row_issue(
                                row,
                                "offering_instructor_mismatch",
                                (
                                    "Mapped instructors are not assigned to "
                                    "the selected course offering."
                                ),
                                "teacher_ids",
                            )
                        )
            for teacher_id in row.teacher_ids:
                faculty = self._record(catalog, Faculty, teacher_id)
                if faculty is None:
                    errors.append(
                        self._row_issue(
                            row,
                            "instructor_not_found",
                            f"Instructor {teacher_id} does not exist.",
                            "teacher_ids",
                        )
                    )
                elif not faculty.get("is_active", False):
                    errors.append(
                        self._row_issue(
                            row,
                            "instructor_inactive",
                            f"Instructor {teacher_id} is inactive.",
                            "teacher_ids",
                        )
                    )
            room_ids = list(row.general_room_ids)
            if row.specific_room_id is not None:
                room_ids.append(row.specific_room_id)
            for room_id in set(room_ids):
                room = self._record(catalog, Room, room_id)
                field_path = (
                    "specific_room_id"
                    if room_id == row.specific_room_id
                    else "general_room_ids"
                )
                if room is None:
                    errors.append(
                        self._row_issue(
                            row,
                            "room_not_found",
                            f"Room {room_id} does not exist.",
                            field_path,
                        )
                    )
                elif not room.get("is_active", False):
                    errors.append(
                        self._row_issue(
                            row,
                            "room_inactive",
                            f"Room {room_id} is inactive.",
                            field_path,
                        )
                    )

            for mapping in row.entity_mappings:
                target = _MAPPING_TARGETS.get(mapping.entity_type)
                if target is None or self._record(
                    catalog,
                    target,
                    mapping.canonical_id,
                ) is None:
                    errors.append(
                        self._row_issue(
                            row,
                            "mapping_target_not_found",
                            f"Mapped {mapping.entity_type.value} does not exist.",
                            "entity_mappings",
                        )
                    )

    async def _capture_scope_revisions(
        self,
        *,
        session: Any,
    ) -> tuple[AllocationScopeRevision, ...]:
        scope_keys = {
            catalog_collection_scope_key(model.Settings.name)
            for model in (*_REVISION_COLLECTIONS,)
        }
        scope_keys.update(
            catalog_collection_scope_key(name)
            for name in _POLICY_COLLECTIONS
        )
        scope_keys.add(faculty_availability_default_scope_key())

        cursor = ValidationScopeRevision.get_pymongo_collection().find(
            {"scope_key": {"$in": sorted(scope_keys)}},
            session=session,
        )
        records = await cursor.to_list(length=len(scope_keys))
        existing = {record["scope_key"]: record for record in records}
        return tuple(
            AllocationScopeRevision(
                scope_key=scope_key,
                revision=existing.get(scope_key, {}).get("revision", 0),
                fencing_token=existing.get(scope_key, {}).get(
                    "fencing_token", 0
                ),
            )
            for scope_key in sorted(scope_keys)
        )

    async def _snapshot_for_draft(
        self,
        draft_revision_id: PydanticObjectId,
        *,
        session: Any,
    ) -> ConfirmedAllocationSnapshot | None:
        record = await ConfirmedAllocationSnapshot.get_pymongo_collection().find_one(
            {"draft_revision_id": draft_revision_id},
            session=session,
        )
        return (
            ConfirmedAllocationSnapshot.model_validate(record)
            if record is not None
            else None
        )

    async def _latest_snapshot(
        self,
        import_id: PydanticObjectId,
        *,
        session: Any,
    ) -> ConfirmedAllocationSnapshot | None:
        record = await ConfirmedAllocationSnapshot.get_pymongo_collection().find_one(
            {"import_id": import_id},
            sort=[("snapshot_revision", -1)],
            session=session,
        )
        return (
            ConfirmedAllocationSnapshot.model_validate(record)
            if record is not None
            else None
        )

    @staticmethod
    async def _verify_snapshot(
        snapshot: ConfirmedAllocationSnapshot,
        *,
        session: Any | None = None,
    ) -> None:
        await validate_confirmed_allocation_snapshot_rows(
            snapshot,
            session=session,
        )

    @staticmethod
    def _record(
        catalog: dict[type, dict[PydanticObjectId, dict[str, Any]]],
        model: type | None,
        identifier: PydanticObjectId | None,
    ) -> dict[str, Any] | None:
        if model is None or identifier is None:
            return None
        return catalog.get(model, {}).get(identifier)

    @staticmethod
    def _same_confirmation_policy(
        snapshot: ConfirmedAllocationSnapshot,
        request: AllocationConfirmationRequest,
    ) -> bool:
        stored_preferences = {
            item.semester_number: item.off_days
            for item in snapshot.semester_off_day_preferences
        }
        requested_preferences = {
            item.semester_number: item.off_days
            for item in request.semester_off_day_preferences
        }
        return (
            stored_preferences == requested_preferences
            and set(snapshot.working_weekdays)
            == set(request.working_weekdays)
        )

    @staticmethod
    def _issue(
        code: str,
        message: str,
        field_path: str,
    ) -> AllocationConfirmationIssue:
        return AllocationConfirmationIssue(
            code=code,
            message=message,
            field_path=field_path,
        )

    @staticmethod
    def _row_issue(
        row: AllocationDraftRow,
        code: str,
        message: str,
        field_path: str,
    ) -> AllocationConfirmationIssue:
        return AllocationConfirmationIssue(
            code=code,
            message=message,
            field_path=field_path,
            row_id=row.row_id,
            source_sheet=row.source_sheet,
            source_row=row.source_row,
        )

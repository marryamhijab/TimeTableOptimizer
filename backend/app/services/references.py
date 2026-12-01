"""Application-level existence checks for ObjectId document references."""

from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Literal

from beanie import Document, PydanticObjectId

from app.models import (
    AcademicTerm,
    AllocationDraftRevision,
    AllocationDraftRow,
    AllocationImportSourceRow,
    ConfirmedAllocationRow,
    Course,
    CourseOffering,
    ConfirmedAllocationSnapshot,
    Department,
    Faculty,
    FacultyAvailability,
    Program,
    PublicationBatch,
    PublicationBatchItem,
    ResolutionApplication,
    ResolutionApplicationItem,
    ResolutionConflict,
    ResolutionConflictEntry,
    ResolutionOption,
    ResolutionOptionChange,
    ResolutionOptionConflict,
    ResolutionPlan,
    ResolutionPlanConflictChoice,
    ResolutionSession,
    ResolutionSessionTimetable,
    Room,
    RoomAllocation,
    SchedulingConstraint,
    Section,
    SharedResource,
    Timetable,
    TimetableAuditEvent,
    TimetableEditChange,
    TimetableEditSession,
    TimetableEntry,
    TimetableExternalMapping,
    TimetableGenerationRun,
    TimetableImport,
    TimetableVersion,
    TimetableVersionPolicySnapshot,
    ValidationFinding,
    ValidationRun,
    ValidationRunInput,
    ValidationScopeRevision,
    VersionRestorationAttempt,
)
from app.models.imports import verify_confirmed_allocation_content


@dataclass(frozen=True)
class ReferenceRule:
    field_name: str
    target: type[Document]
    many: bool = False


def _rules(*items: tuple[str, type[Document], bool]) -> tuple[ReferenceRule, ...]:
    return tuple(ReferenceRule(field, target, many) for field, target, many in items)


_REFERENCE_RULES: dict[type[Document], tuple[ReferenceRule, ...]] = {
    Program: _rules(("department_id", Department, False)),
    Section: _rules(
        ("program_id", Program, False),
        ("academic_term_id", AcademicTerm, False),
    ),
    CourseOffering: _rules(
        ("section_id", Section, False),
        ("course_id", Course, False),
        ("instructor_ids", Faculty, True),
    ),
    Faculty: _rules(
        ("department_id", Department, False),
        ("eligible_course_ids", Course, True),
    ),
    Room: _rules(("department_id", Department, False)),
    RoomAllocation: _rules(
        ("room_id", Room, False),
        ("academic_term_id", AcademicTerm, False),
        ("department_id", Department, False),
        ("allowed_department_ids", Department, True),
        ("allowed_section_ids", Section, True),
        ("source_import_id", TimetableImport, False),
    ),
    FacultyAvailability: _rules(
        ("faculty_id", Faculty, False),
        ("academic_term_id", AcademicTerm, False),
        ("source_import_id", TimetableImport, False),
    ),
    SchedulingConstraint: _rules(("effective_term_id", AcademicTerm, False)),
    Timetable: _rules(
        ("academic_term_id", AcademicTerm, False),
        ("current_version_id", TimetableVersion, False),
        ("current_publication_batch_id", PublicationBatch, False),
    ),
    TimetableVersion: _rules(
        ("timetable_id", Timetable, False),
        ("parent_version_id", TimetableVersion, False),
        ("source_version_id", TimetableVersion, False),
        ("generation_run_id", TimetableGenerationRun, False),
        ("import_id", TimetableImport, False),
        ("resolution_plan_id", ResolutionPlan, False),
        ("edit_session_id", TimetableEditSession, False),
        ("validation_run_id", ValidationRun, False),
    ),
    TimetableEntry: _rules(
        ("timetable_id", Timetable, False),
        ("version_id", TimetableVersion, False),
        ("course_offering_id", CourseOffering, False),
        ("section_id", Section, False),
        ("faculty_ids", Faculty, True),
        ("room_id", Room, False),
        ("other_resource_ids", SharedResource, True),
    ),
    TimetableVersionPolicySnapshot: _rules(("version_id", TimetableVersion, False)),
    TimetableGenerationRun: _rules(
        ("timetable_id", Timetable, False),
        ("output_version_id", TimetableVersion, False),
    ),
    TimetableEditSession: _rules(
        ("timetable_id", Timetable, False),
        ("base_version_id", TimetableVersion, False),
        ("saved_version_id", TimetableVersion, False),
    ),
    TimetableEditChange: _rules(
        ("edit_session_id", TimetableEditSession, False),
        ("source_entry_id", TimetableEntry, False),
    ),
    TimetableAuditEvent: _rules(
        ("timetable_id", Timetable, False),
        ("previous_version_id", TimetableVersion, False),
        ("new_version_id", TimetableVersion, False),
        ("source_version_id", TimetableVersion, False),
        ("generation_run_id", TimetableGenerationRun, False),
        ("import_id", TimetableImport, False),
        ("edit_session_id", TimetableEditSession, False),
        ("resolution_session_id", ResolutionSession, False),
        ("resolution_plan_id", ResolutionPlan, False),
        ("restoration_attempt_id", VersionRestorationAttempt, False),
        ("publication_batch_id", PublicationBatch, False),
    ),
    VersionRestorationAttempt: _rules(
        ("timetable_id", Timetable, False),
        ("source_version_id", TimetableVersion, False),
        ("expected_current_version_id", TimetableVersion, False),
        ("validation_run_id", ValidationRun, False),
        ("published_version_id", TimetableVersion, False),
    ),
    TimetableImport: _rules(
        ("department_id", Department, False),
        ("academic_term_id", AcademicTerm, False),
        ("timetable_id", Timetable, False),
        ("version_id", TimetableVersion, False),
    ),
    TimetableExternalMapping: _rules(("import_id", TimetableImport, False)),
    AllocationDraftRevision: _rules(("import_id", TimetableImport, False)),
    AllocationImportSourceRow: _rules(("import_id", TimetableImport, False)),
    AllocationDraftRow: _rules(
        ("import_id", TimetableImport, False),
        ("draft_revision_id", AllocationDraftRevision, False),
        ("department_id", Department, False),
        ("academic_term_id", AcademicTerm, False),
        ("program_id", Program, False),
        ("section_id", Section, False),
        ("course_id", Course, False),
        ("course_offering_id", CourseOffering, False),
        ("teacher_ids", Faculty, True),
        ("general_room_ids", Room, True),
        ("specific_room_id", Room, False),
    ),
    ConfirmedAllocationRow: _rules(("snapshot_id", ConfirmedAllocationSnapshot, False)),
    ConfirmedAllocationSnapshot: _rules(
        ("import_id", TimetableImport, False),
        ("draft_revision_id", AllocationDraftRevision, False),
        ("department_id", Department, False),
        ("academic_term_id", AcademicTerm, False),
    ),
    ValidationRunInput: _rules(("validation_run_id", ValidationRun, False)),
    ValidationFinding: _rules(
        ("validation_run_id", ValidationRun, False),
        ("conflict_id", ResolutionConflict, False),
    ),
    ResolutionSessionTimetable: _rules(
        ("session_id", ResolutionSession, False),
        ("timetable_id", Timetable, False),
        ("baseline_version_id", TimetableVersion, False),
        ("academic_term_id", AcademicTerm, False),
    ),
    ResolutionConflict: _rules(("session_id", ResolutionSession, False)),
    ResolutionConflictEntry: _rules(
        ("conflict_id", ResolutionConflict, False),
        ("session_id", ResolutionSession, False),
        ("timetable_id", Timetable, False),
        ("version_id", TimetableVersion, False),
        ("entry_id", TimetableEntry, False),
    ),
    ResolutionOption: _rules(
        ("session_id", ResolutionSession, False),
        ("timetable_id", Timetable, False),
        ("baseline_version_id", TimetableVersion, False),
    ),
    ResolutionOptionConflict: _rules(
        ("option_id", ResolutionOption, False),
        ("conflict_id", ResolutionConflict, False),
    ),
    ResolutionOptionChange: _rules(
        ("option_id", ResolutionOption, False),
        ("source_entry_id", TimetableEntry, False),
        ("new_room_id", Room, False),
        ("new_faculty_ids", Faculty, True),
        ("new_resource_ids", SharedResource, True),
    ),
    ResolutionPlan: _rules(
        ("session_id", ResolutionSession, False),
        ("parent_plan_id", ResolutionPlan, False),
        ("validation_run_id", ValidationRun, False),
    ),
    ResolutionPlanConflictChoice: _rules(
        ("plan_id", ResolutionPlan, False),
        ("conflict_id", ResolutionConflict, False),
        ("option_id", ResolutionOption, False),
    ),
    ResolutionApplication: _rules(
        ("plan_id", ResolutionPlan, False),
        ("validation_run_id", ValidationRun, False),
        ("publication_batch_id", PublicationBatch, False),
    ),
    ResolutionApplicationItem: _rules(
        ("application_id", ResolutionApplication, False),
        ("timetable_id", Timetable, False),
        ("source_version_id", TimetableVersion, False),
        ("new_version_id", TimetableVersion, False),
    ),
    PublicationBatchItem: _rules(
        ("batch_id", PublicationBatch, False),
        ("timetable_id", Timetable, False),
        ("version_id", TimetableVersion, False),
        ("expected_current_version_id", TimetableVersion, False),
    ),
}


class MissingDocumentReferenceError(ValueError):
    """Raised when a document refers to an absent MongoDB record."""


async def validate_document_references(
    document: Document, *, session: Any | None = None
) -> None:
    """Verify all statically declared ObjectId references exist.

    Call this from create/update services after Beanie has initialized. Dynamic
    reference fields are resolved from their discriminator values below.
    """
    references: dict[type[Document], set[PydanticObjectId]] = defaultdict(set)
    rules = list(_REFERENCE_RULES.get(type(document), ()))

    dynamic_target = _dynamic_scope_target(document)
    if dynamic_target is not None:
        rules.append(ReferenceRule("scope_id", dynamic_target))

    dynamic_rules = _dynamic_reference_rules(document)
    rules.extend(dynamic_rules)

    for rule in rules:
        value = getattr(document, rule.field_name, None)
        if value is None:
            continue
        values = value if rule.many else [value]
        references[rule.target].update(item for item in values if item is not None)

    if isinstance(document, AllocationDraftRow):
        for mapping in document.entity_mappings:
            target = _external_entity_target(mapping.entity_type)
            if target is None:
                raise ValueError(
                    f"Unsupported allocation entity type: {mapping.entity_type}"
                )
            references[target].add(mapping.canonical_id)
    elif isinstance(document, ConfirmedAllocationRow):
        data = document.data
        for field_name, target, many in (
            ("department_id", Department, False),
            ("academic_term_id", AcademicTerm, False),
            ("program_id", Program, False),
            ("section_id", Section, False),
            ("course_id", Course, False),
            ("course_offering_id", CourseOffering, False),
            ("teacher_ids", Faculty, True),
            ("general_room_ids", Room, True),
            ("specific_room_id", Room, False),
        ):
            value = getattr(data, field_name)
            if value is not None:
                references[target].update(value if many else [value])
        for mapping in data.entity_mappings:
            target = _external_entity_target(mapping.entity_type)
            if target is None:
                raise ValueError(
                    f"Unsupported allocation entity type: {mapping.entity_type}"
                )
            references[target].add(mapping.canonical_id)

    missing: list[str] = []
    for target, identifiers in references.items():
        if not identifiers:
            continue
        collection = target.get_pymongo_collection()
        cursor = collection.find(
            {"_id": {"$in": list(identifiers)}},
            {"_id": 1},
            session=session,
        )
        found = {row["_id"] for row in await cursor.to_list(length=None)}
        absent = identifiers - found
        if absent:
            missing.extend(
                f"{target.Settings.name}:{identifier}" for identifier in absent
            )

    if missing:
        raise MissingDocumentReferenceError(
            f"Document references do not exist: {', '.join(sorted(missing))}"
        )
    await validate_document_relationships(document, session=session)


class InvalidDocumentRelationshipError(ValueError):
    """Raised when existing references violate a required ownership relation."""


class ConfirmedAllocationMutationError(ValueError):
    """Raised when a confirmed allocation record is not being inserted."""


class AllocationImportSourceMutationError(ValueError):
    """Raised when immutable allocation source lineage is modified."""


class TimetableVersionMutationError(ValueError):
    """Raised when an immutable timetable version record is not being inserted."""


def validate_allocation_persistence_operation(
    document: Document,
    operation: Literal["insert", "update", "replace", "delete"],
) -> None:
    """Require confirmed allocation records to be append-only in write services."""
    if isinstance(document, AllocationImportSourceRow) and operation != "insert":
        raise AllocationImportSourceMutationError(
            "Allocation source rows may only be inserted."
        )
    if isinstance(
        document,
        (ConfirmedAllocationSnapshot, ConfirmedAllocationRow),
    ) and operation != "insert":
        raise ConfirmedAllocationMutationError(
            "Confirmed allocation records may only be inserted."
        )


def validate_timetable_persistence_operation(
    document: Document,
    operation: Literal["insert", "update", "replace", "delete"],
) -> None:
    """Require version content and its captured policy to be append-only."""
    if isinstance(
        document,
        (TimetableVersion, TimetableEntry, TimetableVersionPolicySnapshot),
    ) and operation != "insert":
        raise TimetableVersionMutationError(
            "Timetable versions, entries, and policy snapshots may only be inserted."
        )


async def validate_document_relationships(
    document: Document, *, session: Any | None = None
) -> None:
    """Check core ownership relationships after basic reference existence.

    These checks deliberately cover identity boundaries only. They do not
    implement scheduling, publication, or resolution workflows.
    """
    if isinstance(document, TimetableEntry):
        version = await _fetch_fields(
            TimetableVersion,
            document.version_id,
            ("timetable_id",),
            session=session,
        )
        _require_same(
            version["timetable_id"],
            document.timetable_id,
            "entry version must belong to its timetable",
        )
        offering = await _fetch_fields(
            CourseOffering,
            document.course_offering_id,
            ("section_id",),
            session=session,
        )
        _require_same(
            offering["section_id"],
            document.section_id,
            "entry offering must belong to its section",
        )
        timetable = await _fetch_fields(
            Timetable,
            document.timetable_id,
            ("academic_term_id",),
            session=session,
        )
        section = await _fetch_fields(
            Section,
            document.section_id,
            ("academic_term_id",),
            session=session,
        )
        _require_same(
            section["academic_term_id"],
            timetable["academic_term_id"],
            "entry section and timetable must belong to the same academic term",
        )
    elif isinstance(document, AllocationDraftRow):
        revision = await _fetch_fields(
            AllocationDraftRevision,
            document.draft_revision_id,
            ("import_id",),
            session=session,
        )
        _require_same(
            revision["import_id"],
            document.import_id,
            "draft row and revision must reference the same import",
        )
        await _validate_allocation_row_domain_relationships(
            document, session=session
        )
    elif isinstance(document, AllocationImportSourceRow):
        await _fetch_fields(
            TimetableImport,
            document.import_id,
            ("_id",),
            session=session,
        )
    elif isinstance(document, ConfirmedAllocationRow):
        snapshot = await _fetch_fields(
            ConfirmedAllocationSnapshot,
            document.snapshot_id,
            ("department_id", "academic_term_id"),
            session=session,
        )
        if document.data.department_id is not None:
            _require_same(
                document.data.department_id,
                snapshot["department_id"],
                "confirmed row department must match its snapshot",
            )
        if document.data.academic_term_id is not None:
            _require_same(
                document.data.academic_term_id,
                snapshot["academic_term_id"],
                "confirmed row academic term must match its snapshot",
            )
        await _validate_allocation_row_domain_relationships(
            document.data, session=session
        )
    elif isinstance(document, ConfirmedAllocationSnapshot):
        revision = await _fetch_fields(
            AllocationDraftRevision,
            document.draft_revision_id,
            ("import_id", "row_count"),
            session=session,
        )
        _require_same(
            revision["import_id"],
            document.import_id,
            "confirmed snapshot and draft revision must reference the same import",
        )
        _require_same(
            revision["row_count"],
            document.row_count,
            "confirmed snapshot row_count must match its draft revision",
        )
        import_document = await _fetch_fields(
            TimetableImport,
            document.import_id,
            ("department_id", "academic_term_id"),
            session=session,
        )
        _require_same(
            import_document.get("department_id"),
            document.department_id,
            "confirmed snapshot department must match its source import",
        )
        _require_same(
            import_document.get("academic_term_id"),
            document.academic_term_id,
            "confirmed snapshot academic term must match its source import",
        )
    elif isinstance(document, TimetableVersion):
        for field_name in ("parent_version_id", "source_version_id"):
            version_id = getattr(document, field_name)
            if version_id is None:
                continue
            source = await _fetch_fields(
                TimetableVersion,
                version_id,
                ("timetable_id",),
                session=session,
            )
            _require_same(
                source["timetable_id"],
                document.timetable_id,
                f"{field_name} must belong to the same timetable",
            )
    elif isinstance(document, TimetableEditSession):
        await _require_version_owner(
            document.base_version_id,
            document.timetable_id,
            "edit base version must belong to the edited timetable",
            session,
        )
        if document.saved_version_id is not None:
            await _require_version_owner(
                document.saved_version_id,
                document.timetable_id,
                "saved version must belong to the edited timetable",
                session,
            )
    elif isinstance(document, TimetableAuditEvent):
        for field_name in (
            "previous_version_id",
            "new_version_id",
            "source_version_id",
        ):
            version_id = getattr(document, field_name)
            if version_id is not None:
                await _require_version_owner(
                    version_id,
                    document.timetable_id,
                    f"{field_name} must belong to the audited timetable",
                    session,
                )
        if document.edit_session_id is not None:
            edit = await _fetch_fields(
                TimetableEditSession,
                document.edit_session_id,
                ("timetable_id",),
                session=session,
            )
            _require_same(
                edit["timetable_id"],
                document.timetable_id,
                "edit session must belong to the audited timetable",
            )
    elif isinstance(document, VersionRestorationAttempt):
        for field_name in (
            "source_version_id",
            "expected_current_version_id",
            "published_version_id",
        ):
            version_id = getattr(document, field_name)
            if version_id is not None:
                await _require_version_owner(
                    version_id,
                    document.timetable_id,
                    f"{field_name} must belong to the restored timetable",
                    session,
                )
    elif isinstance(document, ResolutionSessionTimetable):
        await _require_version_owner(
            document.baseline_version_id,
            document.timetable_id,
            "participant baseline must belong to its timetable",
            session,
        )
        timetable = await _fetch_fields(
            Timetable,
            document.timetable_id,
            ("academic_term_id",),
            session=session,
        )
        _require_same(
            timetable["academic_term_id"],
            document.academic_term_id,
            "participant term must match its timetable term",
        )
    elif isinstance(document, ResolutionConflictEntry):
        entry = await _fetch_fields(
            TimetableEntry,
            document.entry_id,
            ("timetable_id", "version_id"),
            session=session,
        )
        _require_same(
            entry["timetable_id"],
            document.timetable_id,
            "conflict entry must belong to its timetable",
        )
        _require_same(
            entry["version_id"],
            document.version_id,
            "conflict entry must belong to its pinned version",
        )
    elif isinstance(document, ResolutionOption):
        await _require_version_owner(
            document.baseline_version_id,
            document.timetable_id,
            "option baseline must belong to its timetable",
            session,
        )
    elif isinstance(document, ResolutionOptionChange):
        option = await _fetch_fields(
            ResolutionOption,
            document.option_id,
            ("timetable_id", "baseline_version_id"),
            session=session,
        )
        entry = await _fetch_fields(
            TimetableEntry,
            document.source_entry_id,
            ("timetable_id", "version_id"),
            session=session,
        )
        _require_same(
            entry["timetable_id"],
            option["timetable_id"],
            "option change entry must belong to the option timetable",
        )
        _require_same(
            entry["version_id"],
            option["baseline_version_id"],
            "option change entry must belong to the pinned baseline version",
        )
    elif isinstance(document, PublicationBatchItem):
        version = await _fetch_fields(
            TimetableVersion,
            document.version_id,
            ("timetable_id", "version_number"),
            session=session,
        )
        _require_same(
            version["timetable_id"],
            document.timetable_id,
            "published version must belong to its timetable",
        )
        _require_same(
            version["version_number"],
            document.version_number,
            "publication item version number must match its version",
        )
        if document.expected_current_version_id is not None:
            await _require_version_owner(
                document.expected_current_version_id,
                document.timetable_id,
                "expected current version must belong to its timetable",
                session,
            )


async def validate_confirmed_allocation_snapshot_rows(
    snapshot: ConfirmedAllocationSnapshot,
    *,
    session: Any | None = None,
) -> None:
    """Verify the complete confirmed row set and its canonical content hash."""
    if snapshot.id is None:
        raise ValueError("A persisted snapshot ID is required to verify its rows.")
    cursor = ConfirmedAllocationRow.get_pymongo_collection().find(
        {"snapshot_id": snapshot.id},
        session=session,
    )
    records = await cursor.to_list(length=None)
    rows = [ConfirmedAllocationRow.model_validate(record) for record in records]
    if not verify_confirmed_allocation_content(snapshot, rows):
        raise InvalidDocumentRelationshipError(
            "Confirmed allocation rows do not match the snapshot count or content hash"
        )


async def _validate_allocation_row_domain_relationships(
    row: Any,
    *,
    session: Any | None,
) -> None:
    if row.program_id is not None:
        program = await _fetch_fields(
            Program,
            row.program_id,
            ("department_id",),
            session=session,
        )
        if row.department_id is not None:
            _require_same(
                program["department_id"],
                row.department_id,
                "allocation row program must belong to its department",
            )

    if row.section_id is not None:
        section = await _fetch_fields(
            Section,
            row.section_id,
            ("program_id", "academic_term_id", "semester_number"),
            session=session,
        )
        if row.program_id is not None:
            _require_same(
                section["program_id"],
                row.program_id,
                "allocation row section must belong to its program",
            )
        if row.academic_term_id is not None:
            _require_same(
                section["academic_term_id"],
                row.academic_term_id,
                "allocation row section must belong to its academic term",
            )
        if row.semester_number is not None:
            _require_same(
                section["semester_number"],
                row.semester_number,
                "allocation row semester must match its section",
            )

    if row.course_offering_id is not None:
        offering = await _fetch_fields(
            CourseOffering,
            row.course_offering_id,
            ("section_id", "course_id"),
            session=session,
        )
        if row.section_id is not None:
            _require_same(
                offering["section_id"],
                row.section_id,
                "allocation row course offering must belong to its section",
            )
        if row.course_id is not None:
            _require_same(
                offering["course_id"],
                row.course_id,
                "allocation row course offering must match its course",
            )


async def _fetch_fields(
    target: type[Document],
    identifier: PydanticObjectId,
    fields: tuple[str, ...],
    *,
    session: Any | None,
) -> dict[str, Any]:
    projection = {"_id": 1, **{field: 1 for field in fields}}
    record = await target.get_pymongo_collection().find_one(
        {"_id": identifier},
        projection,
        session=session,
    )
    if record is None:
        raise MissingDocumentReferenceError(
            f"Document reference does not exist: {target.Settings.name}:{identifier}"
        )
    return record


async def _require_version_owner(
    version_id: PydanticObjectId,
    timetable_id: PydanticObjectId,
    message: str,
    session: Any | None,
) -> None:
    version = await _fetch_fields(
        TimetableVersion,
        version_id,
        ("timetable_id",),
        session=session,
    )
    _require_same(version["timetable_id"], timetable_id, message)


def _require_same(actual: Any, expected: Any, message: str) -> None:
    if actual != expected:
        raise InvalidDocumentRelationshipError(message)


def _dynamic_scope_target(document: Document) -> type[Document] | None:
    scope_type = getattr(document, "scope_type", None)
    scope_id = getattr(document, "scope_id", None)
    if scope_id is None or scope_type is None or getattr(scope_type, "value", scope_type) == "institution":
        return None
    targets: dict[str, type[Document]] = {
        "department": Department,
        "program": Program,
        "section": Section,
        "course": Course,
        "faculty": Faculty,
        "room": Room,
        "resource": SharedResource,
        "timetable": Timetable,
    }
    return targets.get(getattr(scope_type, "value", scope_type))


def _dynamic_reference_rules(document: Document) -> list[ReferenceRule]:
    rules: list[ReferenceRule] = []
    if isinstance(document, ValidationFinding) and document.resource_id is not None:
        targets: dict[str, type[Document]] = {
            "department": Department,
            "program": Program,
            "section": Section,
            "course": Course,
            "course_offering": CourseOffering,
            "faculty": Faculty,
            "room": Room,
            "resource": SharedResource,
            "shared_resource": SharedResource,
            "timetable": Timetable,
        }
        target = targets.get(document.resource_type or "")
        if target is None:
            raise ValueError(
                f"Unsupported validation resource_type: {document.resource_type}"
            )
        rules.append(ReferenceRule("resource_id", target))
    elif isinstance(document, ResolutionConflict):
        targets = {
            "department": Department,
            "program": Program,
            "section": Section,
            "course": Course,
            "course_offering": CourseOffering,
            "faculty": Faculty,
            "room": Room,
            "resource": SharedResource,
            "shared_resource": SharedResource,
            "timetable": Timetable,
        }
        target = targets.get(document.resource_type)
        if target is None:
            raise ValueError(
                f"Unsupported resolution resource_type: {document.resource_type}"
            )
        rules.append(ReferenceRule("resource_id", target))
    elif isinstance(document, ValidationRun):
        operation_targets: dict[str, type[Document]] = {
            "generation": TimetableGenerationRun,
            "manual_publish": TimetableEditSession,
            "restoration": VersionRestorationAttempt,
            "import": TimetableImport,
            "resolution": ResolutionSession,
        }
        target = operation_targets.get(document.operation_type.value)
        if target is not None:
            rules.append(ReferenceRule("operation_id", target))
    elif isinstance(document, TimetableExternalMapping):
        target = _external_entity_target(document.entity_type)
        if target is not None:
            rules.append(ReferenceRule("canonical_id", target))
    elif isinstance(document, ValidationRunInput) and document.source_id is not None:
        targets = {
            "departments": Department,
            "programs": Program,
            "academic_terms": AcademicTerm,
            "sections": Section,
            "courses": Course,
            "course_offerings": CourseOffering,
            "faculty": Faculty,
            "rooms": Room,
            "room_allocations": RoomAllocation,
            "faculty_availability": FacultyAvailability,
            "scheduling_constraints": SchedulingConstraint,
            "shared_resources": SharedResource,
            "timetables": Timetable,
            "timetable_versions": TimetableVersion,
            "timetable_entries": TimetableEntry,
            "timetable_version_policy_snapshots": TimetableVersionPolicySnapshot,
            "validation_scope_revisions": ValidationScopeRevision,
            "publication_batches": PublicationBatch,
            "publication_batch_items": PublicationBatchItem,
        }
        target = targets.get(document.source_collection or "")
        if target is None:
            raise ValueError(
                "Unsupported validation input source_collection: "
                f"{document.source_collection}"
            )
        rules.append(ReferenceRule("source_id", target))
    elif isinstance(document, TimetableVersionPolicySnapshot) and document.source_id is not None:
        targets = {
            "room_allocations": RoomAllocation,
            "faculty_availability": FacultyAvailability,
            "scheduling_constraints": SchedulingConstraint,
            "shared_resources": SharedResource,
            "confirmed_allocation_snapshots": ConfirmedAllocationSnapshot,
        }
        target = targets.get(document.source_collection or "")
        if target is None:
            raise ValueError(
                "Unsupported version policy source_collection: "
                f"{document.source_collection}"
            )
        rules.append(ReferenceRule("source_id", target))
    return rules


def _external_entity_target(entity_type: object) -> type[Document] | None:
    targets: dict[str, type[Document]] = {
        "department": Department,
        "program": Program,
        "section": Section,
        "course": Course,
        "course_offering": CourseOffering,
        "faculty": Faculty,
        "room": Room,
        "shared_resource": SharedResource,
        "timetable": Timetable,
    }
    target_key = getattr(entity_type, "value", entity_type)
    if not isinstance(target_key, str):
        return None
    return targets.get(target_key)

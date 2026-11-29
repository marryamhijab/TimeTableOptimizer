"""Semester-wise off-day adjustment and immutable timetable version persistence."""

import hashlib
import json
import logging
from collections.abc import Iterable
from uuid import NAMESPACE_URL, uuid4, uuid5

from beanie import PydanticObjectId
from beanie.exceptions import CollectionWasNotInitialized
from pymongo.errors import DuplicateKeyError, PyMongoError

from app.core.exceptions import DatabaseConnectionError, GenerationServiceError
from app.database.connection import DatabaseManager
from app.models.base import ScopeType, Weekday
from app.models.timetable import (
    AuditEventType,
    GenerationRunStatus,
    Timetable,
    TimetableAuditEvent,
    TimetableEntry,
    TimetableGenerationRun,
    TimetableOrigin,
    TimetableStatus,
    TimetableVersion,
    TimetableVersionPolicySnapshot,
    VersionChangeType,
)
from app.schemas.generation import GenerationScopeRequest
from app.schemas.generation_api import (
    GenerationAssignmentResponse,
    OffDayAdjustmentRequest,
    OffDayAdjustmentResponse,
    OffDayAdjustmentSemestersResponse,
    OffDayAdjustmentVersionResponse,
    SemesterActualOffDays,
    TimetableVersionEntryResponse,
)
from app.services.generation.orchestrator import (
    GenerationOrchestrator,
    OffDayAdjustmentSolveResult,
)
from app.services.generation.solver.alternatives import alternative_identifier
from app.services.generation.solver.exceptions import (
    SolverCandidateConfigurationError,
    SolverInputError,
)
from app.services.generation.solver.feasibility import SelectedMeetingAssignment
from app.services.references import (
    InvalidDocumentRelationshipError,
    MissingDocumentReferenceError,
    validate_document_references,
    validate_timetable_persistence_operation,
)

logger = logging.getLogger(__name__)


def _json_hash(value: object) -> str:
    canonical = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _entry_content(entry: TimetableEntry) -> dict[str, object]:
    return {
        "entry_key": str(entry.entry_key),
        "course_offering_id": str(entry.course_offering_id),
        "section_id": str(entry.section_id),
        "component_code": entry.component_code,
        "semester_number": entry.semester_number,
        "meeting_index": entry.meeting_index,
        "day_of_week": entry.day_of_week.value,
        "start_minute": entry.start_minute,
        "end_minute": entry.end_minute,
        "faculty_ids": sorted(str(item) for item in entry.faculty_ids),
        "room_id": str(entry.room_id) if entry.room_id is not None else None,
        "other_resource_ids": sorted(
            str(item) for item in entry.other_resource_ids
        ),
        "delivery_mode": entry.delivery_mode,
        "resource_snapshots": entry.resource_snapshots,
        "notes": entry.notes,
    }


def compute_timetable_entries_sha256(
    entries: Iterable[TimetableEntry],
) -> str:
    canonical_entries = sorted(
        (_entry_content(entry) for entry in entries),
        key=lambda item: str(item["entry_key"]),
    )
    return _json_hash(canonical_entries)


def _selected_assignments(
    items: Iterable[GenerationAssignmentResponse],
) -> tuple[SelectedMeetingAssignment, ...]:
    return tuple(
        SelectedMeetingAssignment(
            meeting_key=item.meeting_key,
            offering_id=item.offering_id,
            section_id=item.section_id,
            course_id=item.course_id,
            component_code=item.component_code,
            weekly_meeting_index=item.weekly_meeting_index,
            weekday=item.weekday,
            start_minute=item.start_minute,
            end_minute=item.end_minute,
            instructor_id=item.instructor_id,
            room_id=item.room_id,
        )
        for item in items
    )


def _assignment_response(
    assignment: SelectedMeetingAssignment,
) -> GenerationAssignmentResponse:
    return GenerationAssignmentResponse(
        meeting_key=assignment.meeting_key,
        offering_id=assignment.offering_id,
        section_id=assignment.section_id,
        course_id=assignment.course_id,
        component_code=assignment.component_code,
        weekly_meeting_index=assignment.weekly_meeting_index,
        weekday=assignment.weekday,
        start_minute=assignment.start_minute,
        end_minute=assignment.end_minute,
        instructor_id=assignment.instructor_id,
        room_id=assignment.room_id,
    )


def _scope_revisions(snapshot: OffDayAdjustmentSolveResult) -> list[dict[str, object]]:
    return [
        {
            "scope_key": item.scope_key,
            "revision": item.revision,
            "fencing_token": item.fencing_token,
            "lock_owner": item.lock_owner,
            "pending_operation_id": item.pending_operation_id,
            "lock_expires_at": (
                item.lock_expires_at.isoformat()
                if item.lock_expires_at is not None
                else None
            ),
        }
        for item in snapshot.snapshot.scope_revisions
    ]


def _semester_actual_off_days(
    result: OffDayAdjustmentSolveResult,
    preferences: dict[int, int],
) -> list[SemesterActualOffDays]:
    sections = {
        section.section_id: section.semester_number
        for section in result.solver_input.sections
    }
    scheduled: dict[int, set[str]] = {
        semester: set()
        for semester in result.solver_input.semester_numbers
    }
    for assignment in result.adjusted_assignments:
        semester = sections.get(assignment.section_id)
        if semester is None:
            raise GenerationServiceError(
                500,
                "The adjusted schedule contains a meeting outside its confirmed "
                "semester scope.",
            )
        scheduled.setdefault(semester, set()).add(assignment.weekday)

    actual: list[SemesterActualOffDays] = []
    for semester in sorted(preferences):
        off_weekdays = [
            weekday
            for weekday in result.working_weekdays
            if weekday not in scheduled.get(semester, set())
        ]
        if len(off_weekdays) != preferences[semester]:
            raise GenerationServiceError(
                500,
                "The solver result does not satisfy the requested semester "
                "off-day count.",
            )
        actual.append(
            SemesterActualOffDays(
                semester_number=semester,
                off_day_count=len(off_weekdays),
                off_weekdays=off_weekdays,
            )
        )
    return actual


class OffDayAdjustmentService:
    """Validates adjustments and persists complete versions transactionally."""

    def __init__(
        self,
        database_manager: DatabaseManager,
        orchestrator: GenerationOrchestrator,
    ) -> None:
        self.database_manager = database_manager
        self.orchestrator = orchestrator

    async def get_semesters(
        self,
        *,
        department_id: PydanticObjectId,
        academic_term_id: PydanticObjectId,
        confirmed_snapshot_id: PydanticObjectId,
    ) -> OffDayAdjustmentSemestersResponse:
        request = GenerationScopeRequest(
            department_id=department_id,
            academic_term_id=academic_term_id,
            confirmed_snapshot_id=confirmed_snapshot_id,
        )
        snapshot = await self.orchestrator.load_scope_snapshot(request)
        try:
            solver_input = self.orchestrator.input_builder.build(snapshot)
            weekdays = self.orchestrator.candidate_generator.working_weekdays(
                solver_input
            )
        except SolverInputError as exc:
            raise GenerationServiceError(
                422,
                f"Confirmed allocation input is invalid: {exc}",
            ) from exc
        except SolverCandidateConfigurationError as exc:
            raise GenerationServiceError(422, str(exc)) from exc
        if snapshot.confirmed_snapshot_id is None:
            raise GenerationServiceError(
                422,
                "Off-day adjustment requires a confirmed allocation snapshot.",
            )
        return OffDayAdjustmentSemestersResponse(
            confirmed_snapshot_id=str(snapshot.confirmed_snapshot_id),
            snapshot_hash=snapshot.snapshot_hash,
            working_weekdays=list(weekdays),
            semesters=list(solver_input.semester_numbers),
            maximum_off_day_count=len(weekdays),
        )

    async def adjust(
        self,
        payload: OffDayAdjustmentRequest,
    ) -> OffDayAdjustmentResponse:
        scope = payload.scope
        if scope.confirmed_snapshot_id is None:
            raise GenerationServiceError(
                422,
                "Off-day adjustment requires a confirmed allocation snapshot.",
            )
        generation_run_id: PydanticObjectId | None = None
        if payload.generation_run_id is not None:
            try:
                generation_run_id = PydanticObjectId(
                    payload.generation_run_id
                )
            except (TypeError, ValueError) as exc:
                raise GenerationServiceError(
                    422,
                    "Invalid generation run ID format.",
                ) from exc
        snapshot = await self.orchestrator.load_scope_snapshot(scope)
        if (
            snapshot.snapshot_hash != payload.generation_snapshot_hash
            or snapshot.allocation_snapshot_hash
            != payload.allocation_content_sha256
        ):
            raise GenerationServiceError(
                409,
                "The generation or confirmed-allocation snapshot has changed; "
                "generate alternatives again before adjusting.",
            )
        selected = _selected_assignments(
            payload.selected_alternative_assignments
        )
        if alternative_identifier(snapshot.snapshot_hash, selected) != (
            payload.alternative_id
        ):
            raise GenerationServiceError(
                422,
                "The selected alternative ID does not match its assignments.",
            )
        try:
            solver_input = self.orchestrator.input_builder.build(snapshot)
            working_weekdays = (
                self.orchestrator.candidate_generator.working_weekdays(
                    solver_input
                )
            )
        except SolverInputError as exc:
            raise GenerationServiceError(
                422,
                f"Confirmed allocation input is invalid: {exc}",
            ) from exc
        except SolverCandidateConfigurationError as exc:
            raise GenerationServiceError(422, str(exc)) from exc

        preferences = {
            item.semester_number: item.off_day_count
            for item in payload.semester_preferences
        }
        expected_semesters = set(solver_input.semester_numbers)
        if set(preferences) != expected_semesters:
            raise GenerationServiceError(
                422,
                "Provide exactly one off-day count for every semester in the "
                "confirmed allocation.",
            )
        for semester, count in preferences.items():
            if count > len(working_weekdays):
                raise GenerationServiceError(
                    422,
                    f"Semester {semester} off-day count cannot exceed the "
                    f"{len(working_weekdays)} configured working weekdays.",
                )

        result = await self.orchestrator.solve_off_day_adjustment(
            scope,
            off_day_counts=preferences,
            selected_assignments=selected,
            max_time_seconds=payload.time_limit_seconds,
            snapshot=snapshot,
        )
        latest_snapshot = await self.orchestrator.load_scope_snapshot(scope)
        if (
            latest_snapshot.snapshot_hash != snapshot.snapshot_hash
            or latest_snapshot.allocation_snapshot_hash
            != snapshot.allocation_snapshot_hash
        ):
            raise GenerationServiceError(
                409,
                "The generation scope changed while solving; no timetable "
                "version was saved. Retry with newly generated alternatives.",
            )

        semester_off_days = _semester_actual_off_days(result, preferences)
        timetable, original_version, adjusted_version = await self._persist(
            result=result,
            alternative_id=payload.alternative_id,
            generation_run_id=generation_run_id,
            semester_off_days=semester_off_days,
        )
        return OffDayAdjustmentResponse(
            timetable_id=str(timetable.id),
            timetable_code=timetable.timetable_code,
            original_version_id=str(original_version.id),
            adjusted_version_id=str(adjusted_version.id),
            original_version_number=original_version.version_number,
            adjusted_version_number=adjusted_version.version_number,
            confirmed_snapshot_id=str(scope.confirmed_snapshot_id),
            allocation_content_sha256=str(snapshot.allocation_snapshot_hash),
            generation_snapshot_hash=snapshot.snapshot_hash,
            original_content_sha256=original_version.snapshot_hash,
            adjusted_content_sha256=adjusted_version.snapshot_hash,
            meeting_count=adjusted_version.entry_count,
            candidate_count=result.candidate_count,
            elapsed_seconds=result.elapsed_seconds,
            semester_off_days=semester_off_days,
            assignments=[
                _assignment_response(item)
                for item in result.adjusted_assignments
            ],
        )

    async def get_version(
        self,
        version_id: PydanticObjectId,
    ) -> OffDayAdjustmentVersionResponse:
        try:
            async with self.database_manager.client.start_session() as session:
                async with await session.start_transaction():
                    version_record = await TimetableVersion.get_pymongo_collection().find_one(
                        {"_id": version_id},
                        session=session,
                    )
                    if version_record is None:
                        raise GenerationServiceError(
                            404,
                            "Timetable version not found.",
                        )
                    version = TimetableVersion.model_validate(version_record)
                    timetable_record = await Timetable.get_pymongo_collection().find_one(
                        {"_id": version.timetable_id},
                        session=session,
                    )
                    if timetable_record is None:
                        raise GenerationServiceError(
                            404,
                            "Timetable version owner not found.",
                        )
                    timetable = Timetable.model_validate(timetable_record)
                    rows = await TimetableEntry.get_pymongo_collection().find(
                        {"version_id": version.id},
                        session=session,
                    ).to_list(length=None)
                    entries = [
                        TimetableEntry.model_validate(item) for item in rows
                    ]
                    if (
                        len(entries) != version.entry_count
                        or compute_timetable_entries_sha256(entries)
                        != version.snapshot_hash
                    ):
                        raise GenerationServiceError(
                            409,
                            "The timetable version is incomplete or failed "
                            "integrity verification.",
                        )
                    policy_record = await (
                        TimetableVersionPolicySnapshot.get_pymongo_collection()
                    ).find_one(
                        {
                            "version_id": version.id,
                            "input_key": "confirmed_allocation_generation_scope",
                        },
                        session=session,
                    )
                    if policy_record is None:
                        raise GenerationServiceError(
                            409,
                            "The timetable version has no confirmed snapshot provenance.",
                        )
                    policy = TimetableVersionPolicySnapshot.model_validate(
                        policy_record
                    )
                    snapshot = policy.snapshot
                    if (
                        _json_hash(snapshot) != policy.snapshot_hash
                        or policy.source_id is None
                        or policy.source_collection
                        != "confirmed_allocation_snapshots"
                        or str(policy.source_id)
                        != str(snapshot.get("confirmed_snapshot_id"))
                    ):
                        raise GenerationServiceError(
                            409,
                            "The timetable version provenance failed integrity "
                            "verification.",
                        )
                    preferences = snapshot.get("semester_off_days", [])
                    return OffDayAdjustmentVersionResponse(
                        timetable_id=str(timetable.id),
                        timetable_code=timetable.timetable_code,
                        version_id=str(version.id),
                        version_number=version.version_number,
                        change_type=version.change_type.value,
                        parent_version_id=(
                            str(version.parent_version_id)
                            if version.parent_version_id is not None
                            else None
                        ),
                        source_version_id=(
                            str(version.source_version_id)
                            if version.source_version_id is not None
                            else None
                        ),
                        snapshot_hash=version.snapshot_hash,
                        entry_count=version.entry_count,
                        confirmed_snapshot_id=str(snapshot["confirmed_snapshot_id"]),
                        allocation_content_sha256=str(
                            snapshot["allocation_content_sha256"]
                        ),
                        generation_snapshot_hash=str(
                            snapshot["generation_snapshot_hash"]
                        ),
                        semester_off_days=[
                            SemesterActualOffDays.model_validate(item)
                            for item in preferences
                        ],
                        entries=[
                            TimetableVersionEntryResponse(
                                entry_key=str(entry.entry_key),
                                course_offering_id=str(entry.course_offering_id),
                                section_id=str(entry.section_id),
                                component_code=entry.component_code,
                                semester_number=entry.semester_number,
                                meeting_index=entry.meeting_index,
                                day_of_week=entry.day_of_week.value,
                                start_minute=entry.start_minute,
                                end_minute=entry.end_minute,
                                faculty_ids=[str(item) for item in entry.faculty_ids],
                                room_id=(
                                    str(entry.room_id)
                                    if entry.room_id is not None
                                    else None
                                ),
                            )
                            for entry in sorted(
                                entries,
                                key=lambda item: (
                                    item.section_id,
                                    item.day_of_week.value,
                                    item.start_minute,
                                    str(item.entry_key),
                                ),
                            )
                        ],
                    )
        except GenerationServiceError:
            raise
        except (PyMongoError, CollectionWasNotInitialized) as exc:
            logger.error(
                "Timetable version retrieval failed (%s)",
                type(exc).__name__,
            )
            raise GenerationServiceError(
                503,
                "The timetable version could not be retrieved.",
            ) from exc

    async def _persist(
        self,
        *,
        result: OffDayAdjustmentSolveResult,
        alternative_id: str,
        semester_off_days: list[SemesterActualOffDays],
        generation_run_id: PydanticObjectId | None = None,
    ) -> tuple[Timetable, TimetableVersion, TimetableVersion]:
        snapshot = result.snapshot
        timetable_id = PydanticObjectId()
        timetable_code = f"TT-{uuid4().hex[:16].upper()}"
        timetable = Timetable(
            id=timetable_id,
            timetable_code=timetable_code,
            name="Generated department timetable",
            origin_type=TimetableOrigin.GENERATED,
            academic_term_id=snapshot.academic_term.id,
            scope_type=ScopeType.DEPARTMENT,
            scope_id=snapshot.department.id,
            status=TimetableStatus.DRAFT,
        )
        original_run = TimetableGenerationRun(
            id=PydanticObjectId(),
            timetable_id=timetable_id,
            status=GenerationRunStatus.PENDING,
        )
        adjusted_run = TimetableGenerationRun(
            id=PydanticObjectId(),
            timetable_id=timetable_id,
            status=GenerationRunStatus.PENDING,
        )
        original_version_id = PydanticObjectId()
        original_entries = self._entries(
            timetable_id=timetable_id,
            version_id=original_version_id,
            assignments=result.selected_assignments,
            result=result,
        )
        adjusted_version_id = PydanticObjectId()
        adjusted_entries = self._entries(
            timetable_id=timetable_id,
            version_id=adjusted_version_id,
            assignments=result.adjusted_assignments,
            result=result,
        )
        provenance = {
            "confirmed_snapshot_id": str(snapshot.confirmed_snapshot_id),
            "allocation_content_sha256": snapshot.allocation_snapshot_hash,
            "generation_snapshot_hash": snapshot.snapshot_hash,
            "selected_alternative_id": alternative_id,
            "semester_numbers": list(result.solver_input.semester_numbers),
            "scope_revisions": _scope_revisions(result),
        }
        if generation_run_id is not None:
            provenance["generation_run_id"] = str(generation_run_id)
        original_version = TimetableVersion(
            id=original_version_id,
            timetable_id=timetable_id,
            version_number=1,
            change_type=VersionChangeType.GENERATED,
            metadata_snapshot={
                **provenance,
                "semester_off_days": [],
                "source": "confirmed_allocation_generation",
            },
            entry_count=len(original_entries),
            snapshot_hash=compute_timetable_entries_sha256(original_entries),
            snapshot_schema_version=1,
            generation_run_id=original_run.id,
        )
        adjusted_version = TimetableVersion(
            id=adjusted_version_id,
            timetable_id=timetable_id,
            version_number=2,
            change_type=VersionChangeType.SMART_ADJUSTED,
            metadata_snapshot={
                **provenance,
                "semester_off_days": [
                    item.model_dump(mode="json")
                    for item in semester_off_days
                ],
                "source": "semester_wise_smart_off_day_adjustment",
            },
            entry_count=len(adjusted_entries),
            snapshot_hash=compute_timetable_entries_sha256(adjusted_entries),
            snapshot_schema_version=1,
            parent_version_id=original_version_id,
            source_version_id=original_version_id,
            generation_run_id=adjusted_run.id,
        )
        base_policy = {
            **provenance,
            "semester_off_days": [],
            "working_weekdays": list(result.working_weekdays),
        }
        adjusted_policy = {
            **provenance,
            "semester_off_days": [
                item.model_dump(mode="json") for item in semester_off_days
            ],
            "working_weekdays": list(result.working_weekdays),
        }
        base_policy_document = TimetableVersionPolicySnapshot(
            id=PydanticObjectId(),
            version_id=original_version_id,
            input_key="confirmed_allocation_generation_scope",
            input_type="confirmed_allocation_snapshot",
            snapshot=base_policy,
            snapshot_hash=_json_hash(base_policy),
            source_id=snapshot.confirmed_snapshot_id,
            source_collection="confirmed_allocation_snapshots",
        )
        adjusted_policy_document = TimetableVersionPolicySnapshot(
            id=PydanticObjectId(),
            version_id=adjusted_version_id,
            input_key="confirmed_allocation_generation_scope",
            input_type="confirmed_allocation_snapshot",
            snapshot=adjusted_policy,
            snapshot_hash=_json_hash(adjusted_policy),
            source_id=snapshot.confirmed_snapshot_id,
            source_collection="confirmed_allocation_snapshots",
        )
        baseline_audit = TimetableAuditEvent(
            id=PydanticObjectId(),
            timetable_id=timetable_id,
            event_type=AuditEventType.SMART_ADJUSTMENT_CREATED,
            operation_id=uuid4().hex,
            new_version_id=original_version_id,
            generation_run_id=original_run.id,
            summary="Persisted the selected generated alternative as the baseline.",
            change_digest=original_version.snapshot_hash,
        )
        adjusted_audit = TimetableAuditEvent(
            id=PydanticObjectId(),
            timetable_id=timetable_id,
            event_type=AuditEventType.SMART_ADJUSTMENT_CREATED,
            operation_id=uuid4().hex,
            previous_version_id=original_version_id,
            new_version_id=adjusted_version_id,
            source_version_id=original_version_id,
            generation_run_id=adjusted_run.id,
            summary="Created a semester-wise smart off-day timetable version.",
            change_digest=adjusted_version.snapshot_hash,
        )

        try:
            async with self.database_manager.client.start_session() as session:
                async with await session.start_transaction():
                    await validate_document_references(timetable, session=session)
                    await timetable.insert(session=session)
                    for run in (original_run, adjusted_run):
                        await validate_document_references(run, session=session)
                        await run.insert(session=session)
                    await validate_document_references(
                        original_version, session=session
                    )
                    validate_timetable_persistence_operation(
                        original_version, "insert"
                    )
                    await original_version.insert(session=session)
                    await validate_document_references(
                        adjusted_version, session=session
                    )
                    validate_timetable_persistence_operation(
                        adjusted_version, "insert"
                    )
                    await adjusted_version.insert(session=session)
                    if len(original_entries) != adjusted_version.entry_count:
                        raise GenerationServiceError(
                            500,
                            "The selected and adjusted schedules have different "
                            "meeting counts.",
                        )
                    for entry in (*original_entries, *adjusted_entries):
                        validate_timetable_persistence_operation(
                            entry, "insert"
                        )
                    await TimetableEntry.insert_many(
                        [*original_entries, *adjusted_entries],
                        session=session,
                    )
                    for policy in (
                        base_policy_document,
                        adjusted_policy_document,
                    ):
                        validate_timetable_persistence_operation(
                            policy, "insert"
                        )
                        await validate_document_references(
                            policy, session=session
                        )
                        await policy.insert(session=session)

                    for version, expected_entries in (
                        (original_version, original_entries),
                        (adjusted_version, adjusted_entries),
                    ):
                        collection = TimetableEntry.get_pymongo_collection()
                        persisted_count = await collection.count_documents(
                            {"version_id": version.id},
                            session=session,
                        )
                        persisted_rows = await collection.find(
                            {"version_id": version.id},
                            session=session,
                        ).to_list(length=None)
                        actual_entries = [
                            TimetableEntry.model_validate(row)
                            for row in persisted_rows
                        ]
                        if (
                            persisted_count != version.entry_count
                            or len(actual_entries) != version.entry_count
                            or compute_timetable_entries_sha256(actual_entries)
                            != version.snapshot_hash
                            or compute_timetable_entries_sha256(expected_entries)
                            != version.snapshot_hash
                        ):
                            raise GenerationServiceError(
                                503,
                                "Persisted timetable rows failed count or "
                                "content-hash verification.",
                            )

                    run_collection = TimetableGenerationRun.get_pymongo_collection()
                    for run, version in (
                        (original_run, original_version),
                        (adjusted_run, adjusted_version),
                    ):
                        update = await run_collection.update_one(
                            {"_id": run.id},
                            {
                                "$set": {
                                    "status": GenerationRunStatus.SUCCEEDED.value,
                                    "output_version_id": version.id,
                                }
                            },
                            session=session,
                        )
                        if update.matched_count != 1:
                            raise GenerationServiceError(
                                503,
                                "A timetable generation run could not be completed.",
                            )

                    for event in (baseline_audit, adjusted_audit):
                        await validate_document_references(event, session=session)
                        await event.insert(session=session)
                    pointer_update = await Timetable.get_pymongo_collection().update_one(
                        {"_id": timetable_id, "version_counter": 0},
                        {
                            "$set": {
                                "version_counter": 2,
                                "current_version_id": adjusted_version_id,
                            }
                        },
                        session=session,
                    )
                    if pointer_update.matched_count != 1:
                        raise GenerationServiceError(
                            409,
                            "The timetable version pointer changed during persistence.",
                        )
        except GenerationServiceError:
            raise
        except DuplicateKeyError as exc:
            raise GenerationServiceError(
                409,
                "A timetable version with conflicting identifiers already exists.",
            ) from exc
        except (
            DatabaseConnectionError,
            PyMongoError,
            CollectionWasNotInitialized,
            MissingDocumentReferenceError,
            InvalidDocumentRelationshipError,
        ) as exc:
            logger.error(
                "Off-day timetable persistence failed (%s)",
                type(exc).__name__,
            )
            raise GenerationServiceError(
                503,
                "The adjusted timetable versions could not be saved.",
            ) from exc
        return timetable, original_version, adjusted_version

    @staticmethod
    def _entries(
        *,
        timetable_id: PydanticObjectId,
        version_id: PydanticObjectId,
        assignments: tuple[SelectedMeetingAssignment, ...],
        result: OffDayAdjustmentSolveResult,
    ) -> list[TimetableEntry]:
        rooms = {
            room.room_id: room.room_code
            for room in result.solver_input.rooms
        }
        faculty = {
            item.faculty_id: item.employee_code
            for item in result.solver_input.faculty
        }
        semesters_by_section = {
            section.section_id: section.semester_number
            for section in result.solver_input.sections
        }
        entries: list[TimetableEntry] = []
        for assignment in assignments:
            semester_number = semesters_by_section.get(assignment.section_id)
            if semester_number is None:
                raise GenerationServiceError(
                    500,
                    "A timetable entry is missing its confirmed semester mapping.",
                )
            entry_key = uuid5(
                NAMESPACE_URL,
                f"{result.snapshot.confirmed_snapshot_id}:{assignment.meeting_key}",
            )
            entries.append(
                TimetableEntry(
                    id=PydanticObjectId(),
                    timetable_id=timetable_id,
                    version_id=version_id,
                    entry_key=entry_key,
                    course_offering_id=PydanticObjectId(
                        assignment.offering_id
                    ),
                    section_id=PydanticObjectId(assignment.section_id),
                    component_code=assignment.component_code,
                    semester_number=semester_number,
                    meeting_index=assignment.weekly_meeting_index,
                    day_of_week=Weekday(assignment.weekday),
                    start_minute=assignment.start_minute,
                    end_minute=assignment.end_minute,
                    faculty_ids=[PydanticObjectId(assignment.instructor_id)],
                    room_id=PydanticObjectId(assignment.room_id),
                    resource_snapshots=[
                        {
                            "resource_type": "faculty",
                            "resource_id": assignment.instructor_id,
                            "label": faculty.get(assignment.instructor_id),
                        },
                        {
                            "resource_type": "room",
                            "resource_id": assignment.room_id,
                            "label": rooms.get(assignment.room_id),
                        },
                    ],
                )
            )
        return entries

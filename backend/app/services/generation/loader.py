"""Read-only generation scope loading and snapshot validation."""

import hashlib
import json
import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from beanie import Document, PydanticObjectId
from beanie.exceptions import CollectionWasNotInitialized
from pymongo.errors import PyMongoError
from pydantic import ValidationError

from app.core.exceptions import GenerationServiceError
from app.models.base import (
    AcademicTermStatus,
    ActiveStatus,
    AllocationPolicy,
    ScopeType,
    Weekday,
    utc_now,
)
from app.models.catalog import (
    AcademicTerm,
    Course,
    CourseOffering,
    Department,
    FACULTY_AVAILABILITY_DEFAULT_CONSTRAINT,
    Faculty,
    FacultyAvailability,
    Program,
    Room,
    RoomAllocation,
    SchedulingConstraint,
    Section,
)
from app.models.imports import (
    AllocationDraftRevision,
    AllocationDraftRevisionStatus,
    ConfirmedAllocationRow,
    ConfirmedAllocationRowData,
    ConfirmedAllocationSnapshot,
    TimetableImport,
    verify_confirmed_allocation_content,
)
from app.models.validation import ValidationScopeRevision
from app.schemas.generation import (
    GenerationScopeRequest,
    GenerationScopeRevisionResponse,
    GenerationScopeSnapshotResponse,
)
from app.services.references import (
    InvalidDocumentRelationshipError,
    MissingDocumentReferenceError,
    validate_document_references,
)
from app.core.exceptions import CatalogServiceError
from app.services.catalog import CatalogService
from app.services.generation.allocation_scope import allocation_applies_to_scope
from app.services.scope_keys import (
    catalog_collection_scope_key,
    catalog_entity_scope_key,
    faculty_availability_default_scope_key,
    faculty_availability_scope_key,
    room_allocation_scope_key,
    section_membership_scope_key,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GenerationScopeSnapshot:
    department: Department
    academic_term: AcademicTerm
    semester_number: int
    sections: tuple[Section, ...]
    course_offerings: tuple[CourseOffering, ...]
    faculty: tuple[Faculty, ...]
    rooms: tuple[Room, ...]
    room_allocations: tuple[RoomAllocation, ...]
    faculty_availability: tuple[FacultyAvailability, ...]
    scheduling_constraints: tuple[SchedulingConstraint, ...]
    policy_snapshot: dict[str, object]
    scope_revisions: tuple[GenerationScopeRevisionResponse, ...]
    snapshot_hash: str
    confirmed_snapshot_id: PydanticObjectId | None = None
    allocation_snapshot_hash: str | None = None
    confirmed_rows: tuple[ConfirmedAllocationRowData, ...] = ()
    semester_numbers: tuple[int, ...] = ()
    confirmed_working_weekdays: tuple[Weekday, ...] = ()

    def to_response(self) -> GenerationScopeSnapshotResponse:
        return GenerationScopeSnapshotResponse(
            department_id=self.department.id,
            academic_term_id=self.academic_term.id,
            semester_number=self.semester_number,
            semester_numbers=list(
                self.semester_numbers or (self.semester_number,)
            ),
            confirmed_snapshot_id=self.confirmed_snapshot_id,
            allocation_content_sha256=self.allocation_snapshot_hash,
            section_ids=[item.id for item in self.sections],
            course_offering_ids=[item.id for item in self.course_offerings],
            faculty_ids=[item.id for item in self.faculty],
            room_ids=[item.id for item in self.rooms],
            room_allocation_ids=[item.id for item in self.room_allocations],
            faculty_availability_ids=[
                item.id for item in self.faculty_availability
            ],
            scheduling_constraint_ids=[
                item.id for item in self.scheduling_constraints
            ],
            policy_snapshot=self.policy_snapshot,
            scope_revisions=list(self.scope_revisions),
            snapshot_hash=self.snapshot_hash,
        )


class GenerationScopeLoader:
    """Load a fail-closed catalog snapshot in a caller-managed transaction.

    ``session`` is required. It must be a live MongoDB transaction/session
    snapshot, and the same session must be used for every document and revision
    read. The loader never starts, commits, or acquires database state.
    """

    async def load(
        self,
        request: GenerationScopeRequest,
        *,
        session: Any | None = None,
    ) -> GenerationScopeSnapshot:
        try:
            if session is None:
                raise GenerationServiceError(
                    422,
                    "Generation scope snapshots require a MongoDB transaction session.",
                )
            try:
                session_is_active = getattr(session, "in_transaction", False)
                if callable(session_is_active):
                    session_is_active = session_is_active()
            except Exception:
                session_is_active = False
            if session_is_active is not True:
                raise GenerationServiceError(
                    422,
                    "Generation scope snapshots require an active MongoDB transaction.",
                )
            if request.confirmed_snapshot_id is not None:
                return await self._load_confirmed_snapshot(
                    request,
                    session=session,
                )
            if request.semester_number is None:
                raise GenerationServiceError(
                    422,
                    "A semester number is required for catalog-based generation.",
                )
            department = await self._get(
                Department,
                request.department_id,
                session,
            )
            term = await self._get(
                AcademicTerm,
                request.academic_term_id,
                session,
            )
            if not department.is_active:
                raise GenerationServiceError(
                    422,
                    "The selected department must be active.",
                )
            if term.status in (
                AcademicTermStatus.COMPLETED,
                AcademicTermStatus.ARCHIVED,
            ):
                raise GenerationServiceError(
                    422,
                    "The selected academic term must be open for generation.",
                )

            requested_ids = (
                set(request.section_ids)
                if request.section_ids is not None
                else None
            )
            selected_sections: list[Section] = []
            selected_programs: dict[PydanticObjectId, Program] = {}
            if requested_ids is not None:
                for section_id in sorted(requested_ids, key=str):
                    section = await self._get_optional(
                        Section,
                        section_id,
                        session,
                    )
                    if section is None:
                        raise GenerationServiceError(
                            422,
                            "A requested section does not exist.",
                        )
                    if not section.is_active:
                        raise GenerationServiceError(
                            422,
                            "A requested section must be active.",
                        )
                    if section.academic_term_id != term.id:
                        raise GenerationServiceError(
                            422,
                            "A requested section is outside the selected academic term.",
                        )
                    if section.semester_number != request.semester_number:
                        raise GenerationServiceError(
                            422,
                            "A requested section is outside the selected semester.",
                        )
                    program = await self._get(Program, section.program_id, session)
                    if not program.is_active:
                        raise GenerationServiceError(
                            422,
                            "A requested section must belong to an active program.",
                        )
                    if program.department_id != department.id:
                        raise GenerationServiceError(
                            422,
                            "A requested section belongs to another department.",
                        )
                    selected_sections.append(section)
                    selected_programs[program.id] = program
                if len(selected_sections) != len(requested_ids):
                    raise GenerationServiceError(
                        422,
                        "Every requested section must belong to the selected department, "
                        "term, and semester.",
                    )
            else:
                all_sections = await self._find_models(
                    Section,
                    {
                        "academic_term_id": term.id,
                        "semester_number": request.semester_number,
                        "is_active": True,
                    },
                    session,
                )
                for section in all_sections:
                    program = await self._get(
                        Program,
                        section.program_id,
                        session,
                    )
                    if not program.is_active:
                        raise GenerationServiceError(
                            422,
                            "Selected sections must belong to active programs.",
                        )
                    if program.department_id == department.id:
                        selected_sections.append(section)
                        selected_programs[program.id] = program
            if not selected_sections:
                raise GenerationServiceError(
                    422,
                    "No active sections exist for the selected department and semester.",
                )

            section_ids = {section.id for section in selected_sections}
            offerings = await self._find_models(
                CourseOffering,
                {
                    "section_id": {"$in": list(section_ids)},
                    "status": ActiveStatus.ACTIVE.value,
                },
                session,
            )
            if not offerings:
                raise GenerationServiceError(
                    422,
                    "No active course offerings exist for the selected sections.",
                )

            courses: dict[PydanticObjectId, Course] = {}
            faculty_ids: set[PydanticObjectId] = set()
            for offering in offerings:
                course = await self._get(Course, offering.course_id, session)
                if not course.is_active:
                    raise GenerationServiceError(
                        422,
                        "Active course offerings must reference active courses.",
                    )
                courses[course.id] = course
                if not offering.instructor_ids:
                    raise GenerationServiceError(
                        422,
                        "Active course offerings must assign at least one instructor.",
                    )
                faculty_ids.update(offering.instructor_ids)

            faculty: dict[PydanticObjectId, Faculty] = {}
            for faculty_id in sorted(faculty_ids, key=str):
                instructor = await self._get(Faculty, faculty_id, session)
                if not instructor.is_active:
                    raise GenerationServiceError(
                        422,
                        "Assigned instructors must be active faculty.",
                    )
                if instructor.department_id is not None:
                    faculty_department = await self._get(
                        Department,
                        instructor.department_id,
                        session,
                    )
                    if not faculty_department.is_active:
                        raise GenerationServiceError(
                            422,
                            "An assigned instructor must belong to an active department.",
                        )
                faculty[instructor.id] = instructor

            for offering in offerings:
                for faculty_id in offering.instructor_ids:
                    instructor = faculty[faculty_id]
                    if (
                        instructor.eligible_course_ids is not None
                        and offering.course_id not in instructor.eligible_course_ids
                    ):
                        raise GenerationServiceError(
                            422,
                            "An assigned instructor is not eligible for the course.",
                        )

            active_rooms = await self._find_models(
                Room,
                {"is_active": True},
                session,
            )
            if not active_rooms:
                raise GenerationServiceError(
                    422,
                    "No active rooms are configured for generation.",
                )

            term_allocations = await self._find_models(
                RoomAllocation,
                {
                    "academic_term_id": term.id,
                    "status": ActiveStatus.ACTIVE.value,
                },
                session,
            )
            catalog_validator = CatalogService()
            room_allocations: list[RoomAllocation] = []
            for allocation in term_allocations:
                try:
                    await catalog_validator._validate_room_allocation(
                        allocation,
                        exclude_id=allocation.id,
                        session=session,
                    )
                except CatalogServiceError as exc:
                    logger.warning(
                        "Generation room-allocation validation failed (%s, HTTP %s)",
                        type(exc).__name__,
                        exc.status_code,
                    )
                    if exc.status_code == 503:
                        detail = "The generation database operation failed."
                    elif exc.status_code == 409:
                        detail = (
                            "The room allocation configuration conflicts "
                            "with the selected generation scope."
                        )
                    else:
                        detail = "The room allocation configuration is invalid."
                    raise GenerationServiceError(
                        exc.status_code,
                        detail,
                    ) from exc
                if self._allocation_applies(
                    allocation,
                    department,
                    request.semester_number,
                    section_ids,
                ):
                    room_allocations.append(allocation)
            room_allocations = tuple(room_allocations)

            availability_records = await self._find_models(
                FacultyAvailability,
                {
                    "faculty_id": {"$in": list(faculty_ids)},
                    "academic_term_id": term.id,
                    "status": ActiveStatus.ACTIVE.value,
                },
                session,
            )

            term_constraints = await self._find_models(
                SchedulingConstraint,
                {
                    "status": ActiveStatus.ACTIVE.value,
                    "$or": [
                        {"effective_term_id": None},
                        {"effective_term_id": term.id},
                    ],
                },
                session,
            )
            scheduling_constraints = tuple(
                constraint
                for constraint in term_constraints
                if self._constraint_applies(
                    constraint,
                    department,
                    selected_programs,
                    selected_sections,
                    offerings,
                    faculty,
                    active_rooms,
                )
            )

            rooms = tuple(active_rooms)
            faculty_availability = tuple(availability_records)
            course_offerings = tuple(offerings)
            course_models = tuple(courses.values())
            faculty_models = tuple(faculty.values())

            loaded_models: tuple[Document, ...] = (
                department,
                term,
                *selected_sections,
                *selected_programs.values(),
                *course_offerings,
                *course_models,
                *faculty_models,
                *rooms,
                *room_allocations,
                *faculty_availability,
                *scheduling_constraints,
            )
            for model in loaded_models:
                await validate_document_references(model, session=session)

            await self._validate_ownership(
                department,
                term,
                selected_sections,
                course_offerings,
                faculty_models,
                rooms,
                room_allocations,
                faculty_availability,
            )

            scope_revisions = await self._load_scope_revisions(
                department,
                term,
                selected_sections,
                selected_programs.values(),
                course_offerings,
                course_models,
                faculty_models,
                rooms,
                room_allocations,
                faculty_availability,
                scheduling_constraints,
                session,
            )
            active_locks = [
                revision
                for revision in scope_revisions
                if revision.lock_owner is not None
                and (
                    revision.lock_expires_at is None
                    or revision.lock_expires_at > utc_now()
                )
            ]
            if active_locks:
                raise GenerationServiceError(
                    409,
                    "The selected generation scope is currently locked.",
                )
            policy_snapshot = self._build_policy_snapshot(
                department,
                term,
                request,
                selected_sections,
                course_offerings,
                faculty_models,
                rooms,
                room_allocations,
                faculty_availability,
                scheduling_constraints,
                scope_revisions,
            )
            snapshot_hash = self._hash_snapshot(policy_snapshot)

            return GenerationScopeSnapshot(
                department=department,
                academic_term=term,
                semester_number=request.semester_number,
                sections=tuple(selected_sections),
                course_offerings=course_offerings,
                faculty=faculty_models,
                rooms=rooms,
                room_allocations=room_allocations,
                faculty_availability=faculty_availability,
                scheduling_constraints=scheduling_constraints,
                policy_snapshot=policy_snapshot,
                scope_revisions=tuple(scope_revisions),
                snapshot_hash=snapshot_hash,
            )
        except GenerationServiceError:
            raise
        except MissingDocumentReferenceError as exc:
            logger.warning(
                "Generation scope has missing catalog references (%s)",
                type(exc).__name__,
            )
            raise GenerationServiceError(
                422,
                "The generation scope references catalog records that do not exist.",
            ) from exc
        except InvalidDocumentRelationshipError as exc:
            logger.warning(
                "Generation scope has invalid catalog relationships (%s)",
                type(exc).__name__,
            )
            raise GenerationServiceError(
                422,
                "The generation scope contains inconsistent catalog relationships.",
            ) from exc
        except ValidationError as exc:
            raise GenerationServiceError(
                422,
                "The generation scope contains inconsistent catalog configuration.",
            ) from exc
        except (PyMongoError, CollectionWasNotInitialized) as exc:
            logger.error(
                "Generation scope load failed (%s)",
                type(exc).__name__,
            )
            raise GenerationServiceError(
                503,
                "The generation database operation failed.",
            ) from exc

    async def _load_confirmed_snapshot(
        self,
        request: GenerationScopeRequest,
        *,
        session: Any,
    ) -> GenerationScopeSnapshot:
        snapshot_record = await (
            ConfirmedAllocationSnapshot.get_pymongo_collection()
        ).find_one(
            {"_id": request.confirmed_snapshot_id},
            session=session,
        )
        if snapshot_record is None:
            raise GenerationServiceError(
                422,
                "The confirmed allocation snapshot does not exist.",
            )
        allocation_snapshot = ConfirmedAllocationSnapshot.model_validate(
            snapshot_record
        )
        if (
            allocation_snapshot.department_id != request.department_id
            or allocation_snapshot.academic_term_id != request.academic_term_id
        ):
            raise GenerationServiceError(
                422,
                "The confirmed allocation snapshot belongs to a different department or academic term.",
            )

        revision_record = await (
            AllocationDraftRevision.get_pymongo_collection()
        ).find_one(
            {"_id": allocation_snapshot.draft_revision_id},
            session=session,
        )
        if (
            revision_record is None
            or revision_record.get("import_id") != allocation_snapshot.import_id
            or revision_record.get("status")
            != AllocationDraftRevisionStatus.CONFIRMED.value
        ):
            raise GenerationServiceError(
                422,
                "The allocation snapshot is not backed by a confirmed draft revision.",
            )

        import_record = await TimetableImport.get_pymongo_collection().find_one(
            {"_id": allocation_snapshot.import_id},
            session=session,
        )
        if (
            import_record is None
            or import_record.get("department_id") != request.department_id
            or import_record.get("academic_term_id") != request.academic_term_id
        ):
            raise GenerationServiceError(
                422,
                "The confirmed allocation snapshot does not match the requested department and academic term.",
            )

        row_records = await (
            ConfirmedAllocationRow.get_pymongo_collection()
        ).find(
            {"snapshot_id": allocation_snapshot.id},
            session=session,
        ).to_list(length=None)
        confirmed_rows = tuple(
            ConfirmedAllocationRow.model_validate(record)
            for record in row_records
        )
        if not verify_confirmed_allocation_content(
            allocation_snapshot,
            confirmed_rows,
        ):
            raise GenerationServiceError(
                422,
                "The confirmed allocation snapshot is incomplete or its content hash is invalid.",
            )

        await validate_document_references(
            allocation_snapshot,
            session=session,
        )
        for confirmed_row in confirmed_rows:
            await validate_document_references(confirmed_row, session=session)

        semesters: set[int] = set()
        section_ids_by_semester: dict[int, set[PydanticObjectId]] = {}
        for confirmed_row in confirmed_rows:
            data = confirmed_row.data
            if (
                data.department_id != allocation_snapshot.department_id
                or data.academic_term_id != allocation_snapshot.academic_term_id
                or data.semester_number is None
                or data.program_id is None
                or data.section_id is None
                or data.course_id is None
                or not data.teacher_ids
            ):
                raise GenerationServiceError(
                    422,
                    f"Confirmed allocation row {data.row_id} is missing required generation mappings.",
                )
            semesters.add(data.semester_number)
            section_ids_by_semester.setdefault(
                data.semester_number,
                set(),
            ).add(data.section_id)
        if not semesters:
            raise GenerationServiceError(
                422,
                "The confirmed allocation snapshot contains no generation rows.",
            )

        catalog_scopes = []
        for semester_number in sorted(semesters):
            catalog_scopes.append(
                await self.load(
                    GenerationScopeRequest(
                        department_id=request.department_id,
                        academic_term_id=request.academic_term_id,
                        semester_number=semester_number,
                        section_ids=sorted(
                            section_ids_by_semester[semester_number],
                            key=str,
                        ),
                    ),
                    session=session,
                )
            )

        first_scope = catalog_scopes[0]
        sections = self._unique_documents(
            section for scope in catalog_scopes for section in scope.sections
        )
        offerings = self._unique_documents(
            offering
            for scope in catalog_scopes
            for offering in scope.course_offerings
        )
        faculty_by_id = {
            item.id: item
            for scope in catalog_scopes
            for item in scope.faculty
        }
        rooms = self._unique_documents(
            room for scope in catalog_scopes for room in scope.rooms
        )
        room_allocations = self._unique_documents(
            item for scope in catalog_scopes for item in scope.room_allocations
        )
        availability = self._unique_documents(
            item
            for scope in catalog_scopes
            for item in scope.faculty_availability
        )
        constraints = self._unique_documents(
            item
            for scope in catalog_scopes
            for item in scope.scheduling_constraints
        )
        revisions_by_key = {}
        for scope in catalog_scopes:
            for revision in scope.scope_revisions:
                existing = revisions_by_key.get(revision.scope_key)
                if existing is not None and existing != revision:
                    raise GenerationServiceError(
                        409,
                        "Catalog revisions changed while loading the confirmed generation scope.",
                    )
                revisions_by_key[revision.scope_key] = revision

        sections_by_id = {item.id: item for item in sections}
        room_ids = {room.id for room in rooms}
        for confirmed_row in confirmed_rows:
            data = confirmed_row.data
            section = sections_by_id.get(data.section_id)
            if (
                section is None
                or section.semester_number != data.semester_number
                or section.program_id != data.program_id
            ):
                raise GenerationServiceError(
                    422,
                    f"Confirmed allocation row {data.row_id} does not match its catalog section and semester.",
                )
            matching_offerings = [
                offering
                for offering in offerings
                if offering.section_id == data.section_id
                and offering.course_id == data.course_id
                and (
                    data.course_offering_id is None
                    or offering.id == data.course_offering_id
                )
                and (
                    offering.component_code == (data.component_code or "").upper()
                    or any(
                        requirement.component_code
                        == (data.component_code or "").upper()
                        for requirement in offering.meeting_requirements
                    )
                )
            ]
            if len(matching_offerings) != 1:
                raise GenerationServiceError(
                    422,
                    f"Confirmed allocation row {data.row_id} does not map to exactly one active course offering.",
                )
            offering = matching_offerings[0]
            if not set(data.teacher_ids).issubset(set(offering.instructor_ids)):
                raise GenerationServiceError(
                    422,
                    f"Confirmed allocation row {data.row_id} has instructor mappings outside its course offering.",
                )
            for faculty_id in data.teacher_ids:
                instructor = faculty_by_id.get(faculty_id)
                if instructor is None or not instructor.is_active:
                    raise GenerationServiceError(
                        422,
                        f"Confirmed allocation row {data.row_id} references unavailable faculty.",
                    )
            referenced_rooms = set(data.general_room_ids)
            if data.specific_room_id is not None:
                referenced_rooms.add(data.specific_room_id)
            if not referenced_rooms.issubset(room_ids):
                raise GenerationServiceError(
                    422,
                    f"Confirmed allocation row {data.row_id} references an inactive or unavailable room.",
                )

        policy_snapshot = self._build_confirmed_policy_snapshot(
            first_scope,
            sections=sections,
            offerings=offerings,
            faculty=tuple(faculty_by_id.values()),
            rooms=rooms,
            room_allocations=room_allocations,
            faculty_availability=availability,
            scheduling_constraints=constraints,
            scope_revisions=tuple(
                revisions_by_key[key] for key in sorted(revisions_by_key)
            ),
            allocation_snapshot=allocation_snapshot,
        )
        return GenerationScopeSnapshot(
            department=first_scope.department,
            academic_term=first_scope.academic_term,
            semester_number=min(semesters),
            sections=sections,
            course_offerings=offerings,
            faculty=tuple(faculty_by_id.values()),
            rooms=rooms,
            room_allocations=room_allocations,
            faculty_availability=availability,
            scheduling_constraints=constraints,
            policy_snapshot=policy_snapshot,
            scope_revisions=tuple(
                revisions_by_key[key] for key in sorted(revisions_by_key)
            ),
            snapshot_hash=self._hash_snapshot(policy_snapshot),
            confirmed_snapshot_id=allocation_snapshot.id,
            allocation_snapshot_hash=allocation_snapshot.content_sha256,
            confirmed_rows=tuple(item.data for item in confirmed_rows),
            semester_numbers=tuple(sorted(semesters)),
            confirmed_working_weekdays=allocation_snapshot.working_weekdays,
        )

    @staticmethod
    def _unique_documents(items: Iterable[Document]) -> tuple[Document, ...]:
        unique = {str(item.id): item for item in items}
        return tuple(unique[key] for key in sorted(unique))

    @staticmethod
    def _build_confirmed_policy_snapshot(
        scope: GenerationScopeSnapshot,
        *,
        sections: Sequence[Document],
        offerings: Sequence[Document],
        faculty: Sequence[Document],
        rooms: Sequence[Document],
        room_allocations: Sequence[Document],
        faculty_availability: Sequence[Document],
        scheduling_constraints: Sequence[Document],
        scope_revisions: Sequence[GenerationScopeRevisionResponse],
        allocation_snapshot: ConfirmedAllocationSnapshot,
    ) -> dict[str, object]:
        def policy(items: Sequence[Document]) -> list[dict[str, object]]:
            return [
                item.model_dump(
                    mode="json",
                    exclude={
                        "created_at",
                        "updated_at",
                        "created_by",
                        "updated_by",
                    },
                )
                for item in items
            ]

        return {
            "department": scope.department.model_dump(mode="json"),
            "academic_term": scope.academic_term.model_dump(mode="json"),
            "faculty_availability_default": scope.policy_snapshot.get(
                "faculty_availability_default"
            ),
            "semester_numbers": sorted(
                {item.semester_number for item in sections}
            ),
            "section_ids": sorted(str(item.id) for item in sections),
            "course_offerings": policy(offerings),
            "faculty": policy(faculty),
            "rooms": policy(rooms),
            "room_allocations": policy(room_allocations),
            "faculty_availability": policy(faculty_availability),
            "scheduling_constraints": policy(scheduling_constraints),
            "scope_revision_snapshot": [
                item.model_dump(mode="json") for item in scope_revisions
            ],
            "confirmed_snapshot_id": str(allocation_snapshot.id),
            "confirmed_content_sha256": allocation_snapshot.content_sha256,
            "confirmed_snapshot_revision": allocation_snapshot.snapshot_revision,
        }

    async def _get(
        self,
        model: type[Document],
        document_id: PydanticObjectId,
        session: Any | None,
    ) -> Document:
        record = await model.get_pymongo_collection().find_one(
            {"_id": document_id},
            session=session,
        )
        if record is None:
            raise GenerationServiceError(
                404,
                "A required generation scope record was not found.",
            )
        return model(**record)

    async def _get_optional(
        self,
        model: type[Document],
        document_id: PydanticObjectId,
        session: Any | None,
    ) -> Document | None:
        record = await model.get_pymongo_collection().find_one(
            {"_id": document_id},
            session=session,
        )
        if record is None:
            return None
        return model(**record)

    async def _find_models(
        self,
        model: type[Document],
        filters: dict[str, Any],
        session: Any | None,
    ) -> tuple[Document, ...]:
        cursor = model.get_pymongo_collection().find(
            filters,
            session=session,
        )
        records = await cursor.to_list(length=None)
        return tuple(model(**record) for record in records)

    @staticmethod
    def _allocation_applies(
        allocation: RoomAllocation,
        department: Department,
        semester_number: int,
        section_ids: set[PydanticObjectId],
    ) -> bool:
        return allocation_applies_to_scope(
            status=allocation.status.value,
            weekdays=tuple(day.value for day in allocation.weekdays),
            allocation_policy=allocation.allocation_policy.value,
            department_id=str(department.id),
            allocation_department_id=(
                str(allocation.department_id)
                if allocation.department_id is not None
                else None
            ),
            allowed_department_ids=(
                tuple(str(value) for value in allocation.allowed_department_ids)
                if allocation.allowed_department_ids is not None
                else None
            ),
            semester_number=semester_number,
            allowed_semester_numbers=(
                tuple(allocation.allowed_semester_numbers)
                if allocation.allowed_semester_numbers is not None
                else None
            ),
            section_ids=tuple(str(value) for value in section_ids),
            allowed_section_ids=(
                tuple(str(value) for value in allocation.allowed_section_ids)
                if allocation.allowed_section_ids is not None
                else None
            ),
        )

    @staticmethod
    def _constraint_applies(
        constraint: SchedulingConstraint,
        department: Department,
        programs: dict[PydanticObjectId, Program],
        sections: Sequence[Section],
        offerings: Sequence[CourseOffering],
        faculty: dict[PydanticObjectId, Faculty],
        rooms: Sequence[Room],
    ) -> bool:
        if constraint.scope_type == ScopeType.INSTITUTION:
            return True
        relevant_ids: dict[ScopeType, set[PydanticObjectId]] = {
            ScopeType.DEPARTMENT: {department.id},
            ScopeType.PROGRAM: set(programs),
            ScopeType.SECTION: {item.id for item in sections},
            ScopeType.COURSE: {item.course_id for item in offerings},
            ScopeType.FACULTY: set(faculty),
            ScopeType.ROOM: {item.id for item in rooms},
        }
        ids = relevant_ids.get(constraint.scope_type)
        return bool(ids and constraint.scope_id in ids)

    async def _validate_ownership(
        self,
        department: Department,
        term: AcademicTerm,
        sections: Sequence[Section],
        offerings: Sequence[CourseOffering],
        faculty: Sequence[Faculty],
        rooms: Sequence[Room],
        room_allocations: Sequence[RoomAllocation],
        faculty_availability: Sequence[FacultyAvailability],
    ) -> None:
        section_ids = {section.id for section in sections}
        for section in sections:
            if section.academic_term_id != term.id:
                raise GenerationServiceError(
                    422,
                    "A selected section is outside the selected academic term.",
                )

        for offering in offerings:
            if offering.section_id not in section_ids:
                raise GenerationServiceError(
                    422,
                    "A course offering is outside the selected sections.",
                )

        faculty_ids = {item.id for item in faculty}
        for availability in faculty_availability:
            if (
                availability.faculty_id not in faculty_ids
                or availability.academic_term_id != term.id
            ):
                raise GenerationServiceError(
                    422,
                    "Faculty availability is outside the selected generation scope.",
                )
            if (
                availability.effective_start_date is not None
                and availability.effective_start_date < term.start_date
            ) or (
                availability.effective_end_date is not None
                and availability.effective_end_date > term.end_date
            ):
                raise GenerationServiceError(
                    422,
                    "Faculty availability effective dates must fall within the selected academic term.",
                )

        room_ids = {item.id for item in rooms}
        for allocation in room_allocations:
            if allocation.room_id not in room_ids:
                raise GenerationServiceError(
                    422,
                    "A room allocation references an unavailable room.",
                )
            if allocation.academic_term_id != term.id:
                raise GenerationServiceError(
                    422,
                    "A room allocation is outside the selected academic term.",
                )

    async def _load_scope_revisions(
        self,
        department: Department,
        term: AcademicTerm,
        sections: Sequence[Section],
        programs: Sequence[Program],
        offerings: Sequence[CourseOffering],
        courses: Sequence[Course],
        faculty: Sequence[Faculty],
        rooms: Sequence[Room],
        room_allocations: Sequence[RoomAllocation],
        faculty_availability: Sequence[FacultyAvailability],
        constraints: Sequence[SchedulingConstraint],
        session: Any | None,
    ) -> list[GenerationScopeRevisionResponse]:
        keys = {
            catalog_collection_scope_key(model.Settings.name)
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
            )
        }

        def add_entity(
            model: type[Document],
            identifier: PydanticObjectId | None,
        ) -> None:
            if identifier is not None:
                keys.add(
                    catalog_entity_scope_key(model.Settings.name, identifier)
                )

        add_entity(Department, department.id)
        add_entity(AcademicTerm, term.id)
        for item in programs:
            add_entity(Program, item.id)
            add_entity(Department, item.department_id)
        for item in sections:
            add_entity(Section, item.id)
            add_entity(Program, item.program_id)
            add_entity(AcademicTerm, item.academic_term_id)
            keys.add(
                section_membership_scope_key(item.id, item.academic_term_id)
            )
        for item in offerings:
            add_entity(CourseOffering, item.id)
            add_entity(Section, item.section_id)
            add_entity(Course, item.course_id)
            for faculty_id in item.instructor_ids:
                add_entity(Faculty, faculty_id)
        for item in courses:
            add_entity(Course, item.id)
        for item in faculty:
            add_entity(Faculty, item.id)
        for item in rooms:
            add_entity(Room, item.id)
        for item in room_allocations:
            add_entity(RoomAllocation, item.id)
            add_entity(Room, item.room_id)
            add_entity(AcademicTerm, item.academic_term_id)
            keys.add(
                room_allocation_scope_key(item.room_id, item.academic_term_id)
            )
        for item in faculty_availability:
            add_entity(FacultyAvailability, item.id)
            add_entity(Faculty, item.faculty_id)
            add_entity(AcademicTerm, item.academic_term_id)
            keys.add(
                faculty_availability_scope_key(
                    item.faculty_id,
                    item.academic_term_id,
                )
            )
        for item in constraints:
            add_entity(SchedulingConstraint, item.id)
            add_entity(AcademicTerm, item.effective_term_id)
            term_key = (
                str(item.effective_term_id)
                if item.effective_term_id
                else "all"
            )
            keys.add(
                f"scheduling_constraint:scope:{item.scope_key}:term:{term_key}"
            )
            if (
                item.constraint_code
                == FACULTY_AVAILABILITY_DEFAULT_CONSTRAINT
            ):
                keys.add(faculty_availability_default_scope_key())
        keys.add(faculty_availability_default_scope_key())

        revisions: list[GenerationScopeRevisionResponse] = []
        for scope_key in sorted(keys):
            record = (
                await ValidationScopeRevision
                .get_pymongo_collection()
                .find_one({"scope_key": scope_key}, session=session)
            )
            if record is None:
                revisions.append(
                    GenerationScopeRevisionResponse(
                        scope_key=scope_key,
                        revision=0,
                        fencing_token=0,
                    )
                )
                continue
            pinned = ValidationScopeRevision(**record)
            revisions.append(
                GenerationScopeRevisionResponse(
                    scope_key=pinned.scope_key,
                    revision=pinned.revision,
                    fencing_token=pinned.fencing_token,
                    lock_owner=pinned.lock_owner,
                    lock_expires_at=pinned.lock_expires_at,
                    pending_operation_id=pinned.pending_operation_id,
                )
            )
        return revisions

    @staticmethod
    def _build_policy_snapshot(
        department: Department,
        term: AcademicTerm,
        request: GenerationScopeRequest,
        sections: Sequence[Section],
        offerings: Sequence[CourseOffering],
        faculty: Sequence[Faculty],
        rooms: Sequence[Room],
        room_allocations: Sequence[RoomAllocation],
        faculty_availability: Sequence[FacultyAvailability],
        constraints: Sequence[SchedulingConstraint],
        revisions: Sequence[GenerationScopeRevisionResponse],
    ) -> dict[str, object]:
        def policy(items: Sequence[Document]) -> list[dict[str, object]]:
            return [
                item.model_dump(
                    mode="json",
                    exclude={"created_at", "updated_at", "created_by", "updated_by"},
                )
                for item in items
            ]

        availability_defaults = [
            item
            for item in constraints
            if item.constraint_code
            == FACULTY_AVAILABILITY_DEFAULT_CONSTRAINT
        ]
        if len(availability_defaults) > 1:
            availability_default: object = "invalid_multiple_defaults"
        elif not availability_defaults:
            availability_default = None
        elif availability_defaults[0].faculty_availability_default is None:
            availability_default = "invalid_unconfigured_default"
        else:
            availability_default = (
                availability_defaults[0]
                .faculty_availability_default
                .value
            )

        return {
            "department": department.model_dump(mode="json"),
            "academic_term": term.model_dump(mode="json"),
            "semester_number": request.semester_number,
            "section_ids": [str(item.id) for item in sections],
            "faculty_availability_default": availability_default,
            "course_offerings": policy(offerings),
            "faculty": policy(faculty),
            "rooms": policy(rooms),
            "room_allocations": policy(room_allocations),
            "faculty_availability": policy(faculty_availability),
            "scheduling_constraints": policy(constraints),
            "scope_revision_snapshot": [
                item.model_dump(mode="json") for item in revisions
            ],
        }

    @staticmethod
    def _hash_snapshot(snapshot: dict[str, object]) -> str:
        canonical = json.dumps(
            snapshot,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

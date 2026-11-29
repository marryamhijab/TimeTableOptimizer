"""Catalog CRUD operations and application-level relationship checks."""

import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timezone
from typing import Any

from beanie import Document, PydanticObjectId
from beanie.exceptions import CollectionWasNotInitialized
from pymongo import ASCENDING
from pymongo.errors import DuplicateKeyError, OperationFailure, PyMongoError
from pydantic import BaseModel, ValidationError

from app.core.exceptions import CatalogServiceError
from app.models.base import (
    ActorIdentity,
    ActiveStatus,
    AllocationPolicy,
    FacultyAvailabilityDefaultPolicy,
    ScopeType,
    system_actor,
)
from app.models.catalog import (
    AcademicTerm,
    AcademicTermStatus,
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
    SharedResource,
)
from app.models.timetable import Timetable, TimetableEntry, TimetableStatus
from app.models.validation import ValidationScopeRevision
from app.services.references import (
    InvalidDocumentRelationshipError,
    MissingDocumentReferenceError,
    validate_document_references,
)
from app.services.scope_keys import (
    catalog_collection_scope_key,
    catalog_entity_scope_key,
    faculty_availability_default_scope_key,
    faculty_availability_scope_key,
    room_allocation_scope_key,
    section_membership_scope_key,
)

logger = logging.getLogger(__name__)
DEFAULT_PAGE_SIZE = 25
MAX_PAGE_SIZE = 100
MAX_OFFSET = 100_000


class CatalogService:
    """Persists validated catalog records and provides paginated queries."""

    async def list(
        self,
        model: type[Document],
        *,
        filters: dict[str, Any],
        page: int,
        page_size: int,
    ) -> tuple[list[Document], int]:
        if page < 1:
            raise CatalogServiceError(422, "page must be at least 1.")
        if not 1 <= page_size <= MAX_PAGE_SIZE:
            raise CatalogServiceError(
                422, f"page_size must be between 1 and {MAX_PAGE_SIZE}."
            )
        if (page - 1) * page_size > MAX_OFFSET:
            raise CatalogServiceError(
                422,
                f"The requested page exceeds the maximum offset of {MAX_OFFSET}.",
            )
        try:
            collection = model.get_pymongo_collection()
            cursor = (
                collection.find(filters)
                .sort([("created_at", -1), ("_id", ASCENDING)])
                .skip((page - 1) * page_size)
                .limit(page_size)
            )
            documents = await cursor.to_list(length=page_size)
            total = await collection.count_documents(filters)
            return [model(**item) for item in documents], total
        except (PyMongoError, CollectionWasNotInitialized) as exc:
            logger.error("Catalog list failed for %s (%s)", model.Settings.name, type(exc).__name__)
            raise CatalogServiceError(503, "The catalog database operation failed.") from exc

    async def get(
        self, model: type[Document], document_id: PydanticObjectId
    ) -> Document:
        try:
            document = await model.get(document_id)
        except (PyMongoError, CollectionWasNotInitialized) as exc:
            logger.error("Catalog read failed for %s (%s)", model.Settings.name, type(exc).__name__)
            raise CatalogServiceError(503, "The catalog database operation failed.") from exc
        if document is None:
            raise CatalogServiceError(404, "Catalog record not found.")
        return document

    async def get_faculty_availability_default(
        self,
    ) -> FacultyAvailabilityDefaultPolicy | None:
        """Return None when no active institution default is configured."""
        try:
            record = await SchedulingConstraint.get_pymongo_collection().find_one(
                {
                    "constraint_code": FACULTY_AVAILABILITY_DEFAULT_CONSTRAINT,
                    "scope_type": ScopeType.INSTITUTION.value,
                    "scope_key": "institution",
                    "effective_term_id": None,
                    "status": ActiveStatus.ACTIVE.value,
                }
            )
            if record is None:
                return None
            constraint = SchedulingConstraint(**record)
            return constraint.faculty_availability_default
        except (PyMongoError, CollectionWasNotInitialized) as exc:
            logger.error(
                "Faculty availability default lookup failed (%s)",
                type(exc).__name__,
            )
            raise CatalogServiceError(
                503,
                "The catalog database operation failed.",
            ) from exc

    async def create(
        self,
        model: type[Document],
        payload: BaseModel,
        *,
        actor: ActorIdentity | None = None,
    ) -> Document:
        now = datetime.now(timezone.utc)
        actor_identity = actor or system_actor()
        try:
            document = model(
                id=PydanticObjectId(),
                **payload.model_dump(mode="python"),
                created_at=now,
                updated_at=now,
                created_by=actor_identity,
                updated_by=actor_identity,
            )
            async def operation(session: Any | None) -> Document:
                scope_keys = await self._catalog_scope_keys(
                    document,
                    session=session,
                )
                await self._increment_validation_scope_revisions(
                    scope_keys,
                    session=session,
                )
                await validate_document_references(document, session=session)
                await self._validate_catalog_rules(
                    document,
                    exclude_id=None,
                    session=session,
                )
                await document.insert(session=session)
                return document

            return await self._run_mutation(model, operation)
        except CatalogServiceError:
            raise
        except DuplicateKeyError as exc:
            raise CatalogServiceError(
                409, "A catalog record with the same unique key already exists."
            ) from exc
        except (MissingDocumentReferenceError, InvalidDocumentRelationshipError) as exc:
            raise CatalogServiceError(422, str(exc)) from exc
        except ValidationError as exc:
            raise CatalogServiceError(
                422, self._validation_message(exc)
            ) from exc
        except (PyMongoError, CollectionWasNotInitialized) as exc:
            logger.error("Catalog create failed for %s (%s)", model.Settings.name, type(exc).__name__)
            raise CatalogServiceError(503, "The catalog database operation failed.") from exc

    async def update(
        self,
        model: type[Document],
        document_id: PydanticObjectId,
        payload: BaseModel,
        *,
        actor: ActorIdentity | None = None,
    ) -> Document:
        try:
            async def operation(session: Any | None) -> Document:
                existing = await self._get_in_session(model, document_id, session)
                changes = payload.model_dump(mode="python", exclude_unset=True)
                if not changes:
                    return existing
                values = existing.model_dump(mode="python", exclude={"id"})
                values.update(changes)
                values.update(
                    id=existing.id,
                    updated_at=datetime.now(timezone.utc),
                    updated_by=actor or system_actor(),
                )
                self._increment_document_revision(existing, values)
                updated = model(**values)
                scope_keys = await self._catalog_scope_keys(
                    existing,
                    session=session,
                )
                scope_keys.update(
                    await self._catalog_scope_keys(updated, session=session)
                )
                await self._increment_validation_scope_revisions(
                    scope_keys,
                    session=session,
                )
                await validate_document_references(updated, session=session)
                await self._validate_catalog_rules(
                    updated,
                    exclude_id=document_id,
                    session=session,
                    previous=existing,
                )
                await self._validate_deactivation(updated, session=session)
                await updated.replace(session=session)
                return updated

            return await self._run_mutation(model, operation)
        except CatalogServiceError:
            raise
        except DuplicateKeyError as exc:
            raise CatalogServiceError(
                409, "A catalog record with the same unique key already exists."
            ) from exc
        except (MissingDocumentReferenceError, InvalidDocumentRelationshipError) as exc:
            raise CatalogServiceError(422, str(exc)) from exc
        except ValidationError as exc:
            raise CatalogServiceError(
                422, self._validation_message(exc)
            ) from exc
        except (PyMongoError, CollectionWasNotInitialized) as exc:
            logger.error("Catalog update failed for %s (%s)", model.Settings.name, type(exc).__name__)
            raise CatalogServiceError(503, "The catalog database operation failed.") from exc

    async def deactivate(
        self,
        model: type[Document],
        document_id: PydanticObjectId,
        *,
        actor: ActorIdentity | None = None,
    ) -> Document:
        """Deactivate instead of physically deleting referenced catalog data."""
        try:
            async def operation(session: Any | None) -> Document:
                existing = await self._get_in_session(model, document_id, session)
                updates = self._deactivation_values(existing)
                if not updates:
                    raise CatalogServiceError(
                        405, "This catalog record does not support deactivation."
                    )
                values = existing.model_dump(mode="python", exclude={"id"})
                values.update(updates)
                values.update(
                    id=existing.id,
                    updated_at=datetime.now(timezone.utc),
                    updated_by=actor or system_actor(),
                )
                self._increment_document_revision(existing, values)
                updated = model(**values)
                scope_keys = await self._catalog_scope_keys(
                    existing,
                    session=session,
                )
                scope_keys.update(
                    await self._catalog_scope_keys(updated, session=session)
                )
                await self._increment_validation_scope_revisions(
                    scope_keys,
                    session=session,
                )
                await self._validate_deactivation(updated, session=session)
                await updated.replace(session=session)
                return updated

            return await self._run_mutation(model, operation)
        except CatalogServiceError:
            raise
        except DuplicateKeyError as exc:
            raise CatalogServiceError(
                409, "A catalog record with the same unique key already exists."
            ) from exc
        except ValidationError as exc:
            raise CatalogServiceError(
                422, self._validation_message(exc)
            ) from exc
        except (PyMongoError, CollectionWasNotInitialized) as exc:
            logger.error(
                "Catalog deactivation failed for %s (%s)",
                model.Settings.name,
                type(exc).__name__,
            )
            raise CatalogServiceError(503, "The catalog database operation failed.") from exc

    async def _run_mutation(
        self,
        model: type[Document],
        operation: Callable[[Any | None], Awaitable[Document]],
    ) -> Document:
        collection = model.get_pymongo_collection()
        try:
            async with collection.database.client.start_session() as session:
                async with await session.start_transaction():
                    return await operation(session)
        except DuplicateKeyError:
            raise
        except (OperationFailure, NotImplementedError) as exc:
            logger.warning(
                "Catalog transaction failed for %s (%s)",
                model.Settings.name,
                type(exc).__name__,
            )
            raise CatalogServiceError(
                503,
                "Catalog changes require MongoDB transactions; no changes were applied.",
            ) from exc

    async def _get_in_session(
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
            raise CatalogServiceError(404, "Catalog record not found.")
        return model(**record)

    async def _validate_catalog_rules(
        self,
        document: Document,
        *,
        exclude_id: PydanticObjectId | None,
        session: Any | None,
        previous: Document | None = None,
    ) -> None:
        if isinstance(document, AcademicTerm):
            await self._validate_term_change(document, session=session)
        elif isinstance(document, Program):
            department = await self._fetch(
                Department, document.department_id, session=session
            )
            if not department.is_active:
                raise CatalogServiceError(
                    422, "Programs must belong to an active department."
                )
            if (
                previous is not None
                and previous.department_id != document.department_id
                and await Section.get_pymongo_collection().count_documents(
                    {"program_id": document.id, "is_active": True},
                    session=session,
                )
            ):
                raise CatalogServiceError(
                    409,
                    "A program's department cannot change while it has active sections.",
                )
        elif isinstance(document, Section):
            program = await self._fetch(
                Program, document.program_id, session=session
            )
            if not program.is_active:
                raise CatalogServiceError(
                    422, "A section must reference an active program."
                )
            term = await self._fetch(
                AcademicTerm, document.academic_term_id, session=session
            )
            structural_fields = (
                "program_id",
                "academic_term_id",
                "semester_number",
            )
            structural_relationships_changed = previous is None or any(
                getattr(previous, field) != getattr(document, field)
                for field in structural_fields
            )
            if structural_relationships_changed and term.status in (
                AcademicTermStatus.COMPLETED,
                AcademicTermStatus.ARCHIVED,
            ):
                raise CatalogServiceError(
                    422, "A section cannot be created or moved into a closed term."
                )
            if previous is not None and structural_relationships_changed:
                if await CourseOffering.get_pymongo_collection().count_documents(
                    {
                        "section_id": document.id,
                        "status": ActiveStatus.ACTIVE.value,
                    },
                    session=session,
                ):
                    raise CatalogServiceError(
                        409,
                        "A section's program, term, or semester cannot change while it has active course offerings.",
                    )
                if await RoomAllocation.get_pymongo_collection().count_documents(
                    {
                        "allowed_section_ids": document.id,
                        "status": ActiveStatus.ACTIVE.value,
                    },
                    session=session,
                ):
                    raise CatalogServiceError(
                        409,
                        "A section's program, term, or semester cannot change while active room allocations depend on it.",
                    )
                if await TimetableEntry.get_pymongo_collection().count_documents(
                    {"section_id": document.id},
                    session=session,
                ):
                    raise CatalogServiceError(
                        409,
                        "A section's program, term, or semester cannot change while timetable entries reference it.",
                    )
        elif isinstance(document, CourseOffering):
            section = await self._fetch(
                Section, document.section_id, session=session
            )
            course = await self._fetch(Course, document.course_id, session=session)
            if document.status == ActiveStatus.ACTIVE:
                program = await self._fetch(
                    Program, section.program_id, session=session
                )
                term = await self._fetch(
                    AcademicTerm, section.academic_term_id, session=session
                )
                if (
                    not section.is_active
                    or not program.is_active
                    or not course.is_active
                ):
                    raise CatalogServiceError(
                        422,
                        "Active course offerings require an active section, program, and course.",
                    )
                if term.status in (
                    AcademicTermStatus.COMPLETED,
                    AcademicTermStatus.ARCHIVED,
                ):
                    raise CatalogServiceError(
                        422,
                        "An active course offering cannot belong to a closed academic term.",
                    )
                for faculty_id in document.instructor_ids:
                    faculty = await self._fetch(
                        Faculty, faculty_id, session=session
                    )
                    if not faculty.is_active:
                        raise CatalogServiceError(
                            422,
                            "Course offering instructors must be active faculty.",
                        )
                    if (
                        faculty.eligible_course_ids is not None
                        and document.course_id not in faculty.eligible_course_ids
                    ):
                        raise CatalogServiceError(
                            422,
                            "A course offering instructor is not eligible for this course.",
                        )
        elif isinstance(document, Faculty):
            if document.department_id is not None:
                department = await self._fetch(
                    Department, document.department_id, session=session
                )
                if not department.is_active:
                    raise CatalogServiceError(
                        422, "Faculty must belong to an active department."
                    )
            if document.id is not None and document.eligible_course_ids is not None:
                offerings = await CourseOffering.get_pymongo_collection().find(
                    {
                        "instructor_ids": document.id,
                        "status": ActiveStatus.ACTIVE.value,
                    },
                    session=session,
                ).to_list(length=None)
                if any(
                    offering["course_id"] not in document.eligible_course_ids
                    for offering in offerings
                ):
                    raise CatalogServiceError(
                        409,
                        "Faculty eligibility cannot be changed while active course offerings assign an ineligible course.",
                    )
        elif isinstance(document, Room):
            if document.department_id is not None:
                department = await self._fetch(
                    Department, document.department_id, session=session
                )
                if not department.is_active:
                    raise CatalogServiceError(
                        422, "Rooms must belong to an active department."
                    )
            if (
                previous is not None
                and previous.department_id != document.department_id
            ):
                records = await RoomAllocation.get_pymongo_collection().find(
                    {
                        "room_id": document.id,
                        "status": ActiveStatus.ACTIVE.value,
                    },
                    session=session,
                ).to_list(length=None)
                if any(
                    record["allocation_policy"]
                    == AllocationPolicy.DEPARTMENT_EXCLUSIVE.value
                    and record.get("department_id") != document.department_id
                    for record in records
                ):
                    raise CatalogServiceError(
                        409,
                        "A room's department cannot change while incompatible exclusive allocations are active.",
                    )
        elif isinstance(document, RoomAllocation):
            await self._validate_room_allocation(
                document,
                exclude_id=exclude_id,
                session=session,
            )
        elif isinstance(document, SchedulingConstraint):
            expected_scope_key = (
                "institution"
                if document.scope_type.value == "institution"
                else f"{document.scope_type.value}:{document.scope_id}"
            )
            if document.scope_key != expected_scope_key:
                raise CatalogServiceError(
                    422, "scope_key must match scope_type and scope_id."
                )
            if document.status == ActiveStatus.ACTIVE:
                if document.scope_type != ScopeType.INSTITUTION:
                    scope_models: dict[ScopeType, type[Document]] = {
                        ScopeType.DEPARTMENT: Department,
                        ScopeType.PROGRAM: Program,
                        ScopeType.SECTION: Section,
                        ScopeType.COURSE: Course,
                        ScopeType.FACULTY: Faculty,
                        ScopeType.ROOM: Room,
                        ScopeType.RESOURCE: SharedResource,
                        ScopeType.TIMETABLE: Timetable,
                    }
                    scoped_document = await self._fetch(
                        scope_models[document.scope_type],
                        document.scope_id,
                        session=session,
                    )
                    if not self._is_scope_active(
                        document.scope_type,
                        scoped_document,
                    ):
                        raise CatalogServiceError(
                            422,
                            "An active scheduling constraint must target an active entity.",
                        )
                if document.effective_term_id is not None:
                    term = await self._fetch(
                        AcademicTerm,
                        document.effective_term_id,
                        session=session,
                    )
                    if term.status in (
                        AcademicTermStatus.COMPLETED,
                        AcademicTermStatus.ARCHIVED,
                    ):
                        raise CatalogServiceError(
                            422,
                            "An active scheduling constraint cannot target a closed academic term.",
                        )
        elif isinstance(document, FacultyAvailability):
            faculty = await self._fetch(
                Faculty, document.faculty_id, session=session
            )
            term = await self._fetch(
                AcademicTerm, document.academic_term_id, session=session
            )
            if document.status == ActiveStatus.ACTIVE:
                if not faculty.is_active:
                    raise CatalogServiceError(
                        422, "Active availability must reference active faculty."
                    )
                if term.status in (
                    AcademicTermStatus.COMPLETED,
                    AcademicTermStatus.ARCHIVED,
                ):
                    raise CatalogServiceError(
                        422, "Availability cannot be active in a closed academic term."
                    )
                if (
                    document.effective_start_date is not None
                    and document.effective_start_date < term.start_date
                ) or (
                    document.effective_end_date is not None
                    and document.effective_end_date > term.end_date
                ):
                    raise CatalogServiceError(
                        422,
                        "Availability effective dates must fall within its academic term.",
                    )

    async def _validate_term_change(
        self,
        term: AcademicTerm,
        *,
        session: Any | None,
    ) -> None:
        if term.id is None:
            return
        policy_models = (RoomAllocation, FacultyAvailability)
        for model in policy_models:
            records = await model.get_pymongo_collection().find(
                {
                    "academic_term_id": term.id,
                    "status": ActiveStatus.ACTIVE.value,
                },
                session=session,
            ).to_list(length=None)
            for record in records:
                policy = model(**record)
                if (
                    policy.effective_start_date is not None
                    and policy.effective_start_date < term.start_date
                ) or (
                    policy.effective_end_date is not None
                    and policy.effective_end_date > term.end_date
                ):
                    raise CatalogServiceError(
                        409,
                        "The term dates cannot exclude an active room or faculty policy.",
                    )

    async def _validate_room_allocation(
        self,
        allocation: RoomAllocation,
        *,
        exclude_id: PydanticObjectId | None,
        session: Any | None,
    ) -> None:
        room = await self._fetch(Room, allocation.room_id, session=session)
        term = await self._fetch(
            AcademicTerm, allocation.academic_term_id, session=session
        )
        if (
            allocation.allocation_policy == AllocationPolicy.DEPARTMENT_EXCLUSIVE
            and allocation.scope_key != f"department:{allocation.department_id}"
        ):
            raise CatalogServiceError(
                422, "Exclusive allocation scope_key must identify its owner department."
            )
        if (
            allocation.department_id is not None
            and allocation.scope_key != f"department:{allocation.department_id}"
        ):
            raise CatalogServiceError(
                422, "Department-specific allocation scope_key must match department_id."
            )
        for section_id in allocation.allowed_section_ids or []:
            section = await self._fetch(Section, section_id, session=session)
            if section.academic_term_id != allocation.academic_term_id:
                raise CatalogServiceError(
                    422, "Allowed sections must belong to the allocation's term."
                )
            if not section.is_active:
                raise CatalogServiceError(422, "Allowed sections must be active.")
            if allocation.allowed_semester_numbers is not None and (
                section.semester_number not in allocation.allowed_semester_numbers
            ):
                raise CatalogServiceError(
                    422,
                    "An allowed section conflicts with allowed semester restrictions.",
                )
            program = await self._fetch(
                Program, section.program_id, session=session
            )
            if not program.is_active:
                raise CatalogServiceError(
                    422, "Allowed sections must belong to active programs."
                )
            department = await self._fetch(
                Department, program.department_id, session=session
            )
            if not department.is_active:
                raise CatalogServiceError(
                    422,
                    "Allowed sections must belong to active departments.",
                )
            if allocation.department_id is not None and (
                program.department_id != allocation.department_id
            ):
                raise CatalogServiceError(
                    422,
                    "Allowed sections must belong to the allocation department.",
                )
            if allocation.allowed_department_ids is not None and (
                program.department_id not in allocation.allowed_department_ids
            ):
                raise CatalogServiceError(
                    422,
                    "Allowed sections must satisfy allowed department restrictions.",
                )

        if allocation.status != ActiveStatus.ACTIVE:
            return
        if not room.is_active:
            raise CatalogServiceError(
                422, "Active room allocations must reference an active room."
            )
        if term.status in (
            AcademicTermStatus.COMPLETED,
            AcademicTermStatus.ARCHIVED,
        ):
            raise CatalogServiceError(
                422, "Room allocations cannot be active in a closed academic term."
            )
        if allocation.department_id is not None:
            owner_department = await self._fetch(
                Department,
                allocation.department_id,
                session=session,
            )
            if not owner_department.is_active:
                raise CatalogServiceError(
                    422,
                    "Active room allocations must reference an active department.",
                )
        for department_id in allocation.allowed_department_ids or []:
            department = await self._fetch(
                Department,
                department_id,
                session=session,
            )
            if not department.is_active:
                raise CatalogServiceError(
                    422,
                    "Active room allocations cannot authorize inactive departments.",
                )
        if (
            allocation.allocation_policy
            == AllocationPolicy.DEPARTMENT_EXCLUSIVE
            and room.department_id != allocation.department_id
        ):
            raise CatalogServiceError(
                422,
                "A department-exclusive allocation must match the room's owning department.",
            )
        if (
            allocation.effective_start_date is not None
            and allocation.effective_start_date < term.start_date
        ) or (
            allocation.effective_end_date is not None
            and allocation.effective_end_date > term.end_date
        ):
            raise CatalogServiceError(
                422,
                "Room allocation effective dates must fall within its academic term.",
            )
        collection = RoomAllocation.get_pymongo_collection()
        cursor = collection.find(
            {
                "room_id": allocation.room_id,
                "academic_term_id": allocation.academic_term_id,
                "status": ActiveStatus.ACTIVE.value,
            },
            session=session,
        )
        existing_records = await cursor.to_list(length=None)
        for record in existing_records:
            if exclude_id is not None and record["_id"] == exclude_id:
                continue
            existing = RoomAllocation(**record)
            if self._allocations_overlap(allocation, existing) and self._policies_conflict(
                allocation, existing
            ):
                raise CatalogServiceError(
                    409,
                    "The room allocation overlaps an incompatible active allocation.",
                )

    @staticmethod
    def _allocations_overlap(
        left: RoomAllocation, right: RoomAllocation
    ) -> bool:
        if not set(left.weekdays).intersection(right.weekdays):
            return False
        if left.start_minute >= right.end_minute or right.start_minute >= left.end_minute:
            return False
        left_start = left.effective_start_date or date.min
        left_end = left.effective_end_date or date.max
        right_start = right.effective_start_date or date.min
        right_end = right.effective_end_date or date.max
        return left_start <= right_end and right_start <= left_end

    @staticmethod
    def _policies_conflict(
        left: RoomAllocation, right: RoomAllocation
    ) -> bool:
        if (
            left.allocation_policy == AllocationPolicy.SHARED
            and right.allocation_policy == AllocationPolicy.SHARED
        ):
            return False
        if (
            left.allocation_policy == AllocationPolicy.DEPARTMENT_EXCLUSIVE
            and right.allocation_policy == AllocationPolicy.DEPARTMENT_EXCLUSIVE
        ):
            return left.department_id != right.department_id

        shared = (
            left
            if left.allocation_policy == AllocationPolicy.SHARED
            else right
        )
        exclusive = (
            right
            if shared is left
            else left
        )
        shared_departments = shared.allowed_department_ids
        if shared_departments is None:
            if shared.department_id is None:
                return True
            shared_departments = [shared.department_id]
        return any(
            department_id != exclusive.department_id
            for department_id in shared_departments
        )

    async def _validate_deactivation(
        self, document: Document, *, session: Any | None
    ) -> None:
        blockers: tuple[tuple[type[Document], dict[str, Any]], ...] = ()
        if isinstance(document, Department) and not document.is_active:
            blockers = (
                (Program, {"department_id": document.id, "is_active": True}),
                (Faculty, {"department_id": document.id, "is_active": True}),
                (Room, {"department_id": document.id, "is_active": True}),
                (
                    RoomAllocation,
                    {
                        "$or": [
                            {"department_id": document.id},
                            {"allowed_department_ids": document.id},
                        ],
                        "status": ActiveStatus.ACTIVE.value,
                    },
                ),
            )
        elif isinstance(document, Program) and not document.is_active:
            blockers = ((Section, {"program_id": document.id, "is_active": True}),)
        elif isinstance(document, AcademicTerm) and document.status in (
            AcademicTermStatus.COMPLETED,
            AcademicTermStatus.ARCHIVED,
        ):
            blockers = (
                (
                    RoomAllocation,
                    {
                        "academic_term_id": document.id,
                        "status": ActiveStatus.ACTIVE.value,
                    },
                ),
                (
                    FacultyAvailability,
                    {
                        "academic_term_id": document.id,
                        "status": ActiveStatus.ACTIVE.value,
                    },
                ),
            )
            if document.status == AcademicTermStatus.ARCHIVED:
                blockers += (
                    (Section, {"academic_term_id": document.id, "is_active": True}),
                    (
                        self._timetable_model(),
                        {
                            "academic_term_id": document.id,
                            "status": TimetableStatus.ACTIVE.value,
                        },
                    ),
                )
            sections = await Section.get_pymongo_collection().find(
                {"academic_term_id": document.id},
                {"_id": 1},
                session=session,
            ).to_list(length=None)
            section_ids = [record["_id"] for record in sections]
            if section_ids and await CourseOffering.get_pymongo_collection().count_documents(
                {
                    "section_id": {"$in": section_ids},
                    "status": ActiveStatus.ACTIVE.value,
                },
                session=session,
            ):
                raise CatalogServiceError(
                    409,
                    "An academic term cannot be closed while active course offerings depend on it.",
                )
        elif isinstance(document, Course) and not document.is_active:
            blockers = ((CourseOffering, {"course_id": document.id, "status": "active"}),)
        elif isinstance(document, Section) and not document.is_active:
            blockers = (
                (
                    CourseOffering,
                    {
                        "section_id": document.id,
                        "status": ActiveStatus.ACTIVE.value,
                    },
                ),
                (
                    RoomAllocation,
                    {
                        "allowed_section_ids": document.id,
                        "status": ActiveStatus.ACTIVE.value,
                    },
                ),
            )
        elif isinstance(document, Faculty) and not document.is_active:
            blockers = (
                (CourseOffering, {"instructor_ids": document.id, "status": "active"}),
                (FacultyAvailability, {"faculty_id": document.id, "status": "active"}),
            )
        elif isinstance(document, Room) and not document.is_active:
            blockers = ((RoomAllocation, {"room_id": document.id, "status": "active"}),)

        for model, query in blockers:
            count = await model.get_pymongo_collection().count_documents(
                query,
                session=session,
            )
            if count:
                raise CatalogServiceError(
                    409,
                    "This record has active dependent catalog records and cannot be deactivated.",
                )

    @staticmethod
    def _timetable_model() -> type[Document]:
        from app.models.timetable import Timetable

        return Timetable

    @staticmethod
    def _is_scope_active(
        scope_type: ScopeType,
        document: Document,
    ) -> bool:
        if scope_type == ScopeType.TIMETABLE:
            return document.status == TimetableStatus.ACTIVE
        return bool(getattr(document, "is_active", False))

    @staticmethod
    def _deactivation_values(document: Document) -> dict[str, Any]:
        if hasattr(document, "is_active"):
            return {"is_active": False}
        if hasattr(document, "status"):
            if isinstance(document, AcademicTerm):
                return {"status": AcademicTermStatus.ARCHIVED}
            return {"status": ActiveStatus.INACTIVE}
        return {}

    @staticmethod
    async def _fetch(
        model: type[Document],
        document_id: PydanticObjectId,
        *,
        session: Any | None,
    ) -> Document:
        document = await model.get_pymongo_collection().find_one(
            {"_id": document_id},
            session=session,
        )
        if document is None:
            raise CatalogServiceError(422, f"Referenced {model.Settings.name} record does not exist.")
        return model(**document)

    async def _catalog_scope_keys(
        self,
        document: Document,
        *,
        session: Any | None,
    ) -> set[str]:
        collection_name = document.Settings.name
        keys = {catalog_collection_scope_key(collection_name)}

        def add_reference(model: type[Document], identifier: Any) -> None:
            if identifier is not None:
                keys.add(catalog_entity_scope_key(model.Settings.name, identifier))

        add_reference(type(document), document.id)

        if isinstance(document, Program):
            add_reference(Department, document.department_id)
        elif isinstance(document, Section):
            add_reference(Program, document.program_id)
            add_reference(AcademicTerm, document.academic_term_id)
            if document.id is not None:
                keys.add(
                    section_membership_scope_key(
                        document.id,
                        document.academic_term_id,
                    )
                )
        elif isinstance(document, CourseOffering):
            add_reference(Course, document.course_id)
            for faculty_id in document.instructor_ids:
                add_reference(Faculty, faculty_id)
            section = await self._fetch(
                Section,
                document.section_id,
                session=session,
            )
            add_reference(Section, section.id)
            add_reference(Program, section.program_id)
            add_reference(AcademicTerm, section.academic_term_id)
            if section.id is not None:
                keys.add(
                    section_membership_scope_key(
                        section.id,
                        section.academic_term_id,
                    )
                )
        elif isinstance(document, Faculty):
            add_reference(Department, document.department_id)
            for course_id in document.eligible_course_ids or []:
                add_reference(Course, course_id)
        elif isinstance(document, Room):
            add_reference(Department, document.department_id)
        elif isinstance(document, RoomAllocation):
            add_reference(Room, document.room_id)
            add_reference(AcademicTerm, document.academic_term_id)
            add_reference(Department, document.department_id)
            for department_id in document.allowed_department_ids or []:
                add_reference(Department, department_id)
            for section_id in document.allowed_section_ids or []:
                add_reference(Section, section_id)
            keys.add(
                room_allocation_scope_key(
                    document.room_id,
                    document.academic_term_id,
                )
            )
            for section_id in document.allowed_section_ids or []:
                section = await self._fetch(
                    Section,
                    section_id,
                    session=session,
                )
                keys.add(
                    section_membership_scope_key(
                        section.id,
                        section.academic_term_id,
                    )
                )
        elif isinstance(document, FacultyAvailability):
            add_reference(Faculty, document.faculty_id)
            add_reference(AcademicTerm, document.academic_term_id)
            keys.add(
                faculty_availability_scope_key(
                    document.faculty_id,
                    document.academic_term_id,
                )
            )
        elif isinstance(document, SchedulingConstraint):
            if document.scope_type != ScopeType.INSTITUTION:
                scope_models: dict[ScopeType, type[Document]] = {
                    ScopeType.DEPARTMENT: Department,
                    ScopeType.PROGRAM: Program,
                    ScopeType.SECTION: Section,
                    ScopeType.COURSE: Course,
                    ScopeType.FACULTY: Faculty,
                    ScopeType.ROOM: Room,
                    ScopeType.RESOURCE: SharedResource,
                    ScopeType.TIMETABLE: Timetable,
                }
                add_reference(
                    scope_models[document.scope_type],
                    document.scope_id,
                )
            add_reference(AcademicTerm, document.effective_term_id)
            term = (
                str(document.effective_term_id)
                if document.effective_term_id
                else "all"
            )
            keys.add(
                f"scheduling_constraint:scope:{document.scope_key}:term:{term}"
            )
            if (
                document.constraint_code
                == FACULTY_AVAILABILITY_DEFAULT_CONSTRAINT
            ):
                keys.add(faculty_availability_default_scope_key())
        return keys

    @staticmethod
    def _increment_document_revision(
        existing: Document, values: dict[str, Any]
    ) -> None:
        if hasattr(existing, "revision"):
            values["revision"] = existing.revision + 1

    @staticmethod
    async def _increment_validation_scope_revisions(
        scope_keys: set[str],
        *,
        session: Any | None,
    ) -> None:
        if not scope_keys:
            return
        collection = ValidationScopeRevision.get_pymongo_collection()
        updated_at = datetime.now(timezone.utc)
        for scope_key in sorted(scope_keys):
            try:
                await collection.update_one(
                    {"scope_key": scope_key},
                    {
                        "$inc": {"revision": 1},
                        "$set": {"updated_at": updated_at},
                        "$setOnInsert": {"fencing_token": 0},
                    },
                    upsert=True,
                    session=session,
                )
            except DuplicateKeyError as exc:
                raise CatalogServiceError(
                    409,
                    "A concurrent catalog mutation changed a validation scope; retry the request.",
                ) from exc

    @staticmethod
    def _validation_message(exc: ValidationError) -> str:
        errors = exc.errors(include_input=False)
        if not errors:
            return "Catalog record failed validation."
        first = errors[0]
        location = ".".join(str(item) for item in first.get("loc", ()))
        return f"Invalid catalog data at {location}: {first.get('msg', 'invalid value')}."

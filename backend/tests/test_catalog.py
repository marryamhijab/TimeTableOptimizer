"""HTTP and application-rule tests for the catalog management module."""

import asyncio
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from beanie import Document, PydanticObjectId
from beanie.exceptions import CollectionWasNotInitialized
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.exceptions import CatalogServiceError, register_exception_handlers
from app.models.base import (
    AcademicTermStatus,
    ActiveStatus,
    AllocationPolicy,
    FacultyAvailabilityDefaultPolicy,
    ScopeType,
    Weekday,
)
from app.models.catalog import (
    AcademicTerm,
    FACULTY_AVAILABILITY_DEFAULT_CONSTRAINT,
    Course,
    CourseOffering,
    Department,
    Faculty,
    FacultyAvailability,
    Program,
    Room,
    RoomAllocation,
    SchedulingConstraint,
    Section,
)
from app.models.timetable import TimetableEntry
from app.api.routes.catalog import build_catalog_router
from app.services.catalog import CatalogService
from app.models.validation import ValidationScopeRevision
from app.schemas.catalog import CATALOG_SCHEMAS
from app.services.references import (
    MissingDocumentReferenceError,
    validate_document_references,
)
from app.services.scope_keys import (
    catalog_collection_scope_key,
    catalog_entity_scope_key,
    faculty_availability_default_scope_key,
    room_allocation_scope_key,
    section_membership_scope_key,
)
from pymongo.errors import DuplicateKeyError, OperationFailure


class FakeCursor:
    def __init__(self, documents=None) -> None:
        self.documents = documents or []

    def sort(self, *_args, **_kwargs):
        return self

    def skip(self, *_args, **_kwargs):
        return self

    def limit(self, *_args, **_kwargs):
        return self

    async def to_list(self, length=None):
        return self.documents[:length] if length is not None else self.documents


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


class FakeDatabase:
    client = FakeClient()


class FakeCollection:
    database = FakeDatabase()

    def __init__(self) -> None:
        self.updates = []

    def find(self, *_args, **_kwargs):
        return FakeCursor()

    async def find_one(self, *_args, **_kwargs):
        return None

    async def count_documents(self, *_args, **_kwargs):
        return 0

    async def update_one(self, query, update, **kwargs):
        self.updates.append((query, update, kwargs))
        return None


@pytest.fixture(autouse=True)
def construct_documents_without_database(monkeypatch) -> dict[type, FakeCollection]:
    collections: dict[type, FakeCollection] = {}

    def get_collection(model):
        return collections.setdefault(model, FakeCollection())

    monkeypatch.setattr(
        Document,
        "get_pymongo_collection",
        classmethod(lambda model: get_collection(model)),
    )
    return collections


class StubCatalogService:
    def __init__(self) -> None:
        self.filters: dict[str, object] | None = None
        self.page: int | None = None
        self.page_size: int | None = None

    async def list(self, model, *, filters, page, page_size):
        self.filters = filters
        self.page = page
        self.page_size = page_size
        return [
            Department(
                id=PydanticObjectId(),
                code="SCI",
                name="Science",
                created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            )
        ], 1

    async def create(self, model, payload):
        return model(
            id=PydanticObjectId(),
            **payload.model_dump(),
            created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )

    async def get(self, model, document_id):
        return Department(
            id=document_id,
            code="SCI",
            name="Science",
            created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )

    async def update(self, model, document_id, payload):
        return Department(
            id=document_id,
            code=payload.code or "SCI",
            name=payload.name or "Science",
            created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            updated_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
        )

    async def deactivate(self, model, document_id):
        return None


def create_test_app(service) -> FastAPI:
    app = FastAPI()
    app.include_router(build_catalog_router(service), prefix="/api/v1")
    register_exception_handlers(app)
    return app


async def request(app: FastAPI, method: str, url: str, **kwargs):
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        return await client.request(method, url, **kwargs)


def test_catalog_department_crud_endpoints_and_pagination() -> None:
    service = StubCatalogService()
    app = create_test_app(service)

    async def run():
        created = await request(
            app,
            "POST",
            "/api/v1/catalog/departments",
            json={"code": "SCI", "name": "Science"},
        )
        listed = await request(
            app,
            "GET",
            "/api/v1/catalog/departments?is_active=true&page=2&page_size=5",
        )
        fetched = await request(
            app,
            "GET",
            f"/api/v1/catalog/departments/{PydanticObjectId()}",
        )
        updated = await request(
            app,
            "PATCH",
            f"/api/v1/catalog/departments/{PydanticObjectId()}",
            json={"name": "Natural Sciences"},
        )
        deleted = await request(
            app,
            "DELETE",
            f"/api/v1/catalog/departments/{PydanticObjectId()}",
        )
        return created, listed, fetched, updated, deleted

    created, listed, fetched, updated, deleted = asyncio.run(run())
    assert created.status_code == 201
    assert created.json()["code"] == "SCI"
    assert "created_by" in created.json()
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    assert listed.json()["page"] == 2
    assert listed.json()["page_size"] == 5
    assert service.filters == {"is_active": True}
    assert service.page == 2
    assert service.page_size == 5
    assert fetched.status_code == 200
    assert updated.status_code == 200
    assert updated.json()["name"] == "Natural Sciences"
    assert deleted.status_code == 204


def test_catalog_rejects_unknown_filter_and_extra_create_fields() -> None:
    app = create_test_app(StubCatalogService())

    async def run():
        bad_filter = await request(
            app,
            "GET",
            "/api/v1/catalog/departments?not_a_filter=value",
        )
        bad_body = await request(
            app,
            "POST",
            "/api/v1/catalog/departments",
            json={"code": "SCI", "name": "Science", "created_by": {"actor_type": "system", "actor_id": "timetable_optimizer"}},
        )
        return bad_filter, bad_body

    bad_filter, bad_body = asyncio.run(run())
    assert bad_filter.status_code == 422
    assert bad_body.status_code == 422


def test_catalog_registers_crud_routes_for_all_eleven_resources() -> None:
    openapi = create_test_app(StubCatalogService()).openapi()
    catalog_paths = {
        path: set(operations)
        for path, operations in openapi["paths"].items()
        if path.startswith("/api/v1/catalog/")
    }

    assert len(catalog_paths) == 22
    assert catalog_paths["/api/v1/catalog/departments"] == {"get", "post"}
    assert catalog_paths["/api/v1/catalog/departments/{document_id}"] == {
        "get",
        "patch",
        "delete",
    }
    assert "/api/v1/catalog/room-allocations" in catalog_paths
    assert "/api/v1/catalog/faculty-availability" in catalog_paths
    assert "/api/v1/catalog/scheduling-constraints" in catalog_paths


def test_api_maps_catalog_errors_to_consistent_json() -> None:
    class NotFoundService(StubCatalogService):
        async def get(self, model, document_id):
            raise CatalogServiceError(404, "Catalog record not found.")

    response = asyncio.run(
        request(
            create_test_app(NotFoundService()),
            "GET",
            f"/api/v1/catalog/departments/{PydanticObjectId()}",
        )
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "Catalog record not found."}


def make_allocation(
    *,
    policy: AllocationPolicy,
    department_id: PydanticObjectId | None = None,
    allowed_department_ids: list[PydanticObjectId] | None = None,
    start_minute: int = 540,
    end_minute: int = 600,
    weekday: Weekday = Weekday.MONDAY,
    start_date=None,
    end_date=None,
) -> RoomAllocation:
    return RoomAllocation(
        id=PydanticObjectId(),
        room_id=PydanticObjectId(),
        academic_term_id=PydanticObjectId(),
        allocation_key=str(uuid4()),
        scope_key="institution" if department_id is None else f"department:{department_id}",
        allocation_policy=policy,
        weekdays=[weekday],
        start_minute=start_minute,
        end_minute=end_minute,
        department_id=department_id,
        allowed_department_ids=allowed_department_ids,
        effective_start_date=start_date,
        effective_end_date=end_date,
    )


def test_room_allocation_overlap_and_policy_compatibility() -> None:
    service = CatalogService()
    department_a = PydanticObjectId()
    department_b = PydanticObjectId()
    exclusive_a = make_allocation(
        policy=AllocationPolicy.DEPARTMENT_EXCLUSIVE,
        department_id=department_a,
    )
    exclusive_b = make_allocation(
        policy=AllocationPolicy.DEPARTMENT_EXCLUSIVE,
        department_id=department_b,
        start_minute=590,
    )
    shared_for_a = make_allocation(
        policy=AllocationPolicy.SHARED,
        allowed_department_ids=[department_a],
        start_minute=550,
        end_minute=620,
    )
    shared_for_all = make_allocation(
        policy=AllocationPolicy.SHARED,
        start_minute=550,
        end_minute=620,
    )

    assert service._allocations_overlap(exclusive_a, exclusive_b)
    assert service._policies_conflict(exclusive_a, exclusive_b)
    assert not service._policies_conflict(exclusive_a, shared_for_a)
    assert service._policies_conflict(exclusive_a, shared_for_all)

    non_overlapping = make_allocation(
        policy=AllocationPolicy.DEPARTMENT_EXCLUSIVE,
        department_id=department_b,
        start_minute=600,
        end_minute=660,
    )
    assert not service._allocations_overlap(exclusive_a, non_overlapping)


def test_room_allocation_api_validation_rejects_incompatible_existing_policy(
    monkeypatch,
) -> None:
    service = CatalogService()
    room_id = PydanticObjectId()
    term_id = PydanticObjectId()
    department_a = PydanticObjectId()
    department_b = PydanticObjectId()
    candidate = RoomAllocation(
        room_id=room_id,
        academic_term_id=term_id,
        allocation_key="new-exclusive",
        scope_key=f"department:{department_a}",
        allocation_policy=AllocationPolicy.DEPARTMENT_EXCLUSIVE,
        department_id=department_a,
        weekdays=[Weekday.MONDAY],
        start_minute=540,
        end_minute=600,
    )
    existing = RoomAllocation(
        id=PydanticObjectId(),
        room_id=room_id,
        academic_term_id=term_id,
        allocation_key="existing-exclusive",
        scope_key=f"department:{department_b}",
        allocation_policy=AllocationPolicy.DEPARTMENT_EXCLUSIVE,
        department_id=department_b,
        weekdays=[Weekday.MONDAY],
        start_minute=570,
        end_minute=630,
    )

    class FakeCursor:
        async def to_list(self, length=None):
            return [existing.model_dump(mode="python", by_alias=True)]

    class FakeCollection:
        def find(self, *_args, **_kwargs):
            return FakeCursor()

    async def fake_fetch(model, document_id, *, session):
        if model is Room:
            return Room(
                id=room_id,
                room_identity_key="building:room",
                room_code="R1",
                room_type="classroom",
                capacity=40,
                default_allocation_policy="shared",
                department_id=department_a,
            )
        if model is AcademicTerm:
            return AcademicTerm(
                id=term_id,
                code="2026-FALL",
                name="Fall 2026",
                start_date="2026-08-01",
                end_date="2026-12-20",
                timezone="Asia/Kolkata",
            )
        if model is Department:
            return Department(
                id=document_id,
                code="SCI",
                name="Science",
                is_active=True,
            )
        raise AssertionError(f"Unexpected reference lookup: {model.__name__}")

    monkeypatch.setattr(
        RoomAllocation,
        "get_pymongo_collection",
        classmethod(lambda _cls: FakeCollection()),
    )
    monkeypatch.setattr(service, "_fetch", fake_fetch)

    with pytest.raises(CatalogServiceError, match="incompatible active allocation") as error:
        asyncio.run(
            service._validate_room_allocation(
                candidate,
                exclude_id=None,
                session=None,
            )
        )
    assert error.value.status_code == 409


def test_validation_scope_revision_update_is_atomic_increment_and_upsert(monkeypatch) -> None:
    captured: list[tuple[dict, dict, dict]] = []

    class FakeCollection:
        async def update_one(self, query, update, **kwargs):
            captured.append((query, update, kwargs))

    monkeypatch.setattr(
        ValidationScopeRevision,
        "get_pymongo_collection",
        classmethod(lambda _cls: FakeCollection()),
    )

    asyncio.run(
        CatalogService._increment_validation_scope_revisions(
            {"room_allocation:room:r1:term:t1"},
            session="transaction-session",
        )
    )

    assert len(captured) == 1
    query, update, options = captured[0]
    assert query == {"scope_key": "room_allocation:room:r1:term:t1"}
    assert update["$inc"] == {"revision": 1}
    assert update["$set"]["updated_at"].tzinfo is not None
    assert update["$setOnInsert"] == {"fencing_token": 0}
    assert options == {"upsert": True, "session": "transaction-session"}


def test_catalog_unique_key_conflicts_return_http_409(monkeypatch) -> None:
    async def duplicate_insert(self, *, session=None):
        raise DuplicateKeyError("duplicate key")

    monkeypatch.setattr(Department, "insert", duplicate_insert)

    async def run():
        from app.schemas.catalog import DepartmentCreate

        return await CatalogService().create(
            Department,
            DepartmentCreate(code="SCI", name="Science"),
        )

    with pytest.raises(CatalogServiceError) as error:
        asyncio.run(run())
    assert error.value.status_code == 409
    assert "unique key" in error.value.detail


def test_policy_creation_writes_policy_and_revision_in_one_transaction(
    monkeypatch,
) -> None:
    inserted_sessions = []
    revision_writes = []

    class Transaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class Session:
        async def start_transaction(self):
            return Transaction()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class Client:
        def start_session(self):
            return Session()

    class Database:
        client = Client()

    class PolicyCollection:
        database = Database()

    class RevisionCollection:
        async def update_one(self, query, update, **kwargs):
            revision_writes.append((query, update, kwargs))

    session_marker = Session

    async def fake_insert(self, *, session=None):
        inserted_sessions.append(session)
        return self

    async def no_reference_checks(*_args, **_kwargs):
        return None

    async def no_business_checks(*_args, **_kwargs):
        return None

    monkeypatch.setattr(
        RoomAllocation,
        "get_pymongo_collection",
        classmethod(lambda _cls: PolicyCollection()),
    )
    monkeypatch.setattr(
        ValidationScopeRevision,
        "get_pymongo_collection",
        classmethod(lambda _cls: RevisionCollection()),
    )
    monkeypatch.setattr(RoomAllocation, "insert", fake_insert)
    monkeypatch.setattr(
        "app.services.catalog.validate_document_references",
        no_reference_checks,
    )
    service = CatalogService()
    monkeypatch.setattr(service, "_validate_catalog_rules", no_business_checks)

    async def run():
        create_schema = CATALOG_SCHEMAS[RoomAllocation][0]
        payload = create_schema(
            room_id=PydanticObjectId(),
            academic_term_id=PydanticObjectId(),
            allocation_key="shared-main",
            scope_key="institution",
            allocation_policy="shared",
            weekdays=["monday"],
            start_minute=540,
            end_minute=600,
        )
        return await service.create(RoomAllocation, payload)

    document = asyncio.run(run())
    assert document.revision == 1
    assert len(inserted_sessions) == 1
    assert isinstance(inserted_sessions[0], session_marker)
    assert any(
        query["scope_key"] == (
        f"room_allocation:room:{document.room_id}:term:{document.academic_term_id}"
        )
        for query, _, _ in revision_writes
    )
    assert revision_writes
    assert all(
        options["session"] is inserted_sessions[0]
        for _, _, options in revision_writes
    )


def test_faculty_eligibility_cannot_invalidate_active_offerings(monkeypatch) -> None:
    faculty_id = PydanticObjectId()
    ineligible_course_id = PydanticObjectId()

    class FakeCursor:
        async def to_list(self, length=None):
            return [{"course_id": ineligible_course_id}]

    class FakeCollection:
        def find(self, *_args, **_kwargs):
            return FakeCursor()

    monkeypatch.setattr(
        CourseOffering,
        "get_pymongo_collection",
        classmethod(lambda _cls: FakeCollection()),
    )
    faculty = Faculty(
        id=faculty_id,
        employee_code="F-1",
        given_name="Ada",
        family_name="Lovelace",
        eligible_course_ids=[PydanticObjectId()],
    )

    with pytest.raises(CatalogServiceError, match="Faculty eligibility") as error:
        asyncio.run(
            CatalogService()._validate_catalog_rules(
                faculty,
                exclude_id=faculty_id,
                session=None,
            )
        )
    assert error.value.status_code == 409


def test_term_dates_cannot_exclude_active_policy_periods(monkeypatch) -> None:
    term_id = PydanticObjectId()
    term = AcademicTerm(
        id=term_id,
        code="2026-FALL",
        name="Fall 2026",
        start_date="2026-08-01",
        end_date="2026-12-20",
        timezone="UTC",
    )
    allocation = make_allocation(
        policy=AllocationPolicy.SHARED,
        start_date="2026-07-31",
    )
    allocation.academic_term_id = term_id

    class FakeCursor:
        async def to_list(self, length=None):
            return [allocation.model_dump(mode="python", by_alias=True)]

    class FakeCollection:
        def find(self, *_args, **_kwargs):
            return FakeCursor()

    monkeypatch.setattr(
        RoomAllocation,
        "get_pymongo_collection",
        classmethod(lambda _cls: FakeCollection()),
    )
    monkeypatch.setattr(
        FacultyAvailability,
        "get_pymongo_collection",
        classmethod(lambda _cls: FakeCollection()),
    )

    with pytest.raises(CatalogServiceError, match="term dates cannot exclude") as error:
        asyncio.run(
            CatalogService()._validate_term_change(term, session=None)
        )
    assert error.value.status_code == 409


def test_patch_cannot_bypass_deactivation_validation(monkeypatch) -> None:
    service = CatalogService()
    department_id = PydanticObjectId()
    existing = Department(
        id=department_id,
        code="SCI",
        name="Science",
        is_active=True,
    )
    validation_calls = []

    async def get_existing(_model, _document_id, _session):
        return existing

    async def no_reference_checks(*_args, **_kwargs):
        return None

    async def no_business_checks(*_args, **_kwargs):
        return None

    async def reject_deactivation(document, *, session):
        validation_calls.append((document.is_active, session))
        raise CatalogServiceError(409, "Active dependants block deactivation.")

    monkeypatch.setattr(service, "_get_in_session", get_existing)
    monkeypatch.setattr(
        "app.services.catalog.validate_document_references",
        no_reference_checks,
    )
    monkeypatch.setattr(service, "_validate_catalog_rules", no_business_checks)
    monkeypatch.setattr(service, "_validate_deactivation", reject_deactivation)
    update_schema = CATALOG_SCHEMAS[Department][1]

    with pytest.raises(CatalogServiceError, match="Active dependants"):
        asyncio.run(
            service.update(
                Department,
                department_id,
                update_schema(is_active=False),
            )
        )

    assert len(validation_calls) == 1
    assert validation_calls[0][0] is False
    assert validation_calls[0][1] is not None


def test_catalog_scope_keys_cover_all_mutable_catalog_resources(monkeypatch) -> None:
    department_id = PydanticObjectId()
    program_id = PydanticObjectId()
    term_id = PydanticObjectId()
    section_id = PydanticObjectId()
    course_id = PydanticObjectId()
    faculty_id = PydanticObjectId()
    room_id = PydanticObjectId()
    offering_id = PydanticObjectId()

    section = Section(
        id=section_id,
        program_id=program_id,
        academic_term_id=term_id,
        semester_number=1,
        section_code="A",
    )
    documents = [
        Department(id=department_id, code="SCI", name="Science"),
        Program(
            id=program_id,
            department_id=department_id,
            code="BSC",
            name="Science",
            normal_duration_semesters=6,
        ),
        AcademicTerm(
            id=term_id,
            code="2026-FALL",
            name="Fall 2026",
            start_date="2026-08-01",
            end_date="2026-12-20",
            timezone="UTC",
        ),
        section,
        Course(id=course_id, course_code="CS1", title="Computing"),
        CourseOffering(
            id=offering_id,
            section_id=section_id,
            course_id=course_id,
            component_code="LEC",
            meeting_requirements=[
                {
                    "component_code": "LEC",
                    "weekly_meetings": 1,
                    "duration_minutes": 60,
                }
            ],
        ),
        Faculty(
            id=faculty_id,
            employee_code="F1",
            given_name="Ada",
            family_name="Lovelace",
        ),
        Room(
            id=room_id,
            room_identity_key="north:r1",
            room_code="R1",
            room_type="classroom",
            capacity=40,
            default_allocation_policy="shared",
        ),
        make_allocation(
            policy=AllocationPolicy.SHARED,
            allowed_department_ids=[department_id],
        ),
        FacultyAvailability(
            id=PydanticObjectId(),
            faculty_id=faculty_id,
            academic_term_id=term_id,
            availability_key="weekday",
            availability_type="available",
            weekdays=[Weekday.MONDAY],
            start_minute=540,
            end_minute=600,
        ),
        SchedulingConstraint(
            id=PydanticObjectId(),
            constraint_code="INSTITUTION_RULE",
            scope_type=ScopeType.INSTITUTION,
            scope_key="institution",
            kind="test",
            strength="hard",
        ),
    ]

    async def fetch_section(*_args, **_kwargs):
        return section

    service = CatalogService()
    monkeypatch.setattr(service, "_fetch", fetch_section)

    async def run():
        return [
            await service._catalog_scope_keys(document, session=None)
            for document in documents
        ]

    scope_sets = asyncio.run(run())
    assert len(scope_sets) == 11
    for document, keys in zip(documents, scope_sets):
        assert catalog_collection_scope_key(document.Settings.name) in keys
        assert catalog_entity_scope_key(
            document.Settings.name,
            document.id,
        ) in keys

    assert section_membership_scope_key(section_id, term_id) in scope_sets[3]
    moved_section = section.model_copy(
        update={"academic_term_id": PydanticObjectId()}
    )
    moved_keys = asyncio.run(
        CatalogService()._catalog_scope_keys(moved_section, session=None)
    )
    previous_keys = scope_sets[3]
    assert section_membership_scope_key(section_id, term_id) in previous_keys
    assert section_membership_scope_key(
        section_id,
        moved_section.academic_term_id,
    ) in moved_keys
    assert room_allocation_scope_key(
        documents[8].room_id,
        documents[8].academic_term_id,
    ) in scope_sets[8]
    assert faculty_availability_default_scope_key() not in scope_sets[10]


def test_default_availability_constraint_is_explicit_and_unconfigured_is_none(
    monkeypatch,
) -> None:
    for policy in FacultyAvailabilityDefaultPolicy:
        constraint = SchedulingConstraint(
            constraint_code=FACULTY_AVAILABILITY_DEFAULT_CONSTRAINT,
            scope_type=ScopeType.INSTITUTION,
            scope_key="institution",
            kind="faculty_availability_default",
            strength="hard",
            faculty_availability_default=policy,
        )
        assert constraint.faculty_availability_default == policy

    with pytest.raises(ValueError, match="must specify a policy"):
        SchedulingConstraint(
            constraint_code=FACULTY_AVAILABILITY_DEFAULT_CONSTRAINT,
            scope_type=ScopeType.INSTITUTION,
            scope_key="institution",
            kind="faculty_availability_default",
            strength="hard",
        )

    async def no_configuration(*_args, **_kwargs):
        return None

    monkeypatch.setattr(
        SchedulingConstraint,
        "get_pymongo_collection",
        classmethod(lambda _cls: type("Collection", (), {"find_one": no_configuration})()),
    )
    assert asyncio.run(CatalogService().get_faculty_availability_default()) is None


def test_scheduling_constraint_requires_existing_term_and_active_scope(
    monkeypatch,
) -> None:
    term_id = PydanticObjectId()
    institution_constraint = SchedulingConstraint(
        constraint_code="TERM_RULE",
        scope_type=ScopeType.INSTITUTION,
        scope_key="institution",
        kind="test",
        strength="hard",
        effective_term_id=term_id,
    )
    with pytest.raises(MissingDocumentReferenceError, match="academic_terms"):
        asyncio.run(validate_document_references(institution_constraint))

    department_id = PydanticObjectId()
    scoped_constraint = SchedulingConstraint(
        constraint_code="DEPARTMENT_RULE",
        scope_type=ScopeType.DEPARTMENT,
        scope_key=f"department:{department_id}",
        scope_id=department_id,
        kind="test",
        strength="hard",
    )

    async def inactive_department(model, identifier, *, session):
        assert model is Department
        assert identifier == department_id
        return Department(
            id=department_id,
            code="SCI",
            name="Science",
            is_active=False,
        )

    service = CatalogService()
    monkeypatch.setattr(service, "_fetch", inactive_department)
    with pytest.raises(CatalogServiceError, match="active entity"):
        asyncio.run(
            service._validate_catalog_rules(
                scoped_constraint,
                exclude_id=None,
                session=None,
            )
        )


@pytest.mark.parametrize("operation", ["patch", "delete"])
@pytest.mark.parametrize("policy_model", [RoomAllocation, FacultyAvailability])
def test_term_cannot_close_with_active_policies(
    operation,
    policy_model,
    monkeypatch,
):
    term_id = PydanticObjectId()
    term = AcademicTerm(
        id=term_id,
        code="2026-FALL",
        name="Fall 2026",
        start_date="2026-08-01",
        end_date="2026-12-20",
        timezone="UTC",
        status=AcademicTermStatus.ACTIVE,
    )
    policy_collection = FakeCollection()
    policy_collection.count_documents = lambda *_args, **_kwargs: asyncio.sleep(0, result=1)
    monkeypatch.setattr(
        policy_model,
        "get_pymongo_collection",
        classmethod(lambda _cls: policy_collection),
    )
    service = CatalogService()

    async def get_existing(_model, _document_id, _session):
        return term

    monkeypatch.setattr(service, "_get_in_session", get_existing)
    if operation == "patch":
        update_schema = CATALOG_SCHEMAS[AcademicTerm][1]
        call = service.update(
            AcademicTerm,
            term_id,
            update_schema(status=AcademicTermStatus.COMPLETED),
        )
    else:
        call = service.deactivate(AcademicTerm, term_id)

    with pytest.raises(CatalogServiceError, match="active dependent") as error:
        asyncio.run(call)
    assert error.value.status_code == 409


def test_room_allocation_enforces_owner_and_active_allowed_departments(
    monkeypatch,
) -> None:
    service = CatalogService()
    owner_id = PydanticObjectId()
    other_department_id = PydanticObjectId()
    room_id = PydanticObjectId()
    term_id = PydanticObjectId()
    room = Room(
        id=room_id,
        room_identity_key="owned:room",
        room_code="R1",
        room_type="classroom",
        capacity=40,
        default_allocation_policy="department_exclusive",
        department_id=owner_id,
    )
    term = AcademicTerm(
        id=term_id,
        code="2026-FALL",
        name="Fall 2026",
        start_date="2026-08-01",
        end_date="2026-12-20",
        timezone="UTC",
        status=AcademicTermStatus.ACTIVE,
    )
    exclusive = RoomAllocation(
        room_id=room_id,
        academic_term_id=term_id,
        allocation_key="exclusive",
        scope_key=f"department:{other_department_id}",
        allocation_policy=AllocationPolicy.DEPARTMENT_EXCLUSIVE,
        department_id=other_department_id,
        weekdays=[Weekday.MONDAY],
        start_minute=540,
        end_minute=600,
    )

    async def fetch_owner_models(model, identifier, *, session):
        if model is Room:
            return room
        if model is AcademicTerm:
            return term
        if model is Department:
            return Department(
                id=identifier,
                code="SCI",
                name="Science",
                is_active=True,
            )
        raise AssertionError(model)

    monkeypatch.setattr(service, "_fetch", fetch_owner_models)
    with pytest.raises(CatalogServiceError, match="room's owning department"):
        asyncio.run(
            service._validate_room_allocation(
                exclusive,
                exclude_id=None,
                session=None,
            )
        )

    shared = make_allocation(
        policy=AllocationPolicy.SHARED,
        allowed_department_ids=[other_department_id],
    )
    shared.room_id = room_id
    shared.academic_term_id = term_id

    async def fetch_inactive_allowed_department(model, identifier, *, session):
        if model is Room:
            return room.model_copy(update={"department_id": None})
        if model is AcademicTerm:
            return term
        if model is Department:
            return Department(
                id=identifier,
                code="OLD",
                name="Inactive",
                is_active=False,
            )
        raise AssertionError(model)

    monkeypatch.setattr(service, "_fetch", fetch_inactive_allowed_department)
    with pytest.raises(CatalogServiceError, match="inactive departments"):
        asyncio.run(
            service._validate_room_allocation(
                shared,
                exclude_id=None,
                session=None,
            )
        )


def test_department_cannot_be_deactivated_while_allocations_depend_on_it(
    monkeypatch,
):
    department_id = PydanticObjectId()
    allocation_collection = FakeCollection()
    allocation_collection.count_documents = lambda *_args, **_kwargs: asyncio.sleep(
        0,
        result=1,
    )
    monkeypatch.setattr(
        RoomAllocation,
        "get_pymongo_collection",
        classmethod(lambda _cls: allocation_collection),
    )
    department = Department(
        id=department_id,
        code="SCI",
        name="Science",
        is_active=False,
    )

    with pytest.raises(CatalogServiceError, match="active dependent"):
        asyncio.run(
            CatalogService()._validate_deactivation(
                department,
                session=None,
            )
        )


def test_section_and_program_updates_reject_dependent_relationship_changes(
    monkeypatch,
) -> None:
    service = CatalogService()
    old_department_id = PydanticObjectId()
    new_department_id = PydanticObjectId()
    program_id = PydanticObjectId()
    section_id = PydanticObjectId()
    old_term_id = PydanticObjectId()
    new_term_id = PydanticObjectId()

    program_before = Program(
        id=program_id,
        department_id=old_department_id,
        code="BSC",
        name="Science",
        normal_duration_semesters=6,
    )
    program_after = program_before.model_copy(
        update={"department_id": new_department_id}
    )

    async def active_department(model, identifier, *, session):
        return Department(
            id=identifier,
            code="SCI",
            name="Science",
            is_active=True,
        )

    section_collection = FakeCollection()
    section_collection.count_documents = lambda *_args, **_kwargs: asyncio.sleep(0, result=1)
    monkeypatch.setattr(
        Section,
        "get_pymongo_collection",
        classmethod(lambda _cls: section_collection),
    )
    monkeypatch.setattr(service, "_fetch", active_department)
    with pytest.raises(CatalogServiceError, match="active sections"):
        asyncio.run(
            service._validate_catalog_rules(
                program_after,
                exclude_id=program_id,
                session=None,
                previous=program_before,
            )
        )

    section_before = Section(
        id=section_id,
        program_id=program_id,
        academic_term_id=old_term_id,
        semester_number=1,
        section_code="A",
    )
    section_after = section_before.model_copy(
        update={"academic_term_id": new_term_id}
    )

    async def valid_program_and_term(model, identifier, *, session):
        if model is Program:
            return Program(
                id=program_id,
                department_id=old_department_id,
                code="BSC",
                name="Science",
                normal_duration_semesters=6,
                is_active=True,
            )
        if model is AcademicTerm:
            return AcademicTerm(
                id=identifier,
                code="2026-FALL",
                name="Fall 2026",
                start_date="2026-08-01",
                end_date="2026-12-20",
                timezone="UTC",
                status=AcademicTermStatus.ACTIVE,
            )
        raise AssertionError(model)

    offering_collection = FakeCollection()
    offering_collection.count_documents = lambda *_args, **_kwargs: asyncio.sleep(0, result=1)
    monkeypatch.setattr(
        CourseOffering,
        "get_pymongo_collection",
        classmethod(lambda _cls: offering_collection),
    )
    monkeypatch.setattr(service, "_fetch", valid_program_and_term)
    with pytest.raises(CatalogServiceError, match="active course offerings"):
        asyncio.run(
            service._validate_catalog_rules(
                section_after,
                exclude_id=section_id,
                session=None,
                previous=section_before,
            )
        )


@pytest.mark.parametrize(
    "closed_status",
    [AcademicTermStatus.COMPLETED, AcademicTermStatus.ARCHIVED],
)
def test_closed_term_allows_section_metadata_patch_but_rejects_structure(
    monkeypatch,
    closed_status,
) -> None:
    program_id = PydanticObjectId()
    term_id = PydanticObjectId()
    section = Section(
        id=PydanticObjectId(),
        program_id=program_id,
        academic_term_id=term_id,
        semester_number=1,
        section_code="A",
        label="Original label",
    )
    program = Program(
        id=program_id,
        department_id=PydanticObjectId(),
        code="BSC",
        name="Science",
        normal_duration_semesters=6,
        is_active=True,
    )
    closed_term = AcademicTerm(
        id=term_id,
        code="2026-FALL",
        name="Fall 2026",
        start_date="2026-08-01",
        end_date="2026-12-20",
        timezone="UTC",
        status=closed_status,
    )
    service = CatalogService()

    async def fetch_related(model, identifier, *, session):
        if model is Program and identifier == program_id:
            return program
        if model is AcademicTerm and identifier == term_id:
            return closed_term
        raise AssertionError((model, identifier))

    monkeypatch.setattr(service, "_fetch", fetch_related)

    async def validate_metadata_patch():
        await service._validate_catalog_rules(
            section.model_copy(update={"label": "Updated label"}),
            exclude_id=section.id,
            session=object(),
            previous=section,
        )

    asyncio.run(validate_metadata_patch())

    with pytest.raises(
        CatalogServiceError,
        match="cannot be created or moved into a closed term",
    ):
        asyncio.run(
            service._validate_catalog_rules(
                section.model_copy(update={"semester_number": 2}),
                exclude_id=section.id,
                session=object(),
                previous=section,
            )
        )


def test_section_structural_patch_rejects_timetable_entry_references(
    monkeypatch,
) -> None:
    program_id = PydanticObjectId()
    term_id = PydanticObjectId()
    section_id = PydanticObjectId()
    section = Section(
        id=section_id,
        program_id=program_id,
        academic_term_id=term_id,
        semester_number=1,
        section_code="A",
    )
    service = CatalogService()

    async def fetch_related(model, identifier, *, session):
        if model is Program:
            return Program(
                id=program_id,
                department_id=PydanticObjectId(),
                code="BSC",
                name="Science",
                normal_duration_semesters=6,
                is_active=True,
            )
        if model is AcademicTerm:
            return AcademicTerm(
                id=term_id,
                code="2026-FALL",
                name="Fall 2026",
                start_date="2026-08-01",
                end_date="2026-12-20",
                timezone="UTC",
                status=AcademicTermStatus.ACTIVE,
            )
        raise AssertionError((model, identifier))

    timetable_entries = FakeCollection()

    async def one_entry(*_args, **_kwargs):
        return 1

    timetable_entries.count_documents = one_entry
    monkeypatch.setattr(service, "_fetch", fetch_related)
    monkeypatch.setattr(
        TimetableEntry,
        "get_pymongo_collection",
        classmethod(lambda _cls: timetable_entries),
    )

    with pytest.raises(
        CatalogServiceError,
        match="timetable entries reference it",
    ) as error:
        asyncio.run(
            service._validate_catalog_rules(
                section.model_copy(update={"semester_number": 2}),
                exclude_id=section_id,
                session=object(),
                previous=section,
            )
        )

    assert error.value.status_code == 409


@pytest.mark.parametrize("operation", ["patch", "delete"])
def test_closed_term_section_deactivation_checks_dependents_for_both_methods(
    monkeypatch,
    operation,
) -> None:
    program_id = PydanticObjectId()
    term_id = PydanticObjectId()
    section = Section(
        id=PydanticObjectId(),
        program_id=program_id,
        academic_term_id=term_id,
        semester_number=1,
        section_code="A",
    )
    service = CatalogService()
    session = object()

    async def run_mutation(_model, operation_callback):
        return await operation_callback(session)

    async def get_existing(_model, _document_id, _session):
        return section

    async def fetch_related(model, identifier, *, session):
        if model is Program:
            return Program(
                id=program_id,
                department_id=PydanticObjectId(),
                code="BSC",
                name="Science",
                normal_duration_semesters=6,
                is_active=True,
            )
        if model is AcademicTerm:
            return AcademicTerm(
                id=term_id,
                code="2026-FALL",
                name="Fall 2026",
                start_date="2026-08-01",
                end_date="2026-12-20",
                timezone="UTC",
                status=AcademicTermStatus.COMPLETED,
            )
        raise AssertionError((model, identifier))

    async def no_reference_checks(_document, *, session):
        return None

    async def reject_deactivation(_document, *, session):
        raise CatalogServiceError(409, "Active dependants block deactivation.")

    monkeypatch.setattr(service, "_run_mutation", run_mutation)
    monkeypatch.setattr(service, "_get_in_session", get_existing)
    monkeypatch.setattr(service, "_fetch", fetch_related)
    monkeypatch.setattr(service, "_validate_deactivation", reject_deactivation)
    monkeypatch.setattr(
        "app.services.catalog.validate_document_references",
        no_reference_checks,
    )

    if operation == "patch":
        call = service.update(
            Section,
            section.id,
            CATALOG_SCHEMAS[Section][1](is_active=False),
        )
    else:
        call = service.deactivate(Section, section.id)

    with pytest.raises(
        CatalogServiceError,
        match="Active dependants block deactivation",
    ) as error:
        asyncio.run(call)
    assert error.value.status_code == 409


def test_active_course_offering_rejects_closed_term(monkeypatch) -> None:
    section_id = PydanticObjectId()
    program_id = PydanticObjectId()
    course_id = PydanticObjectId()
    term_id = PydanticObjectId()
    offering = CourseOffering(
        section_id=section_id,
        course_id=course_id,
        component_code="LEC",
        meeting_requirements=[
            {
                "component_code": "LEC",
                "weekly_meetings": 1,
                "duration_minutes": 60,
            }
        ],
    )

    async def fetch_related(model, identifier, *, session):
        if model is Section:
            return Section(
                id=section_id,
                program_id=program_id,
                academic_term_id=term_id,
                semester_number=1,
                section_code="A",
                is_active=True,
            )
        if model is Course:
            return Course(
                id=course_id,
                course_code="CS1",
                title="Computing",
                is_active=True,
            )
        if model is Program:
            return Program(
                id=program_id,
                department_id=PydanticObjectId(),
                code="BSC",
                name="Science",
                normal_duration_semesters=6,
                is_active=True,
            )
        if model is AcademicTerm:
            return AcademicTerm(
                id=term_id,
                code="2026-FALL",
                name="Fall 2026",
                start_date="2026-08-01",
                end_date="2026-12-20",
                timezone="UTC",
                status=AcademicTermStatus.COMPLETED,
            )
        raise AssertionError(model)

    service = CatalogService()
    monkeypatch.setattr(service, "_fetch", fetch_related)
    with pytest.raises(CatalogServiceError, match="closed academic term"):
        asyncio.run(
            service._validate_catalog_rules(
                offering,
                exclude_id=None,
                session=None,
            )
        )


def test_beanie_uninitialized_collection_returns_service_unavailable(monkeypatch):
    def uninitialized(_cls):
        raise CollectionWasNotInitialized()

    monkeypatch.setattr(
        Department,
        "get_pymongo_collection",
        classmethod(uninitialized),
    )
    response = asyncio.run(
        request(
            create_test_app(CatalogService()),
            "GET",
            "/api/v1/catalog/departments",
        )
    )
    assert response.status_code == 503
    assert response.json() == {
        "detail": "The catalog database operation failed."
    }


def test_pagination_rejects_excessive_offsets_and_accepts_limit(monkeypatch):
    service = CatalogService()
    with pytest.raises(CatalogServiceError, match="maximum offset"):
        asyncio.run(
            service.list(
                Department,
                filters={},
                page=1002,
                page_size=100,
            )
        )
    with pytest.raises(CatalogServiceError, match="page_size"):
        asyncio.run(
            service.list(
                Department,
                filters={},
                page=1,
                page_size=101,
            )
        )

    response = asyncio.run(
        request(
            create_test_app(service),
            "GET",
            "/api/v1/catalog/departments?page=1001&page_size=100",
        )
    )
    assert response.status_code == 200


def test_default_policy_has_a_dedicated_revision_scope(monkeypatch):
    constraint = SchedulingConstraint(
        constraint_code=FACULTY_AVAILABILITY_DEFAULT_CONSTRAINT,
        scope_type=ScopeType.INSTITUTION,
        scope_key="institution",
        kind="faculty_availability_default",
        strength="hard",
        faculty_availability_default=(
            FacultyAvailabilityDefaultPolicy.AVAILABLE_UNLESS_BLOCKED
        ),
    )
    keys = asyncio.run(
        CatalogService()._catalog_scope_keys(constraint, session=None)
    )
    assert faculty_availability_default_scope_key() in keys


def test_create_update_and_deactivate_all_increment_scopes_in_transactions(
    monkeypatch,
    construct_documents_without_database,
):
    revision_collection = ValidationScopeRevision.get_pymongo_collection()
    department_id = PydanticObjectId()
    existing = Department(
        id=department_id,
        code="SCI",
        name="Science",
        is_active=True,
    )
    inserted_sessions = []

    async def insert(self, *, session=None):
        inserted_sessions.append(session)
        return self

    async def replace(self, *, session=None):
        inserted_sessions.append(session)
        return self

    async def get_existing(_model, _document_id, _session):
        return existing

    async def no_reference_checks(*_args, **_kwargs):
        return None

    async def no_business_checks(*_args, **_kwargs):
        return None

    monkeypatch.setattr(Department, "insert", insert)
    monkeypatch.setattr(Department, "replace", replace)
    monkeypatch.setattr(
        "app.services.catalog.validate_document_references",
        no_reference_checks,
    )
    service = CatalogService()
    monkeypatch.setattr(service, "_get_in_session", get_existing)
    monkeypatch.setattr(service, "_validate_catalog_rules", no_business_checks)
    monkeypatch.setattr(service, "_validate_deactivation", no_business_checks)

    async def run():
        from app.schemas.catalog import DepartmentCreate

        await service.create(
            Department,
            DepartmentCreate(code="MAT", name="Mathematics"),
        )
        await service.update(
            Department,
            department_id,
            CATALOG_SCHEMAS[Department][1](name="Applied Science"),
        )
        await service.deactivate(Department, department_id)

    asyncio.run(run())
    catalog_revision_writes = [
        (query, update, options)
        for query, update, options in revision_collection.updates
        if query["scope_key"] == catalog_collection_scope_key("departments")
    ]
    assert len(catalog_revision_writes) == 3
    assert len(inserted_sessions) == 3
    assert all(session is not None for session in inserted_sessions)
    assert all(
        options["session"] is session
        for (_, _, options), session in zip(
            catalog_revision_writes,
            inserted_sessions,
        )
    )


@pytest.mark.parametrize("fail_document_update", [False, True])
def test_reference_changing_update_commits_old_and_new_scopes_atomically(
    monkeypatch,
    fail_document_update,
):
    transaction_state = {
        "committed": [],
        "aborted_writes": [],
        "aborted": False,
    }
    old_department_id = PydanticObjectId()
    new_department_id = PydanticObjectId()
    faculty_id = PydanticObjectId()
    existing = Faculty(
        id=faculty_id,
        employee_code="F-100",
        given_name="Ada",
        family_name="Lovelace",
        department_id=old_department_id,
    )

    class RecordingSession:
        def __init__(self):
            self.pending = []
            self.in_transaction = False

        async def start_transaction(self):
            return RecordingTransaction(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class RecordingTransaction:
        def __init__(self, session):
            self.session = session

        async def __aenter__(self):
            self.session.in_transaction = True
            return self

        async def __aexit__(self, exc_type, *_args):
            self.session.in_transaction = False
            transaction_state["aborted"] = exc_type is not None
            if exc_type is None:
                transaction_state["committed"].extend(self.session.pending)
            else:
                transaction_state["aborted_writes"].extend(
                    self.session.pending
                )
            self.session.pending.clear()
            return False

    class RecordingClient:
        def start_session(self):
            transaction_state["session"] = RecordingSession()
            return transaction_state["session"]

    class RecordingDatabase:
        client = RecordingClient()

    class RecordingCollection:
        database = RecordingDatabase()

        def __init__(self):
            self.updates = []

        async def update_one(self, query, update, *, session=None, **_kwargs):
            assert session is not None and session.in_transaction
            self.updates.append((query, update, session))
            session.pending.append(("revision", query["scope_key"], session))

    faculty_collection = RecordingCollection()
    revision_collection = RecordingCollection()
    monkeypatch.setattr(
        Faculty,
        "get_pymongo_collection",
        classmethod(lambda _cls: faculty_collection),
    )
    monkeypatch.setattr(
        ValidationScopeRevision,
        "get_pymongo_collection",
        classmethod(lambda _cls: revision_collection),
    )

    async def get_existing(_model, _document_id, session):
        assert session is not None and session.in_transaction
        return existing

    async def fetch_active_department(model, identifier, *, session):
        assert model is Department
        assert session is not None and session.in_transaction
        return Department(
            id=identifier,
            code="SCI",
            name="Science",
            is_active=True,
        )

    async def no_reference_checks(_document, *, session):
        assert session is not None and session.in_transaction

    async def replace_faculty(self, *, session=None):
        assert session is not None and session.in_transaction
        session.pending.append(("document", self.department_id, session))
        if fail_document_update:
            raise OperationFailure("simulated document write failure")
        return self

    service = CatalogService()
    monkeypatch.setattr(service, "_get_in_session", get_existing)
    monkeypatch.setattr(service, "_fetch", fetch_active_department)
    monkeypatch.setattr(
        "app.services.catalog.validate_document_references",
        no_reference_checks,
    )
    monkeypatch.setattr(Faculty, "replace", replace_faculty)

    update_schema = CATALOG_SCHEMAS[Faculty][1]
    update = service.update(
        Faculty,
        faculty_id,
        update_schema(department_id=new_department_id),
    )

    if fail_document_update:
        with pytest.raises(CatalogServiceError) as error:
            asyncio.run(update)
        assert error.value.status_code == 503
        assert transaction_state["aborted"] is True
        assert transaction_state["committed"] == []
        aborted_revision_keys = {
            value
            for kind, value, _session in transaction_state["aborted_writes"]
            if kind == "revision"
        }
        assert catalog_entity_scope_key(
            Department.Settings.name,
            old_department_id,
        ) in aborted_revision_keys
        assert catalog_entity_scope_key(
            Department.Settings.name,
            new_department_id,
        ) in aborted_revision_keys
        assert any(
            kind == "document"
            for kind, *_ in transaction_state["aborted_writes"]
        )
        assert transaction_state["session"].pending == []
    else:
        asyncio.run(update)
        committed = transaction_state["committed"]
        committed_revision_keys = {
            value for kind, value, _session in committed if kind == "revision"
        }
        assert catalog_entity_scope_key(
            Department.Settings.name,
            old_department_id,
        ) in committed_revision_keys
        assert catalog_entity_scope_key(
            Department.Settings.name,
            new_department_id,
        ) in committed_revision_keys
        assert any(kind == "document" for kind, *_ in committed)
        assert transaction_state["aborted"] is False
        assert all(
            session is transaction_state["session"]
            for _, _, session in committed
        )

    assert revision_collection.updates
    assert all(
        session is transaction_state["session"]
        for _, _, session in revision_collection.updates
    )


def test_failed_catalog_mutation_aborts_revision_and_document_writes(
    monkeypatch,
):
    transaction_state = {"aborted": False, "committed": False, "writes": []}

    class RecordingSession:
        def __init__(self) -> None:
            self.pending = []

        async def start_transaction(self):
            return RecordingTransaction(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    class RecordingTransaction:
        def __init__(self, session):
            self.session = session

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, *_args):
            transaction_state["aborted"] = exc_type is not None
            transaction_state["committed"] = exc_type is None
            if exc_type is None:
                transaction_state["writes"].extend(self.session.pending)
            self.session.pending.clear()
            return False

    class RecordingClient:
        def start_session(self):
            return RecordingSession()

    class RecordingDatabase:
        client = RecordingClient()

    class StagedCollection:
        database = RecordingDatabase()

        async def update_one(self, query, update, *, session=None, **_kwargs):
            session.pending.append(("revision", query, update))

    revision_collection = StagedCollection()
    department_collection = StagedCollection()
    monkeypatch.setattr(
        ValidationScopeRevision,
        "get_pymongo_collection",
        classmethod(lambda _cls: revision_collection),
    )
    monkeypatch.setattr(
        Department,
        "get_pymongo_collection",
        classmethod(lambda _cls: department_collection),
    )
    department_collection.database = RecordingDatabase()

    async def fail_reference_validation(*_args, **_kwargs):
        raise CatalogServiceError(422, "invalid reference")

    async def insert(self, *, session=None):
        session.pending.append(("document", self))

    monkeypatch.setattr(Department, "insert", insert)
    monkeypatch.setattr(
        "app.services.catalog.validate_document_references",
        fail_reference_validation,
    )

    from app.schemas.catalog import DepartmentCreate

    with pytest.raises(CatalogServiceError, match="invalid reference"):
        asyncio.run(
            CatalogService().create(
                Department,
                DepartmentCreate(code="SCI", name="Science"),
            )
        )

    assert transaction_state == {
        "aborted": True,
        "committed": False,
        "writes": [],
    }
    assert transaction_state["writes"] == []


def test_scope_revision_conflict_fails_closed_before_insert(
    monkeypatch,
    construct_documents_without_database,
):
    revision_collection = ValidationScopeRevision.get_pymongo_collection()

    async def conflict(*_args, **_kwargs):
        raise OperationFailure("simulated write conflict")

    revision_collection.update_one = conflict
    inserted = []

    async def insert(self, *, session=None):
        inserted.append(self)

    async def no_reference_checks(*_args, **_kwargs):
        return None

    monkeypatch.setattr(Department, "insert", insert)
    monkeypatch.setattr(
        "app.services.catalog.validate_document_references",
        no_reference_checks,
    )
    with pytest.raises(CatalogServiceError) as error:
        asyncio.run(
            CatalogService().create(
                Department,
                CATALOG_SCHEMAS[Department][0](code="SCI", name="Science"),
            )
        )

    assert error.value.status_code == 503
    assert inserted == []

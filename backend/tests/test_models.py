"""Validation and index tests for the approved database document models."""

import asyncio
from datetime import datetime, timezone

import pytest
from beanie import Document, PydanticObjectId
from bson import BSON
from bson.codec_options import CodecOptions
from pydantic import ValidationError

from app.models import DOCUMENT_MODELS
from app.models.base import ActorIdentity, ActorType, MeetingRequirement, RoomType
from app.models.catalog import (
    AllocationPolicy,
    CourseOffering,
    Department,
    Program,
    RoomAllocation,
    SchedulingConstraint,
    Section,
)
from app.models.publication import PublicationBatchItem
from app.models.timetable import (
    TimetableAuditEvent,
    TimetableEntry,
    Timetable,
    TimetableVersion,
    VersionChangeType,
)
from app.services.scope_keys import section_membership_scope_key
from app.services.references import (
    InvalidDocumentRelationshipError,
    MissingDocumentReferenceError,
    validate_document_references,
)


@pytest.fixture(autouse=True)
def construct_documents_without_database(monkeypatch) -> None:
    monkeypatch.setattr(
        Document,
        "get_pymongo_collection",
        classmethod(lambda _cls: None),
    )


def test_all_approved_documents_have_unique_collection_names() -> None:
    collection_names = [model.Settings.name for model in DOCUMENT_MODELS]

    assert len(DOCUMENT_MODELS) == 46
    assert len(collection_names) == len(set(collection_names))
    assert "room_allocations" in collection_names
    assert "faculty_availability" in collection_names
    assert "validation_run_inputs" in collection_names
    assert "publication_batch_items" in collection_names
    assert "shared_resource_allocations" not in collection_names


def test_section_membership_scope_is_scoped_by_term() -> None:
    section_id = PydanticObjectId()
    first_term_id = PydanticObjectId()
    second_term_id = PydanticObjectId()

    assert section_membership_scope_key(section_id, first_term_id) != (
        section_membership_scope_key(section_id, second_term_id)
    )


def test_utc_audit_timestamp_and_object_id_json_serialization() -> None:
    now = datetime.now(timezone.utc)
    version = TimetableVersion(
        timetable_id=PydanticObjectId(),
        version_number=1,
        change_type=VersionChangeType.GENERATED,
        created_at=now,
        entry_count=0,
        snapshot_hash="sha256:example",
        snapshot_schema_version=1,
    )

    assert version.created_at.tzinfo is not None
    assert version.created_at.utcoffset().total_seconds() == 0
    assert isinstance(version.model_dump(mode="json")["timetable_id"], str)

    offset_version = TimetableVersion(
        timetable_id=PydanticObjectId(),
        version_number=1,
        change_type=VersionChangeType.GENERATED,
        created_at="2026-01-01T04:30:00+05:30",
        entry_count=0,
        snapshot_hash="sha256:example",
        snapshot_schema_version=1,
    )
    assert offset_version.created_at.isoformat() == "2025-12-31T23:00:00+00:00"

    with pytest.raises(ValidationError, match="timezone"):
        TimetableVersion(
            timetable_id=PydanticObjectId(),
            version_number=1,
            change_type=VersionChangeType.GENERATED,
            created_at=datetime(2026, 1, 1),
            entry_count=0,
            snapshot_hash="sha256:example",
            snapshot_schema_version=1,
        )

    with pytest.raises(ValidationError, match="timezone"):
        TimetableVersion(
            timetable_id=PydanticObjectId(),
            version_number=1,
            change_type=VersionChangeType.GENERATED,
            created_at="2026-01-01T00:00:00",
            entry_count=0,
            snapshot_hash="sha256:example",
            snapshot_schema_version=1,
        )


def test_pymongo_utc_codec_decodes_bson_dates_as_aware() -> None:
    encoded = BSON.encode(
        {"created_at": datetime(2026, 1, 1, tzinfo=timezone.utc)}
    )

    decoded = encoded.decode(
        CodecOptions(tz_aware=True, tzinfo=timezone.utc)
    )

    assert decoded["created_at"].tzinfo is not None
    assert decoded["created_at"].utcoffset().total_seconds() == 0

def test_restored_version_requires_source_metadata() -> None:
    with pytest.raises(ValidationError, match="source_version_id"):
        TimetableVersion(
            timetable_id=PydanticObjectId(),
            version_number=2,
            change_type=VersionChangeType.RESTORED,
            entry_count=0,
            snapshot_hash="sha256:example",
            snapshot_schema_version=1,
        )


def test_room_allocations_validate_interval_and_exclusive_owner() -> None:
    common = {
        "room_id": PydanticObjectId(),
        "academic_term_id": PydanticObjectId(),
        "allocation_key": "main",
        "scope_key": "department:test",
        "allocation_policy": AllocationPolicy.DEPARTMENT_EXCLUSIVE,
        "weekdays": ["monday"],
        "start_minute": 540,
        "end_minute": 600,
    }

    with pytest.raises(ValidationError, match="department_id"):
        RoomAllocation(**common)
    with pytest.raises(ValidationError, match="end after it starts"):
        RoomAllocation(
            **{
                **common,
                "department_id": PydanticObjectId(),
                "end_minute": 540,
            }
        )


def test_offering_meeting_components_and_entry_intervals_are_validated() -> None:
    requirement = MeetingRequirement(
        component_code="lab",
        weekly_meetings=1,
        duration_minutes=120,
        required_room_type=RoomType.LABORATORY,
    )
    with pytest.raises(ValidationError, match="unique per offering"):
        CourseOffering(
            section_id=PydanticObjectId(),
            course_id=PydanticObjectId(),
            component_code="lab",
            meeting_requirements=[requirement, requirement],
        )

    with pytest.raises(ValidationError, match="end after it starts"):
        TimetableEntry(
            timetable_id=PydanticObjectId(),
            version_id=PydanticObjectId(),
            entry_key="d5a5a9a2-6682-45fc-8ccf-37d1feae1dd1",
            course_offering_id=PydanticObjectId(),
            section_id=PydanticObjectId(),
            component_code="lab",
            meeting_index=1,
            day_of_week="monday",
            start_minute=600,
            end_minute=600,
        )


def test_publication_requires_explicit_expected_current_version() -> None:
    values = {
        "batch_id": PydanticObjectId(),
        "timetable_id": PydanticObjectId(),
        "version_id": PydanticObjectId(),
        "version_number": 1,
        "snapshot_hash": "sha256:example",
    }

    with pytest.raises(ValidationError, match="expected_current_version_id"):
        PublicationBatchItem(**values)

    initial_item = PublicationBatchItem(
        **values,
        expected_current_version_id=None,
    )
    assert initial_item.expected_current_version_id is None


def test_system_actor_identity_is_stable() -> None:
    assert ActorIdentity(
        actor_type=ActorType.SYSTEM,
        actor_id="timetable_optimizer",
    ).actor_id == "timetable_optimizer"
    with pytest.raises(ValidationError, match="system actor ID"):
        ActorIdentity(actor_type=ActorType.SYSTEM, actor_id="other")


def test_timetable_audit_has_edit_session_reference_and_actor_time_index() -> None:
    assert "edit_session_id" in TimetableAuditEvent.model_fields
    indexes = [index.document for index in TimetableAuditEvent.Settings.indexes]

    assert any(
        index.get("name") == "ix_audit_actor_time"
        and index["key"] == {
            "actor.actor_type": 1,
            "actor.actor_id": 1,
            "occurred_at": -1,
        }
        for index in indexes
    )


def test_unique_indexes_use_safe_normalized_or_partial_keys() -> None:
    constraint_indexes = [
        index.document for index in SchedulingConstraint.Settings.indexes
    ]
    assert all(
        index.get("partialFilterExpression")
        for index in constraint_indexes
        if index.get("unique")
    )

    room_identity_indexes = [
        index.document for index in RoomAllocation.Settings.indexes
    ]
    assert any(
        index.get("unique")
        and index["key"] == {
            "room_id": 1,
            "academic_term_id": 1,
            "allocation_key": 1,
        }
        and index.get("partialFilterExpression") == {"status": "active"}
        for index in room_identity_indexes
    )


def test_application_reference_validation_reports_missing_ids(monkeypatch) -> None:
    department_id = PydanticObjectId()
    program = Program(
        department_id=department_id,
        code="CS",
        name="Computer Science",
        normal_duration_semesters=8,
    )

    class FakeCursor:
        async def to_list(self, length=None):
            return []

    class FakeCollection:
        def find(self, *_args, **_kwargs):
            return FakeCursor()

    monkeypatch.setattr(
        Department,
        "get_pymongo_collection",
        classmethod(lambda _cls: FakeCollection()),
    )

    with pytest.raises(MissingDocumentReferenceError, match="departments"):
        asyncio.run(validate_document_references(program))


@pytest.mark.parametrize("version_timetable_matches", [True, False])
def test_timetable_entry_references_are_checked_for_ownership(
    monkeypatch, version_timetable_matches: bool
) -> None:
    timetable_id = PydanticObjectId()
    version_id = PydanticObjectId()
    offering_id = PydanticObjectId()
    section_id = PydanticObjectId()
    term_id = PydanticObjectId()
    other_timetable_id = PydanticObjectId()
    entry = TimetableEntry(
        timetable_id=timetable_id,
        version_id=version_id,
        entry_key="d5a5a9a2-6682-45fc-8ccf-37d1feae1dd1",
        course_offering_id=offering_id,
        section_id=section_id,
        component_code="lecture",
        meeting_index=1,
        day_of_week="monday",
        start_minute=600,
        end_minute=660,
    )

    rows_by_model = {
        Timetable: {
            timetable_id: {
                "_id": timetable_id,
                "academic_term_id": term_id,
            }
        },
        TimetableVersion: {
            version_id: {
                "_id": version_id,
                "timetable_id": (
                    timetable_id if version_timetable_matches else other_timetable_id
                ),
                "version_number": 1,
            }
        },
        CourseOffering: {
            offering_id: {"_id": offering_id, "section_id": section_id}
        },
        Section: {section_id: {"_id": section_id, "academic_term_id": term_id}},
    }

    class FakeCursor:
        def __init__(self, rows: list[dict[str, object]]) -> None:
            self.rows = rows

        async def to_list(self, length=None):
            return self.rows

    class FakeCollection:
        def __init__(self, rows: dict[PydanticObjectId, dict[str, object]]) -> None:
            self.rows = rows

        def find(self, query, *_args, **_kwargs):
            identifiers = query["_id"]["$in"]
            return FakeCursor(
                [self.rows[identifier] for identifier in identifiers if identifier in self.rows]
            )

        async def find_one(self, query, *_args, **_kwargs):
            return self.rows.get(query["_id"])

    for model, rows in rows_by_model.items():
        monkeypatch.setattr(
            model,
            "get_pymongo_collection",
            classmethod(lambda _cls, rows=rows: FakeCollection(rows)),
        )

    if version_timetable_matches:
        asyncio.run(validate_document_references(entry))
    else:
        with pytest.raises(
            InvalidDocumentRelationshipError,
            match="entry version must belong to its timetable",
        ):
            asyncio.run(validate_document_references(entry))

"""Route registration and OpenAPI tests for off-day adjustment."""

import asyncio
from datetime import datetime
from types import SimpleNamespace

from beanie import PydanticObjectId
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.main import create_app
from app.schemas.generation_api import (
    OffDayAdjustmentResponse,
    OffDayAdjustmentVersionResponse,
    SemesterActualOffDays,
    TimetableVersionEntryResponse,
)


class FakeDatabaseManager:
    async def connect(self):
        return None

    async def close(self):
        return None


class FakeGenerationOrchestrator:
    async def close(self):
        return None


def test_off_day_adjustment_routes_are_registered_with_request_and_response_models():
    app = create_app(
        settings=Settings(_env_file=None),
        database_manager=FakeDatabaseManager(),
        generation_orchestrator=FakeGenerationOrchestrator(),
    )
    paths = app.openapi()["paths"]

    assert "/api/v1/generation/off-day-adjustments/semesters" in paths
    assert "/api/v1/generation/off-day-adjustments" in paths
    assert (
        "/api/v1/generation/off-day-adjustments/versions/{version_id}"
        in paths
    )
    operation = paths["/api/v1/generation/off-day-adjustments"]["post"]
    assert operation["responses"]["200"]["content"]["application/json"]
    assert "/api/v1/generation/alternatives/persist" in paths
    assert "/api/v1/generation/runs/{run_id}/alternatives" in paths
    assert "/api/v1/generation/runs/{run_id}" in paths
    assert "/api/v1/generation/runs/{run_id}/select" in paths


def test_adjustment_accepts_generation_run_and_uses_selected_assignments():
    app = create_app(
        settings=Settings(_env_file=None),
        database_manager=FakeDatabaseManager(),
        generation_orchestrator=FakeGenerationOrchestrator(),
    )

    class FakeAlternativeService:
        async def select_alternative(self, *, run_id, alternative_id):
            return {
                "run_id": str(run_id),
                "alternative_id": alternative_id,
                "status": "selected",
                "snapshot_hash": "a" * 64,
                "assignments": [{
                    "meeting_key": "offering-1:1:1",
                    "offering_id": "65f000000000000000000010",
                    "section_id": "65f000000000000000000003",
                    "course_id": "65f000000000000000000011",
                    "component_code": "LECTURE",
                    "weekly_meeting_index": 1,
                    "weekday": "monday",
                    "start_minute": 540,
                    "end_minute": 600,
                    "instructor_id": "65f000000000000000000012",
                    "room_id": "65f000000000000000000013",
                }],
                "validated": True,
            }

    class FakeOffDayService:
        def __init__(self):
            self.payload = None

        async def adjust(self, payload):
            self.payload = payload
            return OffDayAdjustmentResponse(
                timetable_id="65f000000000000000000020",
                timetable_code="TT-TEST",
                original_version_id="65f000000000000000000021",
                adjusted_version_id="65f000000000000000000022",
                original_version_number=1,
                adjusted_version_number=2,
                confirmed_snapshot_id="65f000000000000000000099",
                allocation_content_sha256="b" * 64,
                generation_snapshot_hash="a" * 64,
                original_content_sha256="c" * 64,
                adjusted_content_sha256="d" * 64,
                meeting_count=1,
                candidate_count=1,
                elapsed_seconds=0.1,
                semester_off_days=[],
                assignments=payload.selected_alternative_assignments,
            )

    alternative_service = FakeAlternativeService()
    off_day_service = FakeOffDayService()
    app.state.generation_alt_service = alternative_service
    app.state.alt_service = alternative_service
    app.state.off_day_adjustment_service = off_day_service
    alternative_id = "e" * 64

    body = {
        "scope": {
            "department_id": "65f000000000000000000001",
            "academic_term_id": "65f000000000000000000002",
            "confirmed_snapshot_id": "65f000000000000000000099",
        },
        "generation_run_id": "65f000000000000000000030",
        "generation_snapshot_hash": "a" * 64,
        "allocation_content_sha256": "b" * 64,
        "alternative_id": alternative_id,
        "selected_alternative_assignments": [{
            "meeting_key": "stale",
            "offering_id": "65f000000000000000000010",
            "section_id": "65f000000000000000000003",
            "course_id": "65f000000000000000000011",
            "component_code": "LECTURE",
            "weekly_meeting_index": 1,
            "weekday": "tuesday",
            "start_minute": 600,
            "end_minute": 660,
            "instructor_id": "65f000000000000000000012",
            "room_id": "65f000000000000000000013",
        }],
        "semester_preferences": [{
            "semester_number": 3,
            "off_day_count": 1,
        }],
    }

    async def call_adjustment():
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://testserver",
        ) as client:
            return await client.post(
                "/api/v1/generation/off-day-adjustments",
                json=body,
            )

    response = asyncio.run(call_adjustment())

    assert response.status_code == 200
    assert off_day_service.payload is not None
    assignments = off_day_service.payload.selected_alternative_assignments
    assert len(assignments) == 1
    assert assignments[0].meeting_key == "offering-1:1:1"
    assert assignments[0].weekday == "monday"


def test_complete_persist_select_adjust_and_retrieve_workflow():
    app = create_app(
        settings=Settings(_env_file=None),
        database_manager=FakeDatabaseManager(),
        generation_orchestrator=FakeGenerationOrchestrator(),
    )

    run_id = "65f000000000000000000030"
    alternative_id = "f" * 64
    snapshot_hash = "a" * 64
    allocation_hash = "b" * 64
    assignments = [{
        "meeting_key": "semester-1-meeting",
        "offering_id": "65f000000000000000000010",
        "section_id": "65f000000000000000000003",
        "course_id": "65f000000000000000000011",
        "component_code": "LECTURE",
        "weekly_meeting_index": 1,
        "weekday": "monday",
        "start_minute": 480,
        "end_minute": 540,
        "instructor_id": "65f000000000000000000012",
        "room_id": "65f000000000000000000013",
    }, {
        "meeting_key": "semester-2-meeting",
        "offering_id": "65f000000000000000000014",
        "section_id": "65f000000000000000000004",
        "course_id": "65f000000000000000000015",
        "component_code": "LECTURE",
        "weekly_meeting_index": 1,
        "weekday": "monday",
        "start_minute": 540,
        "end_minute": 600,
        "instructor_id": "65f000000000000000000016",
        "room_id": "65f000000000000000000017",
    }]

    class InMemoryAlternativeService:
        def __init__(self):
            self.run = None
            self.alternatives = []
            self.selected_id = None

        async def persist_alternatives(self, **payload):
            self.run = {
                "id": run_id,
                "department_id": "65f000000000000000000001",
                "academic_term_id": "65f000000000000000000002",
                "confirmed_snapshot_id": payload["scope"].confirmed_snapshot_id,
                "snapshot_hash": payload["snapshot_hash"],
                "scope_policy_hash": payload["scope_policy_hash"],
                "status": "completed",
                "meeting_count": payload["meeting_count"],
                "candidate_count": payload["candidate_count"],
                "alternatives_generated": payload["alternatives_generated"],
                "created_at": "2026-11-29T00:00:00+00:00",
                "expires_at": None,
            }
            self.alternatives = [
                SimpleNamespace(
                    alternative_id=alternative_id,
                    rank=1,
                    total_penalty=100,
                    assignments=assignments,
                    breakdown=[],
                )
            ]
            return SimpleNamespace(id=run_id)

        async def get_run(self, *, run_id):
            run_record = self.run

            class MemoryRun:
                pass

            memory_run = MemoryRun()
            for key, value in run_record.items():
                setattr(memory_run, key, value)
            memory_run.id = PydanticObjectId(run_id)
            memory_run.confirmed_snapshot_id = PydanticObjectId(
                str(run_record["confirmed_snapshot_id"])
            )
            memory_run.created_at = datetime.fromisoformat(
                run_record["created_at"]
            )
            memory_run.expires_at = None
            return memory_run, self.alternatives

        async def select_alternative(self, *, run_id, alternative_id):
            self.selected_id = alternative_id
            return {
                "run_id": str(run_id),
                "alternative_id": alternative_id,
                "status": "selected",
                "snapshot_hash": snapshot_hash,
                "assignments": assignments,
                "validated": True,
            }

    class InMemoryOffDayService:
        def __init__(self):
            self.preferences = None
            self.selected_assignments = None
            self.final_entries = None

        async def adjust(self, payload):
            self.preferences = {
                item.semester_number: item.off_day_count
                for item in payload.semester_preferences
            }
            self.selected_assignments = payload.selected_alternative_assignments
            self.final_entries = [
                assignment.model_copy(
                    update={
                        "weekday": (
                            "tuesday"
                            if assignment.meeting_key == "semester-1-meeting"
                            else "wednesday"
                        )
                    }
                )
                for assignment in payload.selected_alternative_assignments
            ]
            return OffDayAdjustmentResponse(
                timetable_id="65f000000000000000000020",
                timetable_code="TT-INTEGRATION",
                original_version_id="65f000000000000000000021",
                adjusted_version_id="65f000000000000000000022",
                original_version_number=1,
                adjusted_version_number=2,
                confirmed_snapshot_id="65f000000000000000000099",
                allocation_content_sha256=allocation_hash,
                generation_snapshot_hash=snapshot_hash,
                original_content_sha256="c" * 64,
                adjusted_content_sha256="d" * 64,
                meeting_count=len(self.selected_assignments),
                candidate_count=4,
                elapsed_seconds=0.1,
                semester_off_days=[
                    SemesterActualOffDays(
                        semester_number=1,
                        off_day_count=1,
                        off_weekdays=["monday"],
                    ),
                    SemesterActualOffDays(
                        semester_number=2,
                        off_day_count=2,
                        off_weekdays=["monday", "tuesday"],
                    ),
                ],
                assignments=self.final_entries,
            )

        async def get_version(self, version_id):
            return OffDayAdjustmentVersionResponse(
                timetable_id="65f000000000000000000020",
                timetable_code="TT-INTEGRATION",
                version_id=str(version_id),
                version_number=2,
                change_type="smart_adjusted",
                parent_version_id="65f000000000000000000021",
                source_version_id="65f000000000000000000021",
                snapshot_hash="d" * 64,
                entry_count=2,
                confirmed_snapshot_id="65f000000000000000000099",
                allocation_content_sha256=allocation_hash,
                generation_snapshot_hash=snapshot_hash,
                semester_off_days=[
                    SemesterActualOffDays(
                        semester_number=1,
                        off_day_count=1,
                        off_weekdays=["monday"],
                    ),
                    SemesterActualOffDays(
                        semester_number=2,
                        off_day_count=2,
                        off_weekdays=["monday", "tuesday"],
                    ),
                ],
                entries=[
                    TimetableVersionEntryResponse(
                        entry_key="meeting-1",
                        course_offering_id="65f000000000000000000010",
                        section_id="65f000000000000000000003",
                        component_code="LECTURE",
                        semester_number=1,
                        meeting_index=1,
                        day_of_week="tuesday",
                        start_minute=480,
                        end_minute=540,
                        faculty_ids=["65f000000000000000000012"],
                        room_id="65f000000000000000000013",
                    ),
                    TimetableVersionEntryResponse(
                        entry_key="meeting-2",
                        course_offering_id="65f000000000000000000014",
                        section_id="65f000000000000000000004",
                        component_code="LECTURE",
                        semester_number=2,
                        meeting_index=1,
                        day_of_week="wednesday",
                        start_minute=540,
                        end_minute=600,
                        faculty_ids=["65f000000000000000000016"],
                        room_id="65f000000000000000000017",
                    ),
                ],
            )

    alternative_service = InMemoryAlternativeService()
    off_day_service = InMemoryOffDayService()
    app.state.generation_alt_service = alternative_service
    app.state.alt_service = alternative_service
    app.state.off_day_adjustment_service = off_day_service

    async def call_workflow():
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://testserver",
        ) as client:
            persist = await client.post(
                "/api/v1/generation/alternatives/persist",
                json={
                    "scope": {
                        "department_id": "65f000000000000000000001",
                        "academic_term_id": "65f000000000000000000002",
                        "confirmed_snapshot_id": "65f000000000000000000099",
                    },
                    "snapshot_hash": snapshot_hash,
                    "scope_policy_hash": "scope-policy",
                    "meeting_count": 2,
                    "candidate_count": 4,
                    "alternatives_generated": 1,
                    "alternatives": [{
                        "alternative_id": alternative_id,
                        "rank": 1,
                        "total_penalty": 100,
                        "assignments": assignments,
                        "breakdown": [],
                    }],
                },
            )
            listed = await client.get(
                f"/api/v1/generation/runs/{run_id}/alternatives"
            )
            retrieved_run = await client.get(
                f"/api/v1/generation/runs/{run_id}"
            )
            selected = await client.post(
                f"/api/v1/generation/runs/{run_id}/select",
                json={"alternative_id": alternative_id},
            )
            adjusted = await client.post(
                "/api/v1/generation/off-day-adjustments",
                json={
                    "scope": {
                        "department_id": "65f000000000000000000001",
                        "academic_term_id": "65f000000000000000000002",
                        "confirmed_snapshot_id": "65f000000000000000000099",
                    },
                    "generation_run_id": run_id,
                    "generation_snapshot_hash": snapshot_hash,
                    "allocation_content_sha256": allocation_hash,
                    "alternative_id": alternative_id,
                    "selected_alternative_assignments": assignments,
                    "semester_preferences": [
                        {"semester_number": 1, "off_day_count": 1},
                        {"semester_number": 2, "off_day_count": 2},
                    ],
                },
            )
            final_version = await client.get(
                "/api/v1/generation/off-day-adjustments/versions/"
                "65f000000000000000000022"
            )
            return persist, listed, retrieved_run, selected, adjusted, final_version

    persist, listed, retrieved_run, selected, adjusted, final_version = (
        asyncio.run(call_workflow())
    )

    assert persist.status_code == 200
    assert listed.status_code == 200
    assert retrieved_run.status_code == 200
    assert selected.status_code == 200
    assert adjusted.status_code == 200
    assert final_version.status_code == 200
    assert len(listed.json()) == 1
    assert selected.json()["validated"] is True
    assert selected.json()["assignments"] == assignments
    assert off_day_service.preferences == {1: 1, 2: 2}
    assert len(off_day_service.selected_assignments) == 2

    original_meetings = {
        (item["meeting_key"], item["start_minute"], item["end_minute"], item["instructor_id"], item["room_id"])
        for item in assignments
    }
    final_entries = final_version.json()["entries"]
    final_meetings = {
        (
            item["entry_key"],
            item["start_minute"],
            item["end_minute"],
            item["faculty_ids"][0],
            item["room_id"],
        )
        for item in final_entries
    }
    assert len(final_entries) == len(original_meetings)
    assert final_version.json()["semester_off_days"][0]["off_day_count"] == 1
    assert final_version.json()["semester_off_days"][1]["off_day_count"] == 2
    assert {
        (
            item["section_id"],
            item["start_minute"],
            item["end_minute"],
            item["faculty_ids"][0],
            item["room_id"],
        )
        for item in final_entries
    } == {
        (
            item["section_id"],
            item["start_minute"],
            item["end_minute"],
            item["instructor_id"],
            item["room_id"],
        )
        for item in assignments
    }
    assert len({
        (
            item["day_of_week"],
            item["start_minute"],
            item["end_minute"],
            item["faculty_ids"][0],
            item["room_id"],
        )
        for item in final_entries
    }) == len(final_entries)

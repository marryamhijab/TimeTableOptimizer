"""Offline validation tests for off-day adjustment request handling."""

import asyncio
from types import SimpleNamespace

import pytest
from beanie import PydanticObjectId

from app.core.exceptions import GenerationServiceError
from app.schemas.generation import GenerationScopeRequest
from app.schemas.generation_api import (
    GenerationAssignmentResponse,
    OffDayAdjustmentRequest,
    SemesterOffDayPreference,
)
from app.services.generation.off_day_adjustment import OffDayAdjustmentService
from app.services.generation.solver.alternatives import alternative_identifier
from app.services.generation.solver.feasibility import SelectedMeetingAssignment


class FakeOrchestrator:
    def __init__(self, snapshot, solver_input):
        self.snapshot = snapshot
        self.input_builder = SimpleNamespace(build=lambda _: solver_input)
        self.candidate_generator = SimpleNamespace(
            working_weekdays=lambda _: ("monday", "tuesday", "wednesday")
        )
        self.solve_calls = 0

    async def load_scope_snapshot(self, _request):
        return self.snapshot

    async def solve_off_day_adjustment(self, *args, **kwargs):
        self.solve_calls += 1
        raise AssertionError("invalid input must be rejected before solving")


def _request(*, snapshot_hash="a" * 64, preferences=None, alternative_id=None):
    assignment = SelectedMeetingAssignment(
        meeting_key="row-1:lecture:1",
        offering_id=str(PydanticObjectId()),
        section_id=str(PydanticObjectId()),
        course_id=str(PydanticObjectId()),
        component_code="LECTURE",
        weekly_meeting_index=1,
        weekday="monday",
        start_minute=480,
        end_minute=540,
        instructor_id=str(PydanticObjectId()),
        room_id=str(PydanticObjectId()),
    )
    return (
        assignment,
        OffDayAdjustmentRequest(
            scope=GenerationScopeRequest(
                department_id=PydanticObjectId(),
                academic_term_id=PydanticObjectId(),
                confirmed_snapshot_id=PydanticObjectId(),
            ),
            generation_snapshot_hash=snapshot_hash,
            allocation_content_sha256="b" * 64,
            alternative_id=(
                alternative_id
                or alternative_identifier("a" * 64, (assignment,))
            ),
            selected_alternative_assignments=[
                GenerationAssignmentResponse(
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
            ],
            semester_preferences=preferences
            if preferences is not None
            else [
                SemesterOffDayPreference(semester_number=1, off_day_count=1),
                SemesterOffDayPreference(semester_number=2, off_day_count=2),
            ],
        ),
    )


def _service():
    snapshot = SimpleNamespace(
        confirmed_snapshot_id=PydanticObjectId(),
        allocation_snapshot_hash="b" * 64,
        snapshot_hash="a" * 64,
        department=SimpleNamespace(id=PydanticObjectId()),
        academic_term=SimpleNamespace(id=PydanticObjectId()),
    )
    solver_input = SimpleNamespace(semester_numbers=(1, 2))
    orchestrator = FakeOrchestrator(snapshot, solver_input)
    return OffDayAdjustmentService(database_manager=None, orchestrator=orchestrator), orchestrator


def test_off_day_preferences_must_cover_every_confirmed_semester():
    service, orchestrator = _service()
    _, payload = _request(
        preferences=[SemesterOffDayPreference(semester_number=1, off_day_count=1)]
    )

    with pytest.raises(GenerationServiceError, match="every semester"):
        asyncio.run(service.adjust(payload))

    assert orchestrator.solve_calls == 0


def test_off_day_count_cannot_exceed_configured_weekdays():
    service, orchestrator = _service()
    _, payload = _request(
        preferences=[
            SemesterOffDayPreference(semester_number=1, off_day_count=4),
            SemesterOffDayPreference(semester_number=2, off_day_count=1),
        ]
    )

    with pytest.raises(GenerationServiceError, match="cannot exceed"):
        asyncio.run(service.adjust(payload))

    assert orchestrator.solve_calls == 0


def test_stale_snapshot_and_mismatched_alternative_are_rejected():
    service, orchestrator = _service()
    _, stale = _request(snapshot_hash="d" * 64)
    with pytest.raises(GenerationServiceError, match="snapshot has changed"):
        asyncio.run(service.adjust(stale))

    _, invalid_alternative = _request(alternative_id="e" * 64)
    with pytest.raises(GenerationServiceError, match="alternative ID"):
        asyncio.run(service.adjust(invalid_alternative))

    assert orchestrator.solve_calls == 0

"""Synthetic HTTP tests for the timetable generation API."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest
from beanie import PydanticObjectId
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from pydantic import ValidationError

from app.core.config import Settings
from app.core.exceptions import (
    DatabaseConnectionError,
    GenerationServiceError,
)
from app.main import create_app
from app.schemas.generation import GenerationScopeRequest
from app.schemas.generation_api import GenerationAPIOptions
from app.services.generation.orchestrator import (
    GenerationExecutionMetadata,
    GenerationOrchestrationOptions,
    GenerationOrchestrator,
    GenerationOutcomeStatus,
    GenerationResult,
    GenerationStage,
    GenerationStageTiming,
)
from app.services.generation.solver.alternatives import (
    AlternativeSearchAttempt,
    AlternativeSearchOptions,
    AlternativeSearchResult,
    AlternativeSignature,
    AlternativeStopReason,
)
from app.services.generation.solver.feasibility import (
    FeasibilityStatus,
    FeasibilitySolverResult,
    SelectedMeetingAssignment,
)
from app.services.generation.solver.scoring import (
    RankedTimetableAlternative,
    ScoredAlternativeResult,
    SoftConstraintScore,
)
from app.services.generation.loader import GenerationScopeLoader
from app.services.references import (
    InvalidDocumentRelationshipError,
    MissingDocumentReferenceError,
)

DEPARTMENT_ID = "65f000000000000000000001"
TERM_ID = "65f000000000000000000002"
SECTION_ID = "65f000000000000000000003"


def make_scope_body() -> dict[str, object]:
    return {
        "department_id": DEPARTMENT_ID,
        "academic_term_id": TERM_ID,
        "semester_number": 3,
        "section_ids": [SECTION_ID],
    }


def make_assignment() -> SelectedMeetingAssignment:
    return SelectedMeetingAssignment(
        meeting_key="offering-1:1:1",
        offering_id="offering-1",
        section_id=SECTION_ID,
        course_id="course-1",
        component_code="LECTURE",
        weekly_meeting_index=1,
        weekday="monday",
        start_minute=540,
        end_minute=600,
        instructor_id="faculty-1",
        room_id="room-1",
    )


def make_feasible_alternative() -> FeasibilitySolverResult:
    return FeasibilitySolverResult(
        status=FeasibilityStatus.FEASIBLE,
        assignments=(make_assignment(),),
        infeasibility_info=(),
        cp_sat_status_name="FEASIBLE",
    )


def make_result(
    status: GenerationOutcomeStatus = GenerationOutcomeStatus.COMPLETED,
    *,
    alternatives: tuple[FeasibilitySolverResult, ...] | None = None,
    scored: bool = True,
    stop_reason: AlternativeStopReason | None = None,
    failure_stage: GenerationStage | None = None,
    error_details: tuple[str, ...] = (),
) -> GenerationResult:
    selected = (
        alternatives
        if alternatives is not None
        else (make_feasible_alternative(),)
    )
    if stop_reason is None:
        stop_reason = AlternativeStopReason.REQUESTED_LIMIT_REACHED
    requested_limit_reached = (
        stop_reason == AlternativeStopReason.REQUESTED_LIMIT_REACHED
    )
    search_space_exhausted = (
        stop_reason == AlternativeStopReason.SEARCH_SPACE_EXHAUSTED
    )
    time_expired = stop_reason == AlternativeStopReason.TIME_BUDGET_EXPIRED
    empty_attempt_status = {
        AlternativeStopReason.SEARCH_SPACE_EXHAUSTED: FeasibilityStatus.INFEASIBLE,
        AlternativeStopReason.TIME_BUDGET_EXPIRED: FeasibilityStatus.TIME_LIMIT,
        AlternativeStopReason.UNKNOWN_STATUS: FeasibilityStatus.UNKNOWN,
        AlternativeStopReason.MODEL_INVALID: FeasibilityStatus.MODEL_INVALID,
        AlternativeStopReason.REQUESTED_LIMIT_REACHED: FeasibilityStatus.UNKNOWN,
    }[stop_reason]
    search_result = AlternativeSearchResult(
        alternatives=selected,
        attempts=(
            AlternativeSearchAttempt(
                attempt_number=1,
                status=(
                    selected[-1].status
                    if selected
                    else empty_attempt_status
                ),
                cp_sat_status_name="INTERNAL-DIAGNOSTIC-NOT-FOR-API",
                wall_time_seconds=0.25,
                alternative_index=1 if selected else None,
                infeasibility_info=("INTERNAL-DIAGNOSTIC-NOT-FOR-API",),
            ),
        ),
        alternatives_generated=len(selected),
        requested_limit_reached=requested_limit_reached,
        search_space_exhausted=search_space_exhausted,
        time_budget_exhausted=time_expired,
        time_budget_expired=time_expired,
        stop_reason=stop_reason,
        error_details=error_details,
    )
    scoring_result = None
    if scored and selected:
        assignment = selected[0].assignments[0]
        signature = (
            AlternativeSignature(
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
            ),
        )
        scoring_result = ScoredAlternativeResult(
            ranked_alternatives=(
                RankedTimetableAlternative(
                    rank=1,
                    total_penalty=125,
                    signature=signature,
                    alternative=selected[0],
                    breakdown=(
                        SoftConstraintScore(
                            constraint_id="soft-constraint-1",
                            kind="minimize_section_gaps",
                            scope_key="institution:global",
                            raw_penalty=5,
                            normalized_weight=25,
                            contribution=125,
                        ),
                    ),
                ),
            ),
            alternatives_preserved=len(selected),
        )
    return GenerationResult(
        status=status,
        snapshot_hash="a" * 64,
        search_result=search_result,
        scoring_result=scoring_result,
        execution=GenerationExecutionMetadata(
            total_elapsed_seconds=1.5,
            stage_timings=(
                GenerationStageTiming(
                    stage=GenerationStage.SNAPSHOT,
                    elapsed_seconds=0.1,
                ),
                GenerationStageTiming(
                    stage=GenerationStage.ALTERNATIVES,
                    elapsed_seconds=1.0,
                ),
            ),
            meeting_count=1,
            candidate_count=3,
            alternatives_generated=len(selected),
            search_attempt_count=1,
        ),
        failure_stage=failure_stage,
        error_details=error_details,
    )


class FakeDatabaseManager:
    def __init__(
        self,
        events: list[str] | None = None,
        *,
        connect_error: Exception | None = None,
    ) -> None:
        self.events = events if events is not None else []
        self.connect_error = connect_error

    async def connect(self) -> None:
        self.events.append("database.connect")
        if self.connect_error is not None:
            raise self.connect_error

    async def close(self) -> None:
        self.events.append("database.close")


class FakeGenerationOrchestrator:
    def __init__(
        self,
        *,
        result: GenerationResult | None = None,
        error: BaseException | None = None,
        close_error: Exception | None = None,
        events: list[str] | None = None,
        options: GenerationOrchestrationOptions | None = None,
    ) -> None:
        self.result = result or make_result()
        self.error = error
        self.close_error = close_error
        self.events = events if events is not None else []
        self.options = options or GenerationOrchestrationOptions()
        self.calls: list[
            tuple[GenerationScopeRequest, object]
        ] = []

    async def generate(self, scope, *, search_options):
        self.calls.append((scope, search_options))
        if self.error is not None:
            raise self.error
        return self.result

    async def close(self) -> None:
        self.events.append("orchestrator.close")
        if self.close_error is not None:
            raise self.close_error


def make_app(
    orchestrator: FakeGenerationOrchestrator | None = None,
    database: FakeDatabaseManager | None = None,
) -> tuple[FastAPI, FakeGenerationOrchestrator, FakeDatabaseManager]:
    generation_orchestrator = orchestrator or FakeGenerationOrchestrator()
    database_manager = database or FakeDatabaseManager()
    app = create_app(
        settings=Settings(_env_file=None),
        database_manager=database_manager,
        generation_orchestrator=generation_orchestrator,
    )
    return app, generation_orchestrator, database_manager


async def post_json(app: FastAPI, body: dict[str, object]) -> Response:
    async with app.router.lifespan_context(app):
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://testserver",
        ) as client:
            return await client.post(
                "/api/v1/generation/alternatives",
                json=body,
            )


def test_request_defaults_and_application_scoped_dependency_injection() -> None:
    app, orchestrator, _ = make_app()

    response = asyncio.run(
        post_json(app, {"scope": make_scope_body()})
    )

    assert app.state.generation_orchestrator is orchestrator
    assert response.status_code == 200
    scope, options = orchestrator.calls[0]
    assert scope.section_ids == [PydanticObjectId(SECTION_ID)]
    assert options.alternative_limit == 10
    assert options.overall_time_budget_seconds == 30
    assert options.per_attempt_time_limit_seconds == 5


def test_null_section_ids_selects_all_sections_in_the_scope() -> None:
    app, orchestrator, _ = make_app()
    scope = make_scope_body()
    scope["section_ids"] = None

    response = asyncio.run(post_json(app, {"scope": scope}))

    assert response.status_code == 200
    assert orchestrator.calls[0][0].section_ids is None


def test_confirmed_snapshot_request_accepts_department_wide_scope_and_returns_hashes() -> None:
    snapshot_id = "65f000000000000000000099"
    allocation_hash = "b" * 64
    result = replace(
        make_result(),
        confirmed_snapshot_id=snapshot_id,
        allocation_content_sha256=allocation_hash,
    )
    app, orchestrator, _ = make_app(
        FakeGenerationOrchestrator(result=result)
    )
    body = {
        "scope": {
            "department_id": DEPARTMENT_ID,
            "academic_term_id": TERM_ID,
            "confirmed_snapshot_id": snapshot_id,
        }
    }

    response = asyncio.run(post_json(app, body))

    assert response.status_code == 200
    assert orchestrator.calls[0][0].confirmed_snapshot_id == PydanticObjectId(
        snapshot_id
    )
    assert orchestrator.calls[0][0].semester_number is None
    assert response.json()["confirmed_snapshot_id"] == snapshot_id
    assert response.json()["allocation_content_sha256"] == allocation_hash


def test_confirmed_snapshot_request_cannot_be_limited_to_one_semester() -> None:
    app, orchestrator, _ = make_app()
    scope = make_scope_body()
    scope["confirmed_snapshot_id"] = "65f000000000000000000099"

    response = asyncio.run(post_json(app, {"scope": scope}))

    assert response.status_code == 422
    assert orchestrator.calls == []


@pytest.mark.parametrize(
    ("limit", "overall", "per_attempt"),
    (
        (1, 0.1, 0.1),
        (100, 120, 120),
    ),
)
def test_generation_option_boundaries_are_accepted(
    limit: int,
    overall: float,
    per_attempt: float,
) -> None:
    options = GenerationAPIOptions(
        alternative_limit=limit,
        overall_time_budget_seconds=overall,
        per_attempt_time_limit_seconds=per_attempt,
    )

    assert options.alternative_limit == limit


@pytest.mark.parametrize(
    "values",
    (
        {"alternative_limit": 0},
        {"alternative_limit": 101},
        {"alternative_limit": True},
        {"alternative_limit": "10"},
        {"overall_time_budget_seconds": 0},
        {"overall_time_budget_seconds": -1},
        {"overall_time_budget_seconds": 121},
        {"overall_time_budget_seconds": float("nan")},
        {"overall_time_budget_seconds": float("inf")},
        {"overall_time_budget_seconds": "30"},
        {"per_attempt_time_limit_seconds": 0},
        {"per_attempt_time_limit_seconds": float("inf")},
        {
            "overall_time_budget_seconds": 4,
            "per_attempt_time_limit_seconds": 5,
        },
    ),
)
def test_invalid_generation_options_are_rejected_without_coercion(
    values: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        GenerationAPIOptions.model_validate(values)


@pytest.mark.parametrize(
    "extra_field",
    (
        {"unexpected": True},
        {"options": {"unexpected": True}},
        {"scope": {**make_scope_body(), "unexpected": True}},
    ),
)
def test_unknown_request_fields_are_rejected(
    extra_field: dict[str, object],
) -> None:
    body = {"scope": make_scope_body(), **extra_field}
    app, _, _ = make_app()

    response = asyncio.run(post_json(app, body))

    assert response.status_code == 422


def test_explicit_options_are_forwarded_per_request() -> None:
    orchestrator = FakeGenerationOrchestrator(
        options=GenerationOrchestrationOptions(
            alternative_search=AlternativeSearchOptions(
                num_search_workers=3,
                random_seed=47,
            )
        )
    )
    app, orchestrator, _ = make_app(orchestrator)
    body = {
        "scope": make_scope_body(),
        "options": {
            "alternative_limit": 7,
            "overall_time_budget_seconds": 45,
            "per_attempt_time_limit_seconds": 8,
        },
    }

    response = asyncio.run(post_json(app, body))

    assert response.status_code == 200
    _, options = orchestrator.calls[0]
    assert (
        options.alternative_limit,
        options.overall_time_budget_seconds,
        options.per_attempt_time_limit_seconds,
        options.num_search_workers,
        options.random_seed,
    ) == (7, 45, 8, 3, 47)


def test_success_response_serializes_assignments_scores_and_metadata() -> None:
    app, _, _ = make_app()

    response = asyncio.run(post_json(app, {"scope": make_scope_body()}))
    payload = response.json()

    assert response.status_code == 200
    assert payload["status"] == "completed"
    assert payload["snapshot_hash"] == "a" * 64
    assert payload["alternatives"][0]["rank"] == 1
    assert len(payload["alternatives"][0]["alternative_id"]) == 64
    assert payload["alternatives"][0]["score"] == {
        "total_penalty": 125,
        "breakdown": [
            {
                "constraint_id": "soft-constraint-1",
                "kind": "minimize_section_gaps",
                "scope_key": "institution:global",
                "raw_penalty": 5,
                "normalized_weight": 25,
                "contribution": 125,
            }
        ],
    }
    assert payload["alternatives"][0]["assignments"][0]["room_id"] == "room-1"
    assert payload["search"]["requested_limit_reached"] is True
    assert payload["search"]["attempts"][0]["wall_time_seconds"] == 0.25
    assert "INTERNAL-DIAGNOSTIC-NOT-FOR-API" not in response.text
    assert payload["execution"]["candidate_count"] == 3


def test_infeasible_and_incomplete_searches_are_explicit() -> None:
    infeasible_result = make_result(
        GenerationOutcomeStatus.INFEASIBLE,
        alternatives=(),
        scored=False,
        stop_reason=AlternativeStopReason.SEARCH_SPACE_EXHAUSTED,
        failure_stage=GenerationStage.ALTERNATIVES,
    )
    app, _, _ = make_app(
        FakeGenerationOrchestrator(result=infeasible_result)
    )

    infeasible = asyncio.run(post_json(app, {"scope": make_scope_body()}))
    assert infeasible.status_code == 200
    assert infeasible.json()["status"] == "infeasible"
    assert infeasible.json()["alternatives"] == []
    assert infeasible.json()["search"]["search_space_exhausted"] is True

    partial_result = make_result(
        GenerationOutcomeStatus.TIME_LIMIT,
        stop_reason=AlternativeStopReason.TIME_BUDGET_EXPIRED,
        failure_stage=GenerationStage.ALTERNATIVES,
        error_details=("INTERNAL-DIAGNOSTIC-NOT-FOR-API",),
    )
    app, _, _ = make_app(FakeGenerationOrchestrator(result=partial_result))
    partial = asyncio.run(post_json(app, {"scope": make_scope_body()}))

    assert partial.status_code == 200
    assert partial.json()["status"] == "time_limit"
    assert len(partial.json()["alternatives"]) == 1
    assert partial.json()["alternatives"][0]["rank"] == 1
    assert partial.json()["search"]["time_budget_expired"] is True
    assert "INTERNAL-DIAGNOSTIC-NOT-FOR-API" not in partial.text


def test_model_invalid_status_is_visible_without_solver_diagnostics() -> None:
    result = make_result(
        GenerationOutcomeStatus.MODEL_INVALID,
        alternatives=(),
        scored=False,
        stop_reason=AlternativeStopReason.MODEL_INVALID,
        failure_stage=GenerationStage.ALTERNATIVES,
        error_details=("INTERNAL-DIAGNOSTIC-NOT-FOR-API",),
    )
    app, _, _ = make_app(FakeGenerationOrchestrator(result=result))

    response = asyncio.run(post_json(app, {"scope": make_scope_body()}))
    payload = response.json()

    assert response.status_code == 200
    assert payload["status"] == "model_invalid"
    assert payload["error_summary"] == "The solver rejected the generated model."
    assert payload["search"]["attempts"][0]["status"] == "model_invalid"
    assert "INTERNAL-DIAGNOSTIC-NOT-FOR-API" not in response.text


def test_scoring_failure_returns_unranked_feasible_alternatives() -> None:
    result = make_result(
        GenerationOutcomeStatus.CONFIGURATION_ERROR,
        scored=False,
        failure_stage=GenerationStage.SCORING,
        error_details=("INTERNAL-DIAGNOSTIC-NOT-FOR-API",),
    )
    app, _, _ = make_app(FakeGenerationOrchestrator(result=result))

    response = asyncio.run(post_json(app, {"scope": make_scope_body()}))
    payload = response.json()

    assert response.status_code == 200
    assert payload["status"] == "configuration_error"
    assert payload["alternatives"][0]["rank"] is None
    assert payload["alternatives"][0]["score"] is None
    assert payload["alternatives"][0]["assignments"]
    assert payload["failure_stage"] == "scoring"
    assert payload["error_summary"] == "Scoring configuration is invalid."
    assert "INTERNAL-DIAGNOSTIC-NOT-FOR-API" not in response.text


@pytest.mark.parametrize(
    ("error", "status_code", "expected_detail"),
    (
        (
            GenerationServiceError(404, "underlying record name"),
            422,
            "The selected generation scope is invalid.",
        ),
        (
            GenerationServiceError(503, "The generation database operation failed."),
            503,
            "The generation database operation failed.",
        ),
        (
            DatabaseConnectionError("private database detail"),
            503,
            "The database service is unavailable.",
        ),
        (
            RuntimeError("private unexpected detail"),
            500,
            "An unexpected error occurred.",
        ),
    ),
)
def test_http_errors_are_mapped_and_sanitized(
    error: BaseException,
    status_code: int,
    expected_detail: str,
) -> None:
    app, _, _ = make_app(FakeGenerationOrchestrator(error=error))

    response = asyncio.run(post_json(app, {"scope": make_scope_body()}))

    assert response.status_code == status_code
    assert response.json()["detail"] == expected_detail
    assert "private" not in response.text


@pytest.mark.parametrize(
    ("reference_error", "expected_detail"),
    (
        (
            MissingDocumentReferenceError(
                "Document reference does not exist: Department:65f000000000000000000099"
            ),
            "The generation scope references catalog records that do not exist.",
        ),
        (
            InvalidDocumentRelationshipError(
                "Faculty:65f000000000000000000098 belongs to "
                "Department:65f000000000000000000099"
            ),
            "The generation scope contains inconsistent catalog relationships.",
        ),
    ),
)
def test_document_reference_failures_are_sanitized_in_422_responses(
    monkeypatch: pytest.MonkeyPatch,
    reference_error: Exception,
    expected_detail: str,
) -> None:
    loader = GenerationScopeLoader()

    async def fail_get(model, document_id, session):
        raise reference_error

    monkeypatch.setattr(loader, "_get", fail_get)
    with pytest.raises(GenerationServiceError) as raised:
        asyncio.run(
            loader.load(
                GenerationScopeRequest.model_validate(make_scope_body()),
                session=SimpleNamespace(in_transaction=True),
            )
        )

    app, _, _ = make_app(
        FakeGenerationOrchestrator(error=raised.value)
    )
    response = asyncio.run(
        post_json(app, {"scope": make_scope_body()})
    )

    assert response.status_code == 422
    assert response.json()["detail"] == expected_detail
    assert "Department" not in response.text
    assert "Faculty" not in response.text
    assert "65f000000000000000000098" not in response.text
    assert "65f000000000000000000099" not in response.text


def test_concurrent_requests_forward_independent_options() -> None:
    async def scenario() -> None:
        orchestrator = FakeGenerationOrchestrator()
        app, _, _ = make_app(orchestrator)
        body_a = {
            "scope": make_scope_body(),
            "options": {
                "alternative_limit": 2,
                "overall_time_budget_seconds": 20,
                "per_attempt_time_limit_seconds": 4,
            },
        }
        body_b = {
            "scope": make_scope_body(),
            "options": {
                "alternative_limit": 6,
                "overall_time_budget_seconds": 60,
                "per_attempt_time_limit_seconds": 12,
            },
        }
        async with app.router.lifespan_context(app):
            async with AsyncClient(
                transport=ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://testserver",
            ) as client:
                responses = await asyncio.gather(
                    client.post(
                        "/api/v1/generation/alternatives",
                        json=body_a,
                    ),
                    client.post(
                        "/api/v1/generation/alternatives",
                        json=body_b,
                    ),
                )

        assert [response.status_code for response in responses] == [200, 200]
        received = {
            (
                options.alternative_limit,
                options.overall_time_budget_seconds,
                options.per_attempt_time_limit_seconds,
            )
            for _, options in orchestrator.calls
        }
        assert received == {(2, 20, 4), (6, 60, 12)}

    asyncio.run(scenario())


def test_orchestrator_closes_before_database_manager() -> None:
    async def scenario() -> None:
        events: list[str] = []
        orchestrator = FakeGenerationOrchestrator(events=events)
        database = FakeDatabaseManager(events)
        app, _, _ = make_app(orchestrator, database)

        async with app.router.lifespan_context(app):
            assert app.state.generation_orchestrator is orchestrator

        assert events == [
            "database.connect",
            "orchestrator.close",
            "database.close",
        ]

    asyncio.run(scenario())


def test_database_closes_when_orchestrator_shutdown_fails() -> None:
    async def scenario() -> None:
        events: list[str] = []
        orchestrator = FakeGenerationOrchestrator(
            events=events,
            close_error=RuntimeError("shutdown failed"),
        )
        database = FakeDatabaseManager(events)
        app, _, _ = make_app(orchestrator, database)

        with pytest.raises(RuntimeError, match="shutdown failed"):
            async with app.router.lifespan_context(app):
                pass

        assert events == [
            "database.connect",
            "orchestrator.close",
            "database.close",
        ]

    asyncio.run(scenario())


def test_startup_failure_still_closes_orchestrator_and_database() -> None:
    async def scenario() -> None:
        events: list[str] = []
        orchestrator = FakeGenerationOrchestrator(events=events)
        database = FakeDatabaseManager(
            events,
            connect_error=RuntimeError("startup failed"),
        )
        app, _, _ = make_app(orchestrator, database)

        with pytest.raises(RuntimeError, match="startup failed"):
            async with app.router.lifespan_context(app):
                pass

        assert events == [
            "database.connect",
            "orchestrator.close",
            "database.close",
        ]

    asyncio.run(scenario())


def test_default_app_orchestrator_closes_owned_executor_before_database() -> None:
    async def scenario() -> None:
        events: list[str] = []
        database = FakeDatabaseManager(events)
        app = create_app(
            settings=Settings(_env_file=None),
            database_manager=database,
        )
        orchestrator = app.state.generation_orchestrator

        assert isinstance(orchestrator, GenerationOrchestrator)
        assert orchestrator._owns_executor
        executor = orchestrator._cpu_executor
        original_shutdown = executor.shutdown

        def recording_shutdown(*, wait: bool = True) -> None:
            events.append("orchestrator.executor.shutdown")
            original_shutdown(wait=wait)

        executor.shutdown = recording_shutdown
        async with app.router.lifespan_context(app):
            assert app.state.generation_orchestrator is orchestrator

        assert orchestrator._closed
        assert events == [
            "database.connect",
            "orchestrator.executor.shutdown",
            "database.close",
        ]

    asyncio.run(scenario())


def test_default_app_database_closes_when_executor_shutdown_fails() -> None:
    async def scenario() -> None:
        events: list[str] = []
        database = FakeDatabaseManager(events)
        app = create_app(
            settings=Settings(_env_file=None),
            database_manager=database,
        )
        orchestrator = app.state.generation_orchestrator
        assert isinstance(orchestrator, GenerationOrchestrator)
        executor = orchestrator._cpu_executor
        original_shutdown = executor.shutdown
        attempts = 0

        def fail_once(*, wait: bool = True) -> None:
            nonlocal attempts
            attempts += 1
            events.append("orchestrator.executor.shutdown")
            original_shutdown(wait=wait)
            if attempts == 1:
                raise RuntimeError("synthetic executor shutdown failure")

        executor.shutdown = fail_once
        with pytest.raises(
            RuntimeError,
            match="synthetic executor shutdown failure",
        ):
            async with app.router.lifespan_context(app):
                pass

        assert not orchestrator._closed
        assert events == [
            "database.connect",
            "orchestrator.executor.shutdown",
            "database.close",
        ]

        await orchestrator.close()
        assert orchestrator._closed
        assert attempts == 2

    asyncio.run(scenario())

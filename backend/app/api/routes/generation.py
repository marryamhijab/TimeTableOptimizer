"""HTTP API for in-memory timetable alternative generation."""

from dataclasses import replace

from fastapi import APIRouter, Depends, Request
from beanie import PydanticObjectId

from app.core.exceptions import GenerationServiceError
from app.schemas.generation_api import (
    GenerationAlternativeResponse,
    GenerationAlternativeScoreResponse,
    GenerationAlternativesRequest,
    GenerationAlternativesResponse,
    GenerationAssignmentResponse,
    GenerationExecutionResponse,
    GenerationScoreBreakdownResponse,
    GenerationSearchAttemptResponse,
    GenerationSearchResponse,
    GenerationStageTimingResponse,
    OffDayAdjustmentRequest,
    OffDayAdjustmentResponse,
    OffDayAdjustmentSemestersResponse,
    OffDayAdjustmentVersionResponse,
)
from app.schemas.generation_persistence import (
    AlternativeSelectionRequest,
    AlternativeSelectionResponse,
    GenerationRunRequest,
    GenerationRunResponse,
)
from app.services.generation.alternative_persistence import (
    GenerationAlternativeService,
)
from app.services.generation.orchestrator import (
    GenerationOrchestrator,
    GenerationOutcomeStatus,
    GenerationResult,
    GenerationStage,
)
from app.services.generation.solver.feasibility import FeasibilitySolverResult
from app.services.generation.solver.alternatives import alternative_identifier
from app.services.generation.off_day_adjustment import OffDayAdjustmentService

router = APIRouter(prefix="/generation", tags=["generation"])

_INCOMPLETE_SUMMARIES = {
    GenerationOutcomeStatus.TIME_LIMIT: (
        "Alternative search reached its time limit; returned alternatives may be partial."
    ),
    GenerationOutcomeStatus.UNKNOWN: (
        "Alternative search stopped before completion."
    ),
    GenerationOutcomeStatus.MODEL_INVALID: (
        "The solver rejected the generated model."
    ),
    GenerationOutcomeStatus.INFEASIBLE: (
        "No feasible timetable exists for the selected scope."
    ),
}

_STAGE_CONFIGURATION_SUMMARIES = {
    "input": "Generation input configuration is invalid.",
    "candidates": "Candidate-generation configuration is invalid.",
    "alternatives": "Alternative-search configuration is invalid.",
    "scoring": "Scoring configuration is invalid.",
}


def get_generation_orchestrator(
    request: Request,
) -> GenerationOrchestrator:
    orchestrator = getattr(
        request.app.state,
        "generation_orchestrator",
        None,
    )
    if orchestrator is None:
        raise GenerationServiceError(
            503,
            "The generation service is unavailable.",
        )
    return orchestrator


def get_off_day_adjustment_service(
    request: Request,
) -> OffDayAdjustmentService:
    service = getattr(request.app.state, "off_day_adjustment_service", None)
    if service is None:
        raise GenerationServiceError(
            503,
            "The timetable adjustment service is unavailable.",
        )
    return service


def get_alternative_service(request: Request) -> GenerationAlternativeService:
    service = getattr(request.app.state, "generation_alt_service", None)
    if service is None:
        raise GenerationServiceError(
            503,
            "The generation alternative service is unavailable.",
        )
    return service


@router.post(
    "/alternatives",
    response_model=GenerationAlternativesResponse,
    summary="Generate timetable alternatives",
    description=(
        "Generates feasible timetable alternatives in memory. This endpoint "
        "has no authentication or department-level authorization and is "
        "unsuitable for production or public access until both are implemented."
    ),
)
async def generate_alternatives(
    payload: GenerationAlternativesRequest,
    orchestrator: GenerationOrchestrator = Depends(
        get_generation_orchestrator
    ),
) -> GenerationAlternativesResponse:
    options = replace(
        orchestrator.options.alternative_search,
        alternative_limit=payload.options.alternative_limit,
        overall_time_budget_seconds=(
            payload.options.overall_time_budget_seconds
        ),
        per_attempt_time_limit_seconds=(
            payload.options.per_attempt_time_limit_seconds
        ),
    )
    try:
        result = await orchestrator.generate(
            payload.scope,
            search_options=options,
        )
    except GenerationServiceError as exc:
        if exc.status_code == 404:
            raise GenerationServiceError(
                422,
                "The selected generation scope is invalid.",
            ) from exc
        raise
    return _to_response(result)


@router.get(
    "/off-day-adjustments/semesters",
    response_model=OffDayAdjustmentSemestersResponse,
    summary="List semesters available for off-day adjustment",
    description=(
        "Returns the semesters and configured working weekdays for a verified "
        "confirmed allocation. Authentication and department authorization are "
        "not implemented; this endpoint is not production/public-ready."
    ),
)
async def list_adjustment_semesters(
    department_id: PydanticObjectId,
    academic_term_id: PydanticObjectId,
    confirmed_snapshot_id: PydanticObjectId,
    service: OffDayAdjustmentService = Depends(
        get_off_day_adjustment_service
    ),
) -> OffDayAdjustmentSemestersResponse:
    return await service.get_semesters(
        department_id=department_id,
        academic_term_id=academic_term_id,
        confirmed_snapshot_id=confirmed_snapshot_id,
    )


@router.post(
    "/off-day-adjustments",
    response_model=OffDayAdjustmentResponse,
    summary="Create a semester-wise off-day adjusted timetable",
    description=(
        "Validates the selected generated alternative against the confirmed "
        "snapshot, solves per-semester off-days, and saves the baseline and "
        "adjusted schedules as immutable versions. Authentication and "
        "department authorization are not implemented."
    ),
)
async def adjust_off_days(
    payload: OffDayAdjustmentRequest,
    service: OffDayAdjustmentService = Depends(
        get_off_day_adjustment_service
    ),
    alternative_service: GenerationAlternativeService = Depends(
        get_alternative_service
    ),
) -> OffDayAdjustmentResponse:
    if payload.generation_run_id is not None:
        try:
            run_id = PydanticObjectId(payload.generation_run_id)
        except Exception:
            raise GenerationServiceError(
                422,
                "Invalid generation run ID format.",
            )
        selection = await alternative_service.select_alternative(
            run_id=run_id,
            alternative_id=payload.alternative_id,
        )
        if selection["snapshot_hash"] != payload.generation_snapshot_hash:
            raise GenerationServiceError(
                409,
                "The persisted generation run does not match the adjustment snapshot.",
            )
        payload = payload.model_copy(
            update={
                "selected_alternative_assignments": [
                    GenerationAssignmentResponse.model_validate(item)
                    for item in selection["assignments"]
                ],
            }
        )
    return await service.adjust(payload)


@router.get(
    "/off-day-adjustments/versions/{version_id}",
    response_model=OffDayAdjustmentVersionResponse,
    summary="Retrieve a saved adjusted timetable version",
    description=(
        "Returns version-scoped entries only after persisted count and "
        "content-hash verification."
    ),
)
async def get_adjusted_version(
    version_id: PydanticObjectId,
    service: OffDayAdjustmentService = Depends(
        get_off_day_adjustment_service
    ),
) -> OffDayAdjustmentVersionResponse:
    return await service.get_version(version_id)


def _to_response(result: GenerationResult) -> GenerationAlternativesResponse:
    alternatives: list[GenerationAlternativeResponse] = []
    if result.scoring_result is not None:
        for ranked in result.scoring_result.ranked_alternatives:
            if not isinstance(ranked.alternative, FeasibilitySolverResult):
                raise RuntimeError(
                    "The scorer returned an unsupported alternative type."
                )
            alternatives.append(
                GenerationAlternativeResponse(
                    alternative_id=alternative_identifier(
                        result.snapshot_hash,
                        ranked.alternative.assignments,
                    ),
                    rank=ranked.rank,
                    score=GenerationAlternativeScoreResponse(
                        total_penalty=ranked.total_penalty,
                        breakdown=[
                            GenerationScoreBreakdownResponse(
                                constraint_id=item.constraint_id,
                                kind=item.kind,
                                scope_key=item.scope_key,
                                raw_penalty=item.raw_penalty,
                                normalized_weight=item.normalized_weight,
                                contribution=item.contribution,
                            )
                            for item in ranked.breakdown
                        ],
                    ),
                    assignments=_assignment_responses(
                        ranked.alternative
                    ),
                )
            )
    elif result.search_result is not None:
        alternatives.extend(
            GenerationAlternativeResponse(
                alternative_id=alternative_identifier(
                    result.snapshot_hash,
                    alternative.assignments,
                ),
                rank=None,
                score=None,
                assignments=_assignment_responses(alternative),
            )
            for alternative in result.search_result.alternatives
        )

    search = None
    if result.search_result is not None:
        search_result = result.search_result
        search = GenerationSearchResponse(
            stop_reason=search_result.stop_reason.value,
            alternatives_generated=search_result.alternatives_generated,
            requested_limit_reached=search_result.requested_limit_reached,
            search_space_exhausted=search_result.search_space_exhausted,
            time_budget_exhausted=search_result.time_budget_exhausted,
            time_budget_expired=search_result.time_budget_expired,
            attempts=[
                GenerationSearchAttemptResponse(
                    attempt_number=attempt.attempt_number,
                    status=attempt.status.value,
                    wall_time_seconds=attempt.wall_time_seconds,
                    alternative_index=attempt.alternative_index,
                )
                for attempt in search_result.attempts
            ],
        )

    failure_stage = (
        result.failure_stage.value
        if result.failure_stage is not None
        else None
    )
    return GenerationAlternativesResponse(
        status=result.status.value,
        snapshot_hash=result.snapshot_hash,
        confirmed_snapshot_id=result.confirmed_snapshot_id,
        allocation_content_sha256=result.allocation_content_sha256,
        alternatives=alternatives,
        search=search,
        execution=GenerationExecutionResponse(
            total_elapsed_seconds=result.execution.total_elapsed_seconds,
            stage_timings=[
                GenerationStageTimingResponse(
                    stage=timing.stage.value,
                    elapsed_seconds=timing.elapsed_seconds,
                )
                for timing in result.execution.stage_timings
            ],
            meeting_count=result.execution.meeting_count,
            candidate_count=result.execution.candidate_count,
            alternatives_generated=result.execution.alternatives_generated,
            search_attempt_count=result.execution.search_attempt_count,
        ),
        failure_stage=failure_stage,
        error_summary=_error_summary(result),
        error_details=(
            list(result.error_details)
            if result.failure_stage in {
                GenerationStage.INPUT,
                GenerationStage.CANDIDATES,
            }
            else []
        ),
    )


def _assignment_responses(
    alternative: FeasibilitySolverResult,
) -> list[GenerationAssignmentResponse]:
    return [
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
        for assignment in alternative.assignments
    ]


def _error_summary(result: GenerationResult) -> str | None:
    if result.status == GenerationOutcomeStatus.COMPLETED:
        return None
    if result.status == GenerationOutcomeStatus.CONFIGURATION_ERROR:
        stage = (
            result.failure_stage.value
            if result.failure_stage is not None
            else None
        )
        return _STAGE_CONFIGURATION_SUMMARIES.get(
            stage,
            "Generation configuration is invalid.",
        )
    return _INCOMPLETE_SUMMARIES.get(
        result.status,
        "Generation did not complete.",
    )
# Phase 4: Generation run and alternative persistence


def _persisted_alternative_response(
    alternative,
) -> GenerationAlternativeResponse:
    return GenerationAlternativeResponse(
        alternative_id=alternative.alternative_id,
        rank=alternative.rank,
        score=(
            {
                "total_penalty": alternative.total_penalty,
                "breakdown": [
                    GenerationScoreBreakdownResponse(
                        constraint_id=item.get("constraint_id"),
                        kind=item.get("kind"),
                        scope_key=item.get("scope_key"),
                        raw_penalty=item.get("raw_penalty"),
                        normalized_weight=item.get("normalized_weight"),
                        contribution=item.get("contribution"),
                    )
                    for item in (alternative.breakdown or [])
                ],
            }
            if alternative.total_penalty is not None
            else None
        ),
        assignments=[
            GenerationAssignmentResponse.model_validate(item)
            for item in alternative.assignments
        ],
    )


@router.post(
    "/alternatives/persist",
    response_model=GenerationRunResponse,
    summary="Persist generated alternatives as a generation run",
)
async def persist_generation_run(
    payload: GenerationRunRequest,
    service: GenerationAlternativeService = Depends(get_alternative_service),
) -> GenerationRunResponse:
    run = await service.persist_alternatives(
        scope=payload.scope,
        snapshot_hash=payload.snapshot_hash,
        scope_policy_hash=payload.scope_policy_hash,
        meeting_count=payload.meeting_count,
        candidate_count=payload.candidate_count,
        alternatives_generated=payload.alternatives_generated,
        alternatives=[
            item.model_dump(mode="python")
            for item in payload.alternatives
        ],
        expires_in_seconds=payload.expires_in_seconds,
    )
    run, alternatives = await service.get_run(run_id=run.id)
    return _generation_run_response(run, alternatives)


@router.get(
    "/runs/{run_id}/alternatives",
    response_model=list[GenerationAlternativeResponse],
    summary="List persisted alternatives for a generation run",
)
async def list_run_alternatives(
    run_id: str,
    service: GenerationAlternativeService = Depends(get_alternative_service),
) -> list[GenerationAlternativeResponse]:
    try:
        run_pydantic_id = PydanticObjectId(run_id)
    except Exception:
        raise GenerationServiceError(422, "Invalid run ID format.")
    _, alternatives = await service.get_run(run_id=run_pydantic_id)
    return [
        _persisted_alternative_response(alternative)
        for alternative in alternatives
    ]


@router.get(
    "/runs/{run_id}",
    response_model=GenerationRunResponse,
    summary="Retrieve a persisted generation run",
)
async def get_generation_run(
    run_id: str,
    service: GenerationAlternativeService = Depends(get_alternative_service),
) -> GenerationRunResponse:
    try:
        run_pydantic_id = PydanticObjectId(run_id)
    except Exception:
        raise GenerationServiceError(422, "Invalid run ID format.")
    run, alternatives = await service.get_run(run_id=run_pydantic_id)
    return _generation_run_response(run, alternatives)


@router.post(
    "/runs/{run_id}/select",
    response_model=AlternativeSelectionResponse,
    summary="Select a stored alternative from a generation run",
)
async def select_stored_alternative(
    run_id: str,
    payload: AlternativeSelectionRequest,
    service: GenerationAlternativeService = Depends(get_alternative_service),
) -> AlternativeSelectionResponse:
    try:
        run_pydantic_id = PydanticObjectId(run_id)
    except Exception:
        raise GenerationServiceError(422, "Invalid run ID format.")
    selection = await service.select_alternative(
        run_id=run_pydantic_id,
        alternative_id=payload.alternative_id,
    )
    return AlternativeSelectionResponse(
        run_id=selection["run_id"],
        alternative_id=selection["alternative_id"],
        status=selection["status"],
        snapshot_hash=selection["snapshot_hash"],
        assignments=selection["assignments"],
        validated=selection["validated"],
    )


def _generation_run_response(run, alternatives) -> GenerationRunResponse:
    return GenerationRunResponse(
        run_id=str(run.id),
        department_id=str(run.department_id),
        academic_term_id=str(run.academic_term_id),
        confirmed_snapshot_id=(
            str(run.confirmed_snapshot_id)
            if run.confirmed_snapshot_id is not None
            else None
        ),
        snapshot_hash=run.snapshot_hash,
        scope_policy_hash=run.scope_policy_hash,
        status=run.status,
        meeting_count=run.meeting_count,
        candidate_count=run.candidate_count,
        alternatives_generated=run.alternatives_generated,
        alternatives=[
            {
                "alternative_id": alternative.alternative_id,
                "rank": alternative.rank,
                "total_penalty": alternative.total_penalty,
                "assignments": alternative.assignments,
                "breakdown": alternative.breakdown,
            }
            for alternative in alternatives
        ],
        created_at=run.created_at.isoformat(),
        expires_at=(
            run.expires_at.isoformat()
            if run.expires_at is not None
            else None
        ),
    )
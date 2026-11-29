"""In-memory generation orchestration around a short snapshot transaction."""

import asyncio
import logging
from collections.abc import Callable
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import Enum
from time import monotonic
from typing import Protocol

from pymongo.errors import PyMongoError

from app.core.exceptions import GenerationServiceError
from app.database.connection import DatabaseManager
from app.schemas.generation import GenerationScopeRequest
from app.services.generation.loader import (
    GenerationScopeLoader,
    GenerationScopeSnapshot,
)
from app.services.generation.solver.alternatives import (
    AlternativeSearchOptions,
    AlternativeSearchResult,
    AlternativeStopReason,
    CPSATAlternativeGenerator,
)
from app.services.generation.solver.candidates import (
    CandidateGenerationResult,
    MeetingCandidateGenerator,
)
from app.services.generation.solver.feasibility import (
    CPSATFeasibilitySolver,
    FeasibilityStatus,
    SelectedMeetingAssignment,
)
from app.services.generation.solver.exceptions import (
    AlternativeSearchError,
    SoftScoringConfigurationError,
    SolverCandidateConfigurationError,
    SolverCandidateInfeasibleError,
    SolverFeasibilityError,
    SolverInputError,
)
from app.services.generation.solver.input import (
    GenerationSolverInput,
    GenerationSolverInputBuilder,
)
from app.services.generation.solver.scoring import (
    AlternativeScorer,
    ScoredAlternativeResult,
)

logger = logging.getLogger(__name__)

MAX_CONCURRENT_SOLVER_RUNS = 4


class AlternativeGenerator(Protocol):
    def generate(
        self,
        solver_input: GenerationSolverInput,
        candidate_result: CandidateGenerationResult,
    ) -> AlternativeSearchResult: ...


class GenerationOutcomeStatus(str, Enum):
    COMPLETED = "completed"
    INFEASIBLE = "infeasible"
    TIME_LIMIT = "time_limit"
    UNKNOWN = "unknown"
    MODEL_INVALID = "model_invalid"
    CONFIGURATION_ERROR = "configuration_error"


class GenerationStage(str, Enum):
    SNAPSHOT = "snapshot"
    INPUT = "input"
    CANDIDATES = "candidates"
    ALTERNATIVES = "alternatives"
    SCORING = "scoring"


@dataclass(frozen=True, slots=True)
class GenerationOrchestrationOptions:
    alternative_search: AlternativeSearchOptions = field(
        default_factory=AlternativeSearchOptions
    )
    max_concurrent_solver_runs: int = 1

    def __post_init__(self) -> None:
        if (
            isinstance(self.max_concurrent_solver_runs, bool)
            or not isinstance(self.max_concurrent_solver_runs, int)
            or not 1 <= self.max_concurrent_solver_runs <= MAX_CONCURRENT_SOLVER_RUNS
        ):
            raise ValueError(
                "max_concurrent_solver_runs must be an integer between 1 and "
                f"{MAX_CONCURRENT_SOLVER_RUNS}."
            )


@dataclass(frozen=True, slots=True)
class GenerationStageTiming:
    stage: GenerationStage
    elapsed_seconds: float


@dataclass(frozen=True, slots=True)
class GenerationExecutionMetadata:
    total_elapsed_seconds: float
    stage_timings: tuple[GenerationStageTiming, ...]
    meeting_count: int | None
    candidate_count: int
    alternatives_generated: int
    search_attempt_count: int


@dataclass(frozen=True, slots=True)
class GenerationResult:
    status: GenerationOutcomeStatus
    snapshot_hash: str
    search_result: AlternativeSearchResult | None
    scoring_result: ScoredAlternativeResult | None
    execution: GenerationExecutionMetadata
    failure_stage: GenerationStage | None = None
    error_details: tuple[str, ...] = ()
    confirmed_snapshot_id: str | None = None
    allocation_content_sha256: str | None = None


@dataclass(frozen=True)
class OffDayAdjustmentSolveResult:
    snapshot: GenerationScopeSnapshot
    solver_input: GenerationSolverInput
    selected_assignments: tuple[SelectedMeetingAssignment, ...]
    adjusted_assignments: tuple[SelectedMeetingAssignment, ...]
    working_weekdays: tuple[str, ...]
    candidate_count: int
    elapsed_seconds: float


class GenerationOrchestrator:
    """Orchestrate one app-worker instance with a bounded, instance-local pool."""

    def __init__(
        self,
        database_manager: DatabaseManager,
        *,
        options: GenerationOrchestrationOptions | None = None,
        scope_loader: GenerationScopeLoader | None = None,
        input_builder: GenerationSolverInputBuilder | None = None,
        candidate_generator: MeetingCandidateGenerator | None = None,
        alternative_generator: AlternativeGenerator | None = None,
        alternative_generator_factory: (
            Callable[[AlternativeSearchOptions], AlternativeGenerator]
            | None
        ) = None,
        scorer: AlternativeScorer | None = None,
        cpu_executor: Executor | None = None,
    ) -> None:
        self.database_manager = database_manager
        self.options = options or GenerationOrchestrationOptions()
        self.scope_loader = scope_loader or GenerationScopeLoader()
        self.input_builder = input_builder or GenerationSolverInputBuilder()
        self.candidate_generator = candidate_generator or MeetingCandidateGenerator()
        self.alternative_generator = alternative_generator or CPSATAlternativeGenerator(
            options=self.options.alternative_search
        )
        self._alternative_generator_factory = (
            alternative_generator_factory
            if alternative_generator_factory is not None
            else lambda search_options: CPSATAlternativeGenerator(
                options=search_options
            )
        )
        self.scorer = scorer or AlternativeScorer()
        self._owns_executor = cpu_executor is None
        self._cpu_executor = (
            cpu_executor
            if cpu_executor is not None
            else ThreadPoolExecutor(
                max_workers=self.options.max_concurrent_solver_runs,
                thread_name_prefix="generation-solver",
            )
        )
        self._cpu_slots = asyncio.Semaphore(
            self.options.max_concurrent_solver_runs
        )
        self._lifecycle_lock = asyncio.Lock()
        self._requests_drained = asyncio.Event()
        self._requests_drained.set()
        self._active_requests = 0
        self._closing = False
        self._closed = False
        self._shutdown_task: asyncio.Task[None] | None = None

    async def generate(
        self,
        request: GenerationScopeRequest,
        *,
        search_options: AlternativeSearchOptions | None = None,
    ) -> GenerationResult:
        async with self._lifecycle_lock:
            if self._closing or self._closed:
                raise GenerationServiceError(
                    503,
                    "GenerationOrchestrator is shutting down and no longer "
                    "accepts requests.",
                )
            self._active_requests += 1
            if self._active_requests == 1:
                self._requests_drained.clear()

        try:
            return await self._generate_accepted(request, search_options)
        finally:
            async with self._lifecycle_lock:
                self._active_requests -= 1
                if self._active_requests == 0:
                    self._requests_drained.set()

    async def load_scope_snapshot(
        self,
        request: GenerationScopeRequest,
    ) -> GenerationScopeSnapshot:
        """Load a verified generation scope inside a short read transaction."""
        try:
            async with self.database_manager.client.start_session() as session:
                async with await session.start_transaction():
                    return await self.scope_loader.load(
                        request,
                        session=session,
                    )
        except GenerationServiceError:
            raise
        except PyMongoError as exc:
            logger.error(
                "Generation snapshot transaction failed (%s)",
                type(exc).__name__,
            )
            raise GenerationServiceError(
                503,
                "The generation database operation failed.",
            ) from exc

    async def solve_off_day_adjustment(
        self,
        request: GenerationScopeRequest,
        *,
        off_day_counts: dict[int, int],
        selected_assignments: tuple[SelectedMeetingAssignment, ...],
        max_time_seconds: float,
        snapshot: GenerationScopeSnapshot | None = None,
    ) -> OffDayAdjustmentSolveResult:
        if request.confirmed_snapshot_id is None:
            raise GenerationServiceError(
                422,
                "Off-day adjustment requires a confirmed allocation snapshot.",
            )
        if not 0 < max_time_seconds <= 120:
            raise GenerationServiceError(
                422,
                "The off-day adjustment time limit must be between 0 and 120 seconds.",
            )
        if snapshot is not None and (
            snapshot.confirmed_snapshot_id != request.confirmed_snapshot_id
            or snapshot.department.id != request.department_id
            or snapshot.academic_term.id != request.academic_term_id
        ):
            raise GenerationServiceError(
                422,
                "The loaded generation snapshot does not match the requested scope.",
            )
        async with self._lifecycle_lock:
            if self._closing or self._closed:
                raise GenerationServiceError(
                    503,
                    "GenerationOrchestrator is shutting down and no longer "
                    "accepts requests.",
                )
            self._active_requests += 1
            if self._active_requests == 1:
                self._requests_drained.clear()
        try:
            input_snapshot = (
                snapshot
                if snapshot is not None
                else await self.load_scope_snapshot(request)
            )
            loop = asyncio.get_running_loop()
            async with self._cpu_slots:
                future = loop.run_in_executor(
                    self._cpu_executor,
                    self._run_off_day_solver,
                    input_snapshot,
                    off_day_counts,
                    selected_assignments,
                    max_time_seconds,
                )
                try:
                    return await asyncio.shield(future)
                except asyncio.CancelledError:
                    task = asyncio.current_task()
                    if future.done() and (task is None or task.cancelling() == 0):
                        raise
                    while not future.done():
                        try:
                            await asyncio.shield(future)
                        except asyncio.CancelledError:
                            continue
                        except Exception as exc:
                            logger.error(
                                "Off-day solver failed after caller cancellation (%s)",
                                type(exc).__name__,
                            )
                            break
                    raise
        finally:
            async with self._lifecycle_lock:
                self._active_requests -= 1
                if self._active_requests == 0:
                    self._requests_drained.set()

    def _run_off_day_solver(
        self,
        snapshot: GenerationScopeSnapshot,
        off_day_counts: dict[int, int],
        selected_assignments: tuple[SelectedMeetingAssignment, ...],
        max_time_seconds: float,
    ) -> OffDayAdjustmentSolveResult:
        started = monotonic()
        try:
            solver_input = self.input_builder.build(snapshot)
            candidate_result = self.candidate_generator.generate(solver_input)
            working_weekdays = self.candidate_generator.working_weekdays(
                solver_input
            )
        except SolverInputError as exc:
            raise GenerationServiceError(
                422,
                f"Confirmed allocation input is invalid: {exc}",
            ) from exc
        except SolverCandidateInfeasibleError as exc:
            raise GenerationServiceError(
                409,
                f"The confirmed allocation has no valid candidates: {exc}",
            ) from exc
        except SolverCandidateConfigurationError as exc:
            raise GenerationServiceError(
                422,
                f"Generation policy is invalid: {exc}",
            ) from exc

        validation_error = CPSATFeasibilitySolver.validate_assignments(
            solver_input,
            candidate_result,
            selected_assignments,
        )
        if validation_error is not None:
            raise GenerationServiceError(
                422,
                f"The selected alternative is not a complete feasible schedule: "
                f"{validation_error}",
            )

        adjusted = CPSATFeasibilitySolver(
            max_time_seconds=max_time_seconds,
            num_search_workers=1,
        ).solve(
            solver_input,
            candidate_result,
            off_day_counts=off_day_counts,
            working_weekdays=working_weekdays,
            preferred_assignments=selected_assignments,
        )
        if adjusted.status == FeasibilityStatus.INFEASIBLE:
            raise GenerationServiceError(
                409,
                "No feasible timetable satisfies all semester-wise off-day "
                "preferences and existing hard constraints.",
            )
        if adjusted.status == FeasibilityStatus.TIME_LIMIT:
            raise GenerationServiceError(
                504,
                "The off-day solver reached its time limit without a complete "
                "feasible timetable.",
            )
        if adjusted.status == FeasibilityStatus.MODEL_INVALID:
            raise GenerationServiceError(
                500,
                "The off-day solver rejected the adjustment model.",
            )
        if adjusted.status not in (
            FeasibilityStatus.FEASIBLE,
            FeasibilityStatus.OPTIMAL,
        ):
            raise GenerationServiceError(
                503,
                "The off-day solver stopped before finding a complete timetable.",
            )
        return OffDayAdjustmentSolveResult(
            snapshot=snapshot,
            solver_input=solver_input,
            selected_assignments=selected_assignments,
            adjusted_assignments=adjusted.assignments,
            working_weekdays=working_weekdays,
            candidate_count=sum(
                len(candidate_set.candidates)
                for candidate_set in candidate_result.meeting_candidates
            ),
            elapsed_seconds=max(0.0, monotonic() - started),
        )

    async def _generate_accepted(
        self,
        request: GenerationScopeRequest,
        search_options: AlternativeSearchOptions | None,
    ) -> GenerationResult:
        started_at = monotonic()
        snapshot_started_at = monotonic()
        snapshot = await self.load_scope_snapshot(request)
        snapshot_elapsed = max(0.0, monotonic() - snapshot_started_at)
        loop = asyncio.get_running_loop()
        async with self._cpu_slots:
            future = loop.run_in_executor(
                self._cpu_executor,
                self._run_in_memory_pipeline,
                snapshot,
                started_at,
                snapshot_elapsed,
                search_options,
            )
            try:
                return await asyncio.shield(future)
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if future.done() and (task is None or task.cancelling() == 0):
                    raise
                while not future.done():
                    try:
                        await asyncio.shield(future)
                    except asyncio.CancelledError:
                        continue
                    except Exception as exc:
                        logger.error(
                            "Generation worker failed after caller cancellation (%s)",
                            type(exc).__name__,
                        )
                        break
                raise

    async def close(self) -> None:
        """Stop admission, drain requests, and retry failed shutdowns on later calls."""
        async with self._lifecycle_lock:
            if self._shutdown_task is None:
                self._closing = True
                self._shutdown_task = asyncio.create_task(
                    self._finish_shutdown()
                )
                self._shutdown_task.add_done_callback(
                    self._log_shutdown_failure
                )
            shutdown_task = self._shutdown_task
        await asyncio.shield(shutdown_task)

    async def _finish_shutdown(self) -> None:
        try:
            await self._requests_drained.wait()
            if self._owns_executor:
                await asyncio.to_thread(
                    self._cpu_executor.shutdown,
                    wait=True,
                )
        except BaseException:
            async with self._lifecycle_lock:
                if self._shutdown_task is asyncio.current_task():
                    self._shutdown_task = None
            raise
        async with self._lifecycle_lock:
            self._closed = True

    @staticmethod
    def _log_shutdown_failure(task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.error(
                "Generation worker-pool shutdown failed (%s)",
                type(error).__name__,
            )

    def _run_in_memory_pipeline(
        self,
        snapshot: GenerationScopeSnapshot,
        started_at: float,
        snapshot_elapsed: float,
        search_options: AlternativeSearchOptions | None,
    ) -> GenerationResult:
        stage_timings = [
            GenerationStageTiming(
                stage=GenerationStage.SNAPSHOT,
                elapsed_seconds=snapshot_elapsed,
            )
        ]
        meeting_count: int | None = None
        candidate_count = 0
        search_result: AlternativeSearchResult | None = None
        scoring_result: ScoredAlternativeResult | None = None
        snapshot_hash = snapshot.snapshot_hash
        snapshot_id = getattr(snapshot, "confirmed_snapshot_id", None)
        confirmed_snapshot_id = (
            str(snapshot_id)
            if snapshot_id is not None
            else None
        )
        allocation_content_sha256 = getattr(
            snapshot,
            "allocation_snapshot_hash",
            None,
        )

        stage_started_at = monotonic()
        try:
            solver_input = self.input_builder.build(snapshot)
        except SolverInputError as exc:
            stage_timings.append(
                self._stage_timing(GenerationStage.INPUT, stage_started_at)
            )
            return self._failure(
                status=GenerationOutcomeStatus.CONFIGURATION_ERROR,
                stage=GenerationStage.INPUT,
                details=(str(exc),),
                snapshot_hash=snapshot_hash,
                started_at=started_at,
                stage_timings=stage_timings,
                meeting_count=meeting_count,
                candidate_count=candidate_count,
                search_result=search_result,
                scoring_result=scoring_result,
                confirmed_snapshot_id=confirmed_snapshot_id,
                allocation_content_sha256=allocation_content_sha256,
            )
        stage_timings.append(
            self._stage_timing(GenerationStage.INPUT, stage_started_at)
        )
        meeting_count = len(solver_input.meetings)

        stage_started_at = monotonic()
        try:
            candidate_result = self.candidate_generator.generate(solver_input)
        except SolverCandidateInfeasibleError as exc:
            stage_timings.append(
                self._stage_timing(GenerationStage.CANDIDATES, stage_started_at)
            )
            return self._failure(
                status=GenerationOutcomeStatus.INFEASIBLE,
                stage=GenerationStage.CANDIDATES,
                details=(str(exc),),
                snapshot_hash=snapshot_hash,
                started_at=started_at,
                stage_timings=stage_timings,
                meeting_count=meeting_count,
                candidate_count=candidate_count,
                search_result=search_result,
                scoring_result=scoring_result,
                confirmed_snapshot_id=confirmed_snapshot_id,
                allocation_content_sha256=allocation_content_sha256,
            )
        except SolverCandidateConfigurationError as exc:
            stage_timings.append(
                self._stage_timing(GenerationStage.CANDIDATES, stage_started_at)
            )
            return self._failure(
                status=GenerationOutcomeStatus.CONFIGURATION_ERROR,
                stage=GenerationStage.CANDIDATES,
                details=(str(exc),),
                snapshot_hash=snapshot_hash,
                started_at=started_at,
                stage_timings=stage_timings,
                meeting_count=meeting_count,
                candidate_count=candidate_count,
                search_result=search_result,
                scoring_result=scoring_result,
                confirmed_snapshot_id=confirmed_snapshot_id,
                allocation_content_sha256=allocation_content_sha256,
            )
        stage_timings.append(
            self._stage_timing(GenerationStage.CANDIDATES, stage_started_at)
        )
        candidate_count = sum(
            len(candidate_set.candidates)
            for candidate_set in candidate_result.meeting_candidates
        )

        stage_started_at = monotonic()
        try:
            alternative_generator = self.alternative_generator
            if (
                search_options is not None
                and search_options != self.options.alternative_search
            ):
                alternative_generator = self._alternative_generator_factory(
                    search_options
                )
            search_result = alternative_generator.generate(
                solver_input,
                candidate_result,
            )
        except AlternativeSearchError as exc:
            stage_timings.append(
                self._stage_timing(GenerationStage.ALTERNATIVES, stage_started_at)
            )
            return self._failure(
                status=GenerationOutcomeStatus.CONFIGURATION_ERROR,
                stage=GenerationStage.ALTERNATIVES,
                details=(str(exc),),
                snapshot_hash=snapshot_hash,
                started_at=started_at,
                stage_timings=stage_timings,
                meeting_count=meeting_count,
                candidate_count=candidate_count,
                search_result=search_result,
                scoring_result=scoring_result,
                confirmed_snapshot_id=confirmed_snapshot_id,
                allocation_content_sha256=allocation_content_sha256,
            )
        except SolverFeasibilityError as exc:
            stage_timings.append(
                self._stage_timing(GenerationStage.ALTERNATIVES, stage_started_at)
            )
            return self._failure(
                status=GenerationOutcomeStatus.MODEL_INVALID,
                stage=GenerationStage.ALTERNATIVES,
                details=(str(exc),),
                snapshot_hash=snapshot_hash,
                started_at=started_at,
                stage_timings=stage_timings,
                meeting_count=meeting_count,
                candidate_count=candidate_count,
                search_result=search_result,
                scoring_result=scoring_result,
                confirmed_snapshot_id=confirmed_snapshot_id,
                allocation_content_sha256=allocation_content_sha256,
            )
        stage_timings.append(
            self._stage_timing(GenerationStage.ALTERNATIVES, stage_started_at)
        )

        if search_result.alternatives:
            stage_started_at = monotonic()
            candidate_sets_by_key = {
                candidate_set.meeting_key: candidate_set
                for candidate_set in candidate_result.meeting_candidates
            }
            try:
                scoring_result = self.scorer.score(
                    solver_input,
                    search_result,
                    candidate_sets_by_key=candidate_sets_by_key,
                )
            except SoftScoringConfigurationError as exc:
                stage_timings.append(
                    self._stage_timing(GenerationStage.SCORING, stage_started_at)
                )
                return self._failure(
                    status=GenerationOutcomeStatus.CONFIGURATION_ERROR,
                    stage=GenerationStage.SCORING,
                    details=(str(exc),),
                    snapshot_hash=snapshot_hash,
                    started_at=started_at,
                    stage_timings=stage_timings,
                    meeting_count=meeting_count,
                    candidate_count=candidate_count,
                    search_result=search_result,
                    scoring_result=None,
                    confirmed_snapshot_id=confirmed_snapshot_id,
                    allocation_content_sha256=allocation_content_sha256,
                )
            stage_timings.append(
                self._stage_timing(GenerationStage.SCORING, stage_started_at)
            )

        status = self._status_for_search(search_result)
        failed = status in {
            GenerationOutcomeStatus.INFEASIBLE,
            GenerationOutcomeStatus.TIME_LIMIT,
            GenerationOutcomeStatus.UNKNOWN,
            GenerationOutcomeStatus.MODEL_INVALID,
        }
        return GenerationResult(
            status=status,
            snapshot_hash=snapshot_hash,
            search_result=search_result,
            scoring_result=scoring_result,
            execution=self._metadata(
                started_at=started_at,
                stage_timings=stage_timings,
                meeting_count=meeting_count,
                candidate_count=candidate_count,
                search_result=search_result,
            ),
            failure_stage=GenerationStage.ALTERNATIVES if failed else None,
            error_details=(
                self._search_failure_details(search_result)
                if failed
                else ()
            ),
            confirmed_snapshot_id=confirmed_snapshot_id,
            allocation_content_sha256=allocation_content_sha256,
        )

    @staticmethod
    def _status_for_search(
        search_result: AlternativeSearchResult,
    ) -> GenerationOutcomeStatus:
        if search_result.stop_reason == AlternativeStopReason.TIME_BUDGET_EXPIRED:
            return GenerationOutcomeStatus.TIME_LIMIT
        if search_result.stop_reason == AlternativeStopReason.UNKNOWN_STATUS:
            return GenerationOutcomeStatus.UNKNOWN
        if search_result.stop_reason == AlternativeStopReason.MODEL_INVALID:
            return GenerationOutcomeStatus.MODEL_INVALID
        if search_result.stop_reason == AlternativeStopReason.SEARCH_SPACE_EXHAUSTED:
            return (
                GenerationOutcomeStatus.COMPLETED
                if search_result.alternatives
                else GenerationOutcomeStatus.INFEASIBLE
            )
        return (
            GenerationOutcomeStatus.COMPLETED
            if search_result.alternatives
            else GenerationOutcomeStatus.MODEL_INVALID
        )

    @staticmethod
    def _search_failure_details(
        search_result: AlternativeSearchResult,
    ) -> tuple[str, ...]:
        if search_result.error_details:
            return search_result.error_details
        if search_result.attempts:
            attempt_details = search_result.attempts[-1].infeasibility_info
            if attempt_details:
                return attempt_details
        if search_result.stop_reason == AlternativeStopReason.TIME_BUDGET_EXPIRED:
            return ("The alternative-search time budget expired.",)
        if search_result.stop_reason == AlternativeStopReason.UNKNOWN_STATUS:
            return ("Alternative search stopped with UNKNOWN status.",)
        if search_result.stop_reason == AlternativeStopReason.MODEL_INVALID:
            return ("Alternative search reported an invalid CP-SAT model.",)
        if search_result.stop_reason == AlternativeStopReason.SEARCH_SPACE_EXHAUSTED:
            return ("No feasible timetable exists for this generation scope.",)
        return ("Alternative search stopped without producing a complete result.",)

    @staticmethod
    def _stage_timing(
        stage: GenerationStage,
        started_at: float,
    ) -> GenerationStageTiming:
        return GenerationStageTiming(
            stage=stage,
            elapsed_seconds=max(0.0, monotonic() - started_at),
        )

    @classmethod
    def _metadata(
        cls,
        *,
        started_at: float,
        stage_timings: list[GenerationStageTiming],
        meeting_count: int | None,
        candidate_count: int,
        search_result: AlternativeSearchResult | None,
    ) -> GenerationExecutionMetadata:
        return GenerationExecutionMetadata(
            total_elapsed_seconds=max(0.0, monotonic() - started_at),
            stage_timings=tuple(stage_timings),
            meeting_count=meeting_count,
            candidate_count=candidate_count,
            alternatives_generated=(
                search_result.alternatives_generated
                if search_result is not None
                else 0
            ),
            search_attempt_count=(
                len(search_result.attempts)
                if search_result is not None
                else 0
            ),
        )

    @classmethod
    def _failure(
        cls,
        *,
        status: GenerationOutcomeStatus,
        stage: GenerationStage,
        details: tuple[str, ...],
        snapshot_hash: str,
        started_at: float,
        stage_timings: list[GenerationStageTiming],
        meeting_count: int | None,
        candidate_count: int,
        search_result: AlternativeSearchResult | None,
        scoring_result: ScoredAlternativeResult | None,
        confirmed_snapshot_id: str | None = None,
        allocation_content_sha256: str | None = None,
    ) -> GenerationResult:
        return GenerationResult(
            status=status,
            snapshot_hash=snapshot_hash,
            search_result=search_result,
            scoring_result=scoring_result,
            execution=cls._metadata(
                started_at=started_at,
                stage_timings=stage_timings,
                meeting_count=meeting_count,
                candidate_count=candidate_count,
                search_result=search_result,
            ),
            failure_stage=stage,
            error_details=details,
            confirmed_snapshot_id=confirmed_snapshot_id,
            allocation_content_sha256=allocation_content_sha256,
        )

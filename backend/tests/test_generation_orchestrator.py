"""Synthetic offline tests for generation orchestration."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from threading import Event as ThreadEvent, Lock as ThreadLock
from types import MappingProxyType, SimpleNamespace

import pytest
from beanie import PydanticObjectId
from pymongo.errors import PyMongoError

from app.core.exceptions import GenerationServiceError
from app.schemas.generation import GenerationScopeRequest
from app.services.generation.orchestrator import (
    GenerationOrchestrationOptions,
    GenerationOrchestrator,
    GenerationOutcomeStatus,
    GenerationStage,
)
from app.services.generation.solver.alternatives import (
    AlternativeSearchAttempt,
    AlternativeSearchOptions,
    AlternativeSearchResult,
    AlternativeStopReason,
)
from app.services.generation.solver.candidates import (
    CandidateGenerationResult,
    MeetingCandidate,
    MeetingCandidateSet,
)
from app.services.generation.solver.exceptions import (
    AlternativeSearchError,
    SoftScoringConfigurationError,
    SolverCandidateConfigurationError,
    SolverCandidateInfeasibleError,
    SolverInputError,
)
from app.services.generation.solver.feasibility import (
    FeasibilitySolverResult,
    FeasibilityStatus,
    SelectedMeetingAssignment,
)
from app.services.generation.solver.input import (
    ClassMeetingInput,
    GenerationSolverInput,
    RoomRequirementsInput,
)
from app.services.generation.solver.scoring import AlternativeScorer


def make_request() -> GenerationScopeRequest:
    return GenerationScopeRequest(
        department_id=PydanticObjectId(),
        academic_term_id=PydanticObjectId(),
        semester_number=3,
    )


def make_solver_input() -> GenerationSolverInput:
    meeting = ClassMeetingInput(
        meeting_key="offering-1:1:1",
        offering_id="offering-1",
        section_id="section-1",
        course_id="course-1",
        offering_component_code="LECTURE",
        requirement_component_code="LECTURE",
        requirement_index=0,
        weekly_meeting_index=1,
        required_duration_minutes=60,
        eligible_instructor_ids=("faculty-1",),
        instructor_assignment_semantics="eligible_choices",
        room_requirements=RoomRequirementsInput(
            allowed_room_types=("classroom",),
            required_room_type="classroom",
            required_features=(),
            expected_enrollment=60,
            enrollment_source="offering.expected_enrollment",
        ),
    )
    return GenerationSolverInput(
        department_id="department-1",
        academic_term_id="term-1",
        academic_term_timezone="UTC",
        academic_term_start_date=date(2026, 8, 1),
        academic_term_end_date=date(2026, 12, 15),
        semester_number=3,
        sections=(),
        meetings=(meeting,),
        faculty=(),
        rooms=(),
        room_allocations=(),
        faculty_availability=(),
        scheduling_constraints=(),
        faculty_availability_default=None,
        policy_snapshot=MappingProxyType({}),
        scope_revisions=(),
        snapshot_hash="s" * 64,
    )


def make_candidate_result() -> CandidateGenerationResult:
    candidate = MeetingCandidate(
        meeting_key="offering-1:1:1",
        weekday="monday",
        start_minute=480,
        end_minute=540,
        instructor_id="faculty-1",
        room_id="room-1",
    )
    return CandidateGenerationResult(
        meeting_candidates=(
            MeetingCandidateSet(
                meeting_key="offering-1:1:1",
                candidates=(candidate,),
            ),
        )
    )


def make_feasible_alternative() -> FeasibilitySolverResult:
    return FeasibilitySolverResult(
        status=FeasibilityStatus.FEASIBLE,
        assignments=(
            SelectedMeetingAssignment(
                meeting_key="offering-1:1:1",
                offering_id="offering-1",
                section_id="section-1",
                course_id="course-1",
                component_code="LECTURE",
                weekly_meeting_index=1,
                weekday="monday",
                start_minute=480,
                end_minute=540,
                instructor_id="faculty-1",
                room_id="room-1",
            ),
        ),
        infeasibility_info=(),
        cp_sat_status_name="FEASIBLE",
    )


def make_search_result(
    stop_reason: AlternativeStopReason = AlternativeStopReason.REQUESTED_LIMIT_REACHED,
    *,
    alternatives: tuple[FeasibilitySolverResult, ...] | None = None,
    status: FeasibilityStatus | None = None,
) -> AlternativeSearchResult:
    alternatives = (
        (make_feasible_alternative(),)
        if alternatives is None
        and stop_reason != AlternativeStopReason.SEARCH_SPACE_EXHAUSTED
        else alternatives or ()
    )
    if status is None:
        status = (
            FeasibilityStatus.INFEASIBLE
            if stop_reason == AlternativeStopReason.SEARCH_SPACE_EXHAUSTED
            and not alternatives
            else FeasibilityStatus.FEASIBLE
        )
    attempts: tuple[AlternativeSearchAttempt, ...]
    if alternatives and stop_reason in {
        AlternativeStopReason.TIME_BUDGET_EXPIRED,
        AlternativeStopReason.UNKNOWN_STATUS,
        AlternativeStopReason.MODEL_INVALID,
    }:
        prior_status = alternatives[0].status
        attempts = (
            AlternativeSearchAttempt(
                attempt_number=1,
                status=prior_status,
                cp_sat_status_name=prior_status.name,
                wall_time_seconds=0.01,
                alternative_index=1,
                infeasibility_info=(),
            ),
            AlternativeSearchAttempt(
                attempt_number=2,
                status=status,
                cp_sat_status_name=status.name,
                wall_time_seconds=0.01,
                alternative_index=None,
                infeasibility_info=("synthetic " + status.value + " detail",),
            ),
        )
    else:
        attempts = (
            AlternativeSearchAttempt(
                attempt_number=1,
                status=status,
                cp_sat_status_name=status.name,
                wall_time_seconds=0.01,
                alternative_index=1 if alternatives else None,
                infeasibility_info=(
                    ("synthetic " + status.value + " detail",)
                    if status
                    in {
                        FeasibilityStatus.INFEASIBLE,
                        FeasibilityStatus.UNKNOWN,
                        FeasibilityStatus.TIME_LIMIT,
                        FeasibilityStatus.MODEL_INVALID,
                    }
                    else ()
                ),
            ),
        )
    return AlternativeSearchResult(
        alternatives=alternatives,
        attempts=attempts,
        alternatives_generated=len(alternatives),
        requested_limit_reached=(
            stop_reason == AlternativeStopReason.REQUESTED_LIMIT_REACHED
        ),
        search_space_exhausted=(
            stop_reason == AlternativeStopReason.SEARCH_SPACE_EXHAUSTED
        ),
        time_budget_exhausted=(
            stop_reason == AlternativeStopReason.TIME_BUDGET_EXPIRED
        ),
        time_budget_expired=(
            stop_reason == AlternativeStopReason.TIME_BUDGET_EXPIRED
        ),
        stop_reason=stop_reason,
        error_details=(),
    )


class FakeTransaction:
    def __init__(
        self,
        session: "FakeSession",
        *,
        fail_on_exit: bool = False,
    ) -> None:
        self.session = session
        self.fail_on_exit = fail_on_exit

    async def __aenter__(self) -> None:
        self.session.in_transaction = True

    async def __aexit__(self, exc_type, exc, traceback) -> bool:
        self.session.in_transaction = False
        if self.fail_on_exit:
            raise PyMongoError("synthetic transaction failure")
        return False


class FakeSession:
    def __init__(self, *, fail_transaction_exit: bool = False) -> None:
        self.in_transaction = False
        self.closed = False
        self.fail_transaction_exit = fail_transaction_exit

    async def start_transaction(self) -> FakeTransaction:
        return FakeTransaction(
            self,
            fail_on_exit=self.fail_transaction_exit,
        )


class FakeSessionContext:
    def __init__(self, session: FakeSession) -> None:
        self.session = session

    async def __aenter__(self) -> FakeSession:
        return self.session

    async def __aexit__(self, exc_type, exc, traceback) -> bool:
        self.session.closed = True
        return False


class FakeClient:
    def __init__(self, session: FakeSession | None = None) -> None:
        self.session = session
        self.sessions: list[FakeSession] = []

    def start_session(self) -> FakeSessionContext:
        session = self.session or FakeSession()
        self.sessions.append(session)
        return FakeSessionContext(session)


@dataclass
class FakeDatabaseManager:
    client: FakeClient


class FakeLoader:
    def __init__(
        self,
        calls: list[str],
        *,
        error: Exception | None = None,
        load_started: asyncio.Event | None = None,
        load_release: asyncio.Event | None = None,
        load_count_reached: asyncio.Event | None = None,
        expected_load_count: int = 1,
    ) -> None:
        self.calls = calls
        self.error = error
        self.load_started = load_started
        self.load_release = load_release
        self.load_count_reached = load_count_reached
        self.expected_load_count = expected_load_count
        self.load_count = 0

    async def load(self, request, *, session):
        assert session.in_transaction
        assert not session.closed
        self.calls.append("load")
        if self.load_started is not None:
            self.load_started.set()
        if self.load_release is not None:
            await self.load_release.wait()
        if self.error is not None:
            raise self.error
        self.load_count += 1
        if (
            self.load_count_reached is not None
            and self.load_count >= self.expected_load_count
        ):
            self.load_count_reached.set()
        return SimpleNamespace(
            snapshot_hash="snapshot-hash",
            session=session,
        )


class FakeInputBuilder:
    def __init__(
        self,
        calls: list[str],
        solver_input: GenerationSolverInput,
        *,
        error: BaseException | None = None,
        build_started: ThreadEvent | None = None,
        build_release: ThreadEvent | None = None,
    ) -> None:
        self.calls = calls
        self.solver_input = solver_input
        self.error = error
        self.build_started = build_started
        self.build_release = build_release

    def build(self, snapshot):
        assert snapshot.snapshot_hash == "snapshot-hash"
        assert not snapshot.session.in_transaction
        assert snapshot.session.closed
        self.calls.append("build_input")
        if self.build_started is not None:
            self.build_started.set()
        if self.build_release is not None:
            if not self.build_release.wait(timeout=5):
                raise TimeoutError("synthetic input-builder gate timed out")
        if self.error is not None:
            raise self.error
        return self.solver_input


class FakeCandidateGenerator:
    def __init__(
        self,
        calls: list[str],
        result: CandidateGenerationResult | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.calls = calls
        self.result = result or make_candidate_result()
        self.error = error

    def generate(self, solver_input):
        self.calls.append("candidates")
        if self.error is not None:
            raise self.error
        return self.result


class FakeAlternativeGenerator:
    def __init__(
        self,
        calls: list[str],
        result: AlternativeSearchResult | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.calls = calls
        self.result = result or make_search_result()
        self.error = error

    def generate(self, solver_input, candidate_result):
        self.calls.append("alternatives")
        assert candidate_result is not None
        if self.error is not None:
            raise self.error
        return self.result


class RecordingScorer:
    def __init__(
        self,
        calls: list[str],
        *,
        error: Exception | None = None,
    ) -> None:
        self.calls = calls
        self.error = error
        self.candidate_sets_by_key = None

    def score(self, solver_input, search_result, *, candidate_sets_by_key):
        self.calls.append("score")
        self.candidate_sets_by_key = candidate_sets_by_key
        if self.error is not None:
            raise self.error
        return AlternativeScorer().score(
            solver_input,
            search_result,
            candidate_sets_by_key=candidate_sets_by_key,
        )


def make_orchestrator(
    *,
    session: FakeSession | None = None,
    calls: list[str] | None = None,
    loader_error: Exception | None = None,
    input_error: BaseException | None = None,
    candidate_error: Exception | None = None,
    alternative_error: Exception | None = None,
    scoring_error: Exception | None = None,
    search_result: AlternativeSearchResult | None = None,
    load_started: asyncio.Event | None = None,
    load_release: asyncio.Event | None = None,
    load_count_reached: asyncio.Event | None = None,
    expected_load_count: int = 1,
    build_started: ThreadEvent | None = None,
    build_release: ThreadEvent | None = None,
    max_concurrent_solver_runs: int = 1,
    dynamic_sessions: bool = False,
    cpu_executor: ThreadPoolExecutor | None = None,
    alternative_generator_factory: (
        Callable[[AlternativeSearchOptions], FakeAlternativeGenerator]
        | None
    ) = None,
) -> tuple[GenerationOrchestrator, FakeSession | None, list[str], RecordingScorer]:
    if dynamic_sessions:
        session = None
        client = FakeClient()
    else:
        session = session or FakeSession()
        client = FakeClient(session)
    calls = calls if calls is not None else []
    scorer = RecordingScorer(calls, error=scoring_error)
    orchestrator = GenerationOrchestrator(
        FakeDatabaseManager(client),
        options=GenerationOrchestrationOptions(
            alternative_search=AlternativeSearchOptions(
                alternative_limit=2,
                overall_time_budget_seconds=1,
                per_attempt_time_limit_seconds=0.5,
            ),
            max_concurrent_solver_runs=max_concurrent_solver_runs,
        ),
        scope_loader=FakeLoader(
            calls,
            error=loader_error,
            load_started=load_started,
            load_release=load_release,
            load_count_reached=load_count_reached,
            expected_load_count=expected_load_count,
        ),
        input_builder=FakeInputBuilder(
            calls,
            make_solver_input(),
            error=input_error,
            build_started=build_started,
            build_release=build_release,
        ),
        candidate_generator=FakeCandidateGenerator(
            calls,
            error=candidate_error,
        ),
        alternative_generator=FakeAlternativeGenerator(
            calls,
            result=search_result,
            error=alternative_error,
        ),
        alternative_generator_factory=alternative_generator_factory,
        scorer=scorer,
        cpu_executor=cpu_executor,
    )
    return orchestrator, session, calls, scorer


def run_generation(orchestrator: GenerationOrchestrator):
    async def run_and_close():
        try:
            return await orchestrator.generate(make_request())
        finally:
            await orchestrator.close()

    return asyncio.run(run_and_close())


def test_successful_orchestration_closes_transaction_before_cpu_stages() -> None:
    orchestrator, session, calls, scorer = make_orchestrator()

    result = run_generation(orchestrator)

    assert session.closed
    assert not session.in_transaction
    assert calls == [
        "load",
        "build_input",
        "candidates",
        "alternatives",
        "score",
    ]
    assert result.status == GenerationOutcomeStatus.COMPLETED
    assert result.snapshot_hash == "snapshot-hash"
    assert result.scoring_result is not None
    assert result.scoring_result.alternatives_preserved == 1
    assert list(scorer.candidate_sets_by_key) == ["offering-1:1:1"]
    assert result.execution.meeting_count == 1
    assert result.execution.candidate_count == 1
    assert result.execution.alternatives_generated == 1
    assert result.execution.search_attempt_count == 1
    assert [timing.stage for timing in result.execution.stage_timings] == [
        GenerationStage.SNAPSHOT,
        GenerationStage.INPUT,
        GenerationStage.CANDIDATES,
        GenerationStage.ALTERNATIVES,
        GenerationStage.SCORING,
    ]


def test_loader_failure_exits_transaction_and_skips_cpu_stages() -> None:
    error = GenerationServiceError(409, "scope is locked")
    orchestrator, session, calls, _ = make_orchestrator(loader_error=error)

    with pytest.raises(GenerationServiceError) as raised:
        run_generation(orchestrator)

    assert raised.value is error
    assert session.closed
    assert not session.in_transaction
    assert calls == ["load"]


def test_transaction_failure_is_reported_as_database_failure() -> None:
    session = FakeSession(fail_transaction_exit=True)
    orchestrator, _, calls, _ = make_orchestrator(session=session)

    with pytest.raises(GenerationServiceError, match="database operation failed") as raised:
        run_generation(orchestrator)

    assert raised.value.status_code == 503
    assert session.closed
    assert not session.in_transaction
    assert calls == ["load"]


@pytest.mark.parametrize(
    ("stage_error", "expected_stage"),
    (
        (SolverInputError("invalid input"), GenerationStage.INPUT),
        (
            SolverCandidateConfigurationError("missing explicit hours"),
            GenerationStage.CANDIDATES,
        ),
        (
            AlternativeSearchError("invalid search options"),
            GenerationStage.ALTERNATIVES,
        ),
    ),
)
def test_configuration_errors_are_explicit(
    stage_error: Exception,
    expected_stage: GenerationStage,
) -> None:
    kwargs = {
        GenerationStage.INPUT: {"input_error": stage_error},
        GenerationStage.CANDIDATES: {"candidate_error": stage_error},
        GenerationStage.ALTERNATIVES: {"alternative_error": stage_error},
    }[expected_stage]
    orchestrator, _, _, _ = make_orchestrator(**kwargs)

    result = run_generation(orchestrator)

    assert result.status == GenerationOutcomeStatus.CONFIGURATION_ERROR
    assert result.failure_stage == expected_stage
    assert result.error_details == (str(stage_error),)
    assert result.scoring_result is None


def test_candidate_generation_infeasibility_is_not_reported_as_success() -> None:
    orchestrator, _, calls, _ = make_orchestrator(
        candidate_error=SolverCandidateInfeasibleError("no valid candidates")
    )

    result = run_generation(orchestrator)

    assert result.status == GenerationOutcomeStatus.INFEASIBLE
    assert result.failure_stage == GenerationStage.CANDIDATES
    assert result.error_details == ("no valid candidates",)
    assert calls == ["load", "build_input", "candidates"]


@pytest.mark.parametrize(
    ("stop_reason", "status", "expected_outcome", "with_alternative"),
    (
        (
            AlternativeStopReason.SEARCH_SPACE_EXHAUSTED,
            FeasibilityStatus.INFEASIBLE,
            GenerationOutcomeStatus.INFEASIBLE,
            False,
        ),
        (
            AlternativeStopReason.TIME_BUDGET_EXPIRED,
            FeasibilityStatus.TIME_LIMIT,
            GenerationOutcomeStatus.TIME_LIMIT,
            True,
        ),
        (
            AlternativeStopReason.UNKNOWN_STATUS,
            FeasibilityStatus.UNKNOWN,
            GenerationOutcomeStatus.UNKNOWN,
            True,
        ),
        (
            AlternativeStopReason.MODEL_INVALID,
            FeasibilityStatus.MODEL_INVALID,
            GenerationOutcomeStatus.MODEL_INVALID,
            True,
        ),
    ),
)
def test_solver_stop_statuses_are_explicit_and_partial_alternatives_survive(
    stop_reason: AlternativeStopReason,
    status: FeasibilityStatus,
    expected_outcome: GenerationOutcomeStatus,
    with_alternative: bool,
) -> None:
    alternatives = (make_feasible_alternative(),) if with_alternative else ()
    search_result = make_search_result(
        stop_reason,
        alternatives=alternatives,
        status=status,
    )
    orchestrator, _, _, _ = make_orchestrator(search_result=search_result)

    result = run_generation(orchestrator)

    assert result.status == expected_outcome
    assert result.failure_stage == GenerationStage.ALTERNATIVES
    assert result.search_result is search_result
    if with_alternative:
        assert result.scoring_result is not None
        assert result.scoring_result.alternatives_preserved == 1
        assert len(result.scoring_result.ranked_alternatives) == 1
    else:
        assert result.scoring_result is None
    assert result.error_details


def test_scoring_failure_preserves_search_but_does_not_claim_ranking() -> None:
    scoring_error = SoftScoringConfigurationError(
        constraint_id="soft-constraint",
        kind="unsupported_kind",
        detail="Unsupported soft constraint kind.",
    )
    orchestrator, _, _, _ = make_orchestrator(scoring_error=scoring_error)

    result = run_generation(orchestrator)

    assert result.status == GenerationOutcomeStatus.CONFIGURATION_ERROR
    assert result.failure_stage == GenerationStage.SCORING
    assert result.search_result is not None
    assert result.search_result.alternatives
    assert result.scoring_result is None
    assert result.error_details == (str(scoring_error),)


def test_generation_options_bound_solver_concurrency() -> None:
    with pytest.raises(ValueError, match="max_concurrent_solver_runs"):
        GenerationOrchestrationOptions(max_concurrent_solver_runs=5)


def test_close_during_snapshot_loading_drains_request_and_rejects_new_work() -> None:
    async def scenario() -> None:
        load_started = asyncio.Event()
        load_release = asyncio.Event()
        orchestrator, _, _, _ = make_orchestrator(
            load_started=load_started,
            load_release=load_release,
        )
        accepted = asyncio.create_task(orchestrator.generate(make_request()))
        close_task = None
        try:
            await load_started.wait()
            close_task = asyncio.create_task(orchestrator.close())
            await asyncio.sleep(0)

            with pytest.raises(GenerationServiceError) as raised:
                await orchestrator.generate(make_request())
            assert raised.value.status_code == 503
            assert not close_task.done()

            load_release.set()
            result = await accepted
            await close_task

            assert result.status == GenerationOutcomeStatus.COMPLETED
            assert orchestrator._active_requests == 0
            assert orchestrator._closed
        finally:
            load_release.set()
            if close_task is not None:
                await close_task
            else:
                await orchestrator.close()

    asyncio.run(scenario())


def test_close_drains_request_waiting_for_cpu_capacity_and_keeps_loop_responsive() -> None:
    async def wait_for_thread_event(event: ThreadEvent) -> None:
        while not event.is_set():
            await asyncio.sleep(0.005)

    async def scenario() -> None:
        load_count_reached = asyncio.Event()
        build_started = ThreadEvent()
        build_release = ThreadEvent()
        orchestrator, _, _, _ = make_orchestrator(
            load_count_reached=load_count_reached,
            expected_load_count=2,
            build_started=build_started,
            build_release=build_release,
            dynamic_sessions=True,
        )
        first = asyncio.create_task(orchestrator.generate(make_request()))
        second = None
        close_task = None
        try:
            await asyncio.wait_for(wait_for_thread_event(build_started), timeout=2)
            second = asyncio.create_task(orchestrator.generate(make_request()))
            await asyncio.wait_for(load_count_reached.wait(), timeout=2)
            await asyncio.sleep(0)
            assert not second.done()

            close_task = asyncio.create_task(orchestrator.close())
            await asyncio.sleep(0)
            assert not close_task.done()
            with pytest.raises(GenerationServiceError) as raised:
                await orchestrator.generate(make_request())
            assert raised.value.status_code == 503

            await asyncio.wait_for(asyncio.sleep(0.01), timeout=0.2)
            build_release.set()
            first_result, second_result = await asyncio.gather(first, second)
            await close_task

            assert first_result.status == GenerationOutcomeStatus.COMPLETED
            assert second_result.status == GenerationOutcomeStatus.COMPLETED
            assert orchestrator._active_requests == 0
            assert all(
                session.closed and not session.in_transaction
                for session in orchestrator.database_manager.client.sessions
            )
        finally:
            build_release.set()
            if close_task is not None:
                await close_task
            else:
                await orchestrator.close()

    asyncio.run(scenario())


def test_concurrent_close_calls_share_shutdown_and_caller_cancellation_is_safe() -> None:
    async def scenario() -> None:
        load_started = asyncio.Event()
        load_release = asyncio.Event()
        orchestrator, _, _, _ = make_orchestrator(
            load_started=load_started,
            load_release=load_release,
        )
        accepted = asyncio.create_task(orchestrator.generate(make_request()))
        first_close = None
        second_close = None
        try:
            await load_started.wait()
            first_close = asyncio.create_task(orchestrator.close())
            second_close = asyncio.create_task(orchestrator.close())
            await asyncio.sleep(0)
            assert orchestrator._shutdown_task is not None
            first_close.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first_close
            assert not second_close.done()

            load_release.set()
            result = await accepted
            await second_close

            assert result.status == GenerationOutcomeStatus.COMPLETED
            assert orchestrator._closed
            assert orchestrator._active_requests == 0
        finally:
            load_release.set()
            if second_close is not None:
                await second_close
            elif first_close is not None and not first_close.cancelled():
                await first_close
            else:
                await orchestrator.close()

    asyncio.run(scenario())


def test_cancelled_generation_releases_active_tracking_before_shutdown() -> None:
    async def scenario() -> None:
        load_started = asyncio.Event()
        load_release = asyncio.Event()
        orchestrator, session, _, _ = make_orchestrator(
            load_started=load_started,
            load_release=load_release,
        )
        accepted = asyncio.create_task(orchestrator.generate(make_request()))
        try:
            await load_started.wait()
            accepted.cancel()
            with pytest.raises(asyncio.CancelledError):
                await accepted
            assert session.closed
            assert orchestrator._active_requests == 0

            await orchestrator.close()
            assert orchestrator._closed
        finally:
            load_release.set()
            await orchestrator.close()

    asyncio.run(scenario())


def test_cancelled_cpu_request_is_drained_before_executor_shutdown() -> None:
    async def wait_for_thread_event(event: ThreadEvent) -> None:
        while not event.is_set():
            await asyncio.sleep(0.005)

    async def scenario() -> None:
        build_started = ThreadEvent()
        build_release = ThreadEvent()
        orchestrator, _, _, _ = make_orchestrator(
            build_started=build_started,
            build_release=build_release,
        )
        accepted = asyncio.create_task(orchestrator.generate(make_request()))
        close_task = None
        try:
            await asyncio.wait_for(
                wait_for_thread_event(build_started),
                timeout=2,
            )
            accepted.cancel()
            close_task = asyncio.create_task(orchestrator.close())
            await asyncio.sleep(0.01)
            assert orchestrator._active_requests == 1
            assert not close_task.done()

            build_release.set()
            with pytest.raises(asyncio.CancelledError):
                await accepted
            await close_task

            assert orchestrator._active_requests == 0
            assert orchestrator._closed
        finally:
            build_release.set()
            if close_task is not None:
                await close_task
            else:
                await orchestrator.close()

    asyncio.run(scenario())


def test_repeated_cpu_cancellation_keeps_capacity_and_close_drains_worker() -> None:
    async def wait_for_thread_event(event: ThreadEvent) -> None:
        while not event.is_set():
            await asyncio.sleep(0.005)

    async def scenario() -> None:
        load_count_reached = asyncio.Event()
        build_started = ThreadEvent()
        build_release = ThreadEvent()
        orchestrator, _, calls, _ = make_orchestrator(
            load_count_reached=load_count_reached,
            expected_load_count=2,
            build_started=build_started,
            build_release=build_release,
            dynamic_sessions=True,
        )
        first = asyncio.create_task(orchestrator.generate(make_request()))
        second = None
        close_task = None
        try:
            await asyncio.wait_for(wait_for_thread_event(build_started), timeout=2)
            first.cancel()
            await asyncio.sleep(0)
            first.cancel()
            await asyncio.sleep(0)

            assert not first.done()
            assert orchestrator._active_requests == 1
            assert orchestrator._cpu_slots._value == 0

            second = asyncio.create_task(orchestrator.generate(make_request()))
            await asyncio.wait_for(load_count_reached.wait(), timeout=2)
            await asyncio.sleep(0)
            assert calls.count("build_input") == 1
            assert orchestrator._active_requests == 2
            assert orchestrator._cpu_slots._value == 0

            close_task = asyncio.create_task(orchestrator.close())
            await asyncio.sleep(0)
            assert not close_task.done()
            build_release.set()

            with pytest.raises(asyncio.CancelledError):
                await first
            second_result = await second
            await close_task

            assert second_result.status == GenerationOutcomeStatus.COMPLETED
            assert orchestrator._active_requests == 0
            assert orchestrator._cpu_slots._value == 1
            assert orchestrator._closed
        finally:
            build_release.set()
            if close_task is not None:
                await close_task
            else:
                await orchestrator.close()

    asyncio.run(scenario())


def test_injected_executor_remains_owned_by_caller_after_cancelled_worker_drains() -> None:
    async def wait_for_thread_event(event: ThreadEvent) -> None:
        while not event.is_set():
            await asyncio.sleep(0.005)

    async def scenario() -> None:
        executor = ThreadPoolExecutor(max_workers=1)
        build_started = ThreadEvent()
        build_release = ThreadEvent()
        orchestrator, _, _, _ = make_orchestrator(
            build_started=build_started,
            build_release=build_release,
            cpu_executor=executor,
        )
        accepted = asyncio.create_task(orchestrator.generate(make_request()))
        close_task = None
        try:
            await asyncio.wait_for(wait_for_thread_event(build_started), timeout=2)
            accepted.cancel()
            await asyncio.sleep(0)
            accepted.cancel()
            await asyncio.sleep(0)

            assert not accepted.done()
            assert orchestrator._active_requests == 1
            assert orchestrator._cpu_slots._value == 0

            close_task = asyncio.create_task(orchestrator.close())
            await asyncio.sleep(0)
            assert not close_task.done()
            build_release.set()
            with pytest.raises(asyncio.CancelledError):
                await accepted
            await close_task

            assert orchestrator._active_requests == 0
            assert orchestrator._cpu_slots._value == 1
            assert orchestrator._closed
            assert executor.submit(lambda: "still caller-owned").result(timeout=1) == (
                "still caller-owned"
            )
        finally:
            build_release.set()
            if close_task is not None:
                await close_task
            else:
                await orchestrator.close()
            executor.shutdown(wait=True)

    asyncio.run(scenario())


def test_executor_shutdown_does_not_block_the_event_loop() -> None:
    async def wait_for_thread_event(event: ThreadEvent) -> None:
        while not event.is_set():
            await asyncio.sleep(0.005)

    async def scenario() -> None:
        orchestrator, _, _, _ = make_orchestrator()
        shutdown_started = ThreadEvent()
        shutdown_release = ThreadEvent()
        executor = orchestrator._cpu_executor
        real_shutdown = executor.shutdown

        def delayed_shutdown(*, wait: bool) -> None:
            shutdown_started.set()
            if not shutdown_release.wait(timeout=5):
                raise TimeoutError("synthetic executor-shutdown gate timed out")
            real_shutdown(wait=wait)

        executor.shutdown = delayed_shutdown
        close_task = asyncio.create_task(orchestrator.close())
        try:
            await asyncio.wait_for(
                wait_for_thread_event(shutdown_started),
                timeout=2,
            )
            await asyncio.wait_for(asyncio.sleep(0.01), timeout=0.2)
        finally:
            shutdown_release.set()

        await close_task
        assert orchestrator._closed

    asyncio.run(scenario())


def test_failed_executor_shutdown_is_shared_and_can_be_retried() -> None:
    async def wait_for_thread_event(event: ThreadEvent) -> None:
        while not event.is_set():
            await asyncio.sleep(0.005)

    async def scenario() -> None:
        orchestrator, _, _, _ = make_orchestrator()
        shutdown_started = ThreadEvent()
        shutdown_release = ThreadEvent()
        executor = orchestrator._cpu_executor
        real_shutdown = executor.shutdown
        shutdown_attempts = 0

        def fail_once(*, wait: bool) -> None:
            nonlocal shutdown_attempts
            shutdown_attempts += 1
            if shutdown_attempts == 1:
                shutdown_started.set()
                if not shutdown_release.wait(timeout=5):
                    raise TimeoutError("synthetic executor-shutdown gate timed out")
                raise RuntimeError("synthetic shutdown failure")
            real_shutdown(wait=wait)

        executor.shutdown = fail_once
        first_close = asyncio.create_task(orchestrator.close())
        second_close = None
        try:
            await asyncio.wait_for(
                wait_for_thread_event(shutdown_started),
                timeout=2,
            )
            second_close = asyncio.create_task(orchestrator.close())
            await asyncio.sleep(0)
            assert orchestrator._shutdown_task is not None
            assert not first_close.done()
            assert not second_close.done()
            shutdown_release.set()

            results = await asyncio.gather(
                first_close,
                second_close,
                return_exceptions=True,
            )
            assert all(
                isinstance(result, RuntimeError)
                and str(result) == "synthetic shutdown failure"
                for result in results
            )
            assert shutdown_attempts == 1
            assert orchestrator._closing
            assert not orchestrator._closed
            assert orchestrator._shutdown_task is None

            await orchestrator.close()
            assert shutdown_attempts == 2
            assert orchestrator._closed
        finally:
            shutdown_release.set()
            if not orchestrator._closed:
                await orchestrator.close()

    asyncio.run(scenario())


def test_unexpected_worker_exception_releases_active_tracking() -> None:
    async def scenario() -> None:
        orchestrator, _, _, _ = make_orchestrator(
            input_error=RuntimeError("unexpected synthetic failure")
        )
        try:
            with pytest.raises(RuntimeError, match="unexpected synthetic failure"):
                await orchestrator.generate(make_request())
            assert orchestrator._active_requests == 0
            await orchestrator.close()
            assert orchestrator._closed
        finally:
            await orchestrator.close()

    asyncio.run(scenario())


def test_worker_cancelled_error_releases_capacity_and_allows_close() -> None:
    async def scenario() -> None:
        orchestrator, _, _, _ = make_orchestrator(
            input_error=asyncio.CancelledError("synthetic worker cancellation")
        )
        try:
            with pytest.raises(asyncio.CancelledError) as raised:
                await orchestrator.generate(make_request())

            assert str(raised.value) == "synthetic worker cancellation"
            assert orchestrator._active_requests == 0
            assert orchestrator._cpu_slots._value == 1
            await asyncio.wait_for(orchestrator.close(), timeout=2)
            assert orchestrator._closed
        finally:
            await orchestrator.close()

    asyncio.run(scenario())


def test_concurrent_per_request_search_options_use_isolated_generators() -> None:
    async def scenario() -> None:
        calls: list[str] = []
        factory_options: list[AlternativeSearchOptions] = []
        factory_lock = ThreadLock()
        options_a = AlternativeSearchOptions(
            alternative_limit=1,
            overall_time_budget_seconds=10,
            per_attempt_time_limit_seconds=4,
        )
        options_b = AlternativeSearchOptions(
            alternative_limit=3,
            overall_time_budget_seconds=20,
            per_attempt_time_limit_seconds=7,
        )
        search_result = make_search_result()

        def make_alternative_generator(
            options: AlternativeSearchOptions,
        ) -> FakeAlternativeGenerator:
            with factory_lock:
                factory_options.append(options)
            return FakeAlternativeGenerator(calls, result=search_result)

        orchestrator, _, _, _ = make_orchestrator(
            calls=calls,
            expected_load_count=2,
            dynamic_sessions=True,
            max_concurrent_solver_runs=2,
            alternative_generator_factory=make_alternative_generator,
        )
        original_search_options = orchestrator.options.alternative_search
        original_generator = orchestrator.alternative_generator
        try:
            results = await asyncio.gather(
                orchestrator.generate(
                    make_request(),
                    search_options=options_a,
                ),
                orchestrator.generate(
                    make_request(),
                    search_options=options_b,
                ),
            )

            assert all(
                result.status == GenerationOutcomeStatus.COMPLETED
                for result in results
            )
            assert set(factory_options) == {options_a, options_b}
            assert orchestrator.options.alternative_search == (
                original_search_options
            )
            assert orchestrator.alternative_generator is original_generator
        finally:
            await orchestrator.close()

    asyncio.run(scenario())


def test_falsey_injected_executor_is_used_and_remains_caller_owned() -> None:
    class FalseyExecutor(ThreadPoolExecutor):
        def __bool__(self) -> bool:
            return False

    async def scenario() -> None:
        executor = FalseyExecutor(max_workers=1)
        submitted_work = 0
        real_submit = executor.submit

        def recording_submit(function, *args, **kwargs):
            nonlocal submitted_work
            submitted_work += 1
            return real_submit(function, *args, **kwargs)

        executor.submit = recording_submit
        orchestrator, _, _, _ = make_orchestrator(cpu_executor=executor)
        try:
            assert orchestrator._cpu_executor is executor
            assert not orchestrator._owns_executor

            result = await orchestrator.generate(make_request())
            assert result.status == GenerationOutcomeStatus.COMPLETED
            assert submitted_work == 1

            await orchestrator.close()
            assert orchestrator._closed
            assert executor.submit(lambda: "still caller-owned").result(timeout=1) == (
                "still caller-owned"
            )
        finally:
            await orchestrator.close()
            executor.shutdown(wait=True)

    asyncio.run(scenario())

"""Pure in-memory solver input foundations."""

from app.services.generation.solver.exceptions import SolverInputError
from app.services.generation.solver.input import (
    GenerationSolverInput,
    GenerationSolverInputBuilder,
    SolverInputOptions,
)
from app.services.generation.solver.candidates import (
    CandidateGenerationResult,
    MeetingCandidate,
    MeetingCandidateGenerator,
    MeetingCandidateSet,
    OperatingHours,
)
from app.services.generation.solver.exceptions import (
    SolverCandidateConfigurationError,
    SolverCandidateInfeasibleError,
    SolverFeasibilityError,
)
from app.services.generation.solver.feasibility import (
    CPSATModelContext,
    CPSATFeasibilitySolver,
    FeasibilitySolverResult,
    FeasibilityStatus,
    SelectedMeetingAssignment,
)
from app.services.generation.solver.alternatives import (
    AlternativeSearchAttempt,
    AlternativeSearchOptions,
    AlternativeSearchResult,
    AlternativeSignature,
    AlternativeStopReason,
    CPSATAlternativeGenerator,
    MAX_ALTERNATIVE_LIMIT,
)
from app.services.generation.solver.exceptions import AlternativeSearchError
from app.services.generation.solver.scoring import (
    AlternativeScorer,
    RankedTimetableAlternative,
    ScoredAlternativeResult,
    SoftConstraintScore,
    SoftScoringConfigurationError,
    SUPPORTED_SOFT_KINDS,
    WEIGHT_SCALE,
    normalize_integer_weight,
)

__all__ = [
    "GenerationSolverInput",
    "GenerationSolverInputBuilder",
    "SolverInputOptions",
    "SolverInputError",
    "CandidateGenerationResult",
    "MeetingCandidate",
    "MeetingCandidateGenerator",
    "MeetingCandidateSet",
    "OperatingHours",
    "SolverCandidateConfigurationError",
    "SolverCandidateInfeasibleError",
    "SolverFeasibilityError",
    "CPSATFeasibilitySolver",
    "CPSATModelContext",
    "FeasibilitySolverResult",
    "FeasibilityStatus",
    "SelectedMeetingAssignment",
    "AlternativeSearchAttempt",
    "AlternativeSearchOptions",
    "AlternativeSearchResult",
    "AlternativeSignature",
    "AlternativeStopReason",
    "CPSATAlternativeGenerator",
    "MAX_ALTERNATIVE_LIMIT",
    "AlternativeSearchError",
    "AlternativeScorer",
    "RankedTimetableAlternative",
    "ScoredAlternativeResult",
    "SoftConstraintScore",
    "SoftScoringConfigurationError",
    "SUPPORTED_SOFT_KINDS",
    "WEIGHT_SCALE",
    "normalize_integer_weight",
]

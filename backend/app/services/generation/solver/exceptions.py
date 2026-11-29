"""Exceptions raised while constructing solver input."""


class SolverInputError(ValueError):
    """The generation snapshot cannot be represented safely by the solver."""


class SolverCandidateConfigurationError(ValueError):
    """Required explicit solver policy is missing or ambiguous."""


class SolverCandidateInfeasibleError(ValueError):
    """No hard-constraint-compatible candidate exists for one or more meetings."""


class SolverFeasibilityError(ValueError):
    """The CP-SAT feasibility model is invalid or cannot produce a complete result."""


class AlternativeSearchError(ValueError):
    """Alternative-search options or a complete result are invalid."""


class SoftScoringConfigurationError(ValueError):
    """A soft constraint cannot be interpreted safely."""

    def __init__(
        self,
        *,
        constraint_id: str | None,
        kind: str,
        detail: str,
    ) -> None:
        self.constraint_id = constraint_id
        self.kind = kind
        self.detail = detail
        super().__init__(
            f"Invalid soft constraint {constraint_id or '<unknown>'} "
            f"({kind}): {detail}"
        )

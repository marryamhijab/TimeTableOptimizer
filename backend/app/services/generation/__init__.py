"""Timetable generation services."""

from app.services.generation.loader import (
    GenerationScopeLoader,
    GenerationScopeSnapshot,
)
from app.services.generation.solver import (
    GenerationSolverInput,
    GenerationSolverInputBuilder,
    SolverInputError,
    SolverInputOptions,
)

__all__ = [
    "GenerationScopeLoader",
    "GenerationScopeSnapshot",
    "GenerationSolverInput",
    "GenerationSolverInputBuilder",
    "SolverInputOptions",
    "SolverInputError",
]

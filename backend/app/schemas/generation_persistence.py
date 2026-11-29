"""HTTP request and response schemas for generation alternative persistence."""

from typing import Literal

from pydantic import Field

from app.schemas.generation import GenerationSchema, GenerationScopeRequest


class GenerationRunRequest(GenerationSchema):
    """Request to persist a generated generation result as a run."""

    scope: GenerationScopeRequest
    snapshot_hash: str = Field(min_length=64, max_length=64)
    scope_policy_hash: str = Field(min_length=1)
    meeting_count: int | None = Field(default=None, ge=0)
    candidate_count: int = Field(ge=0)
    alternatives_generated: int = Field(ge=0)
    alternatives: list["GenerationAlternativeResponse"] = Field(
        default_factory=list
    )
    expires_in_seconds: int | None = Field(
        default=None, gt=0, le=86400 * 30, strict=True
    )


class GenerationAlternativeResponse(GenerationSchema):
    """A stored alternative returned from a generation run."""

    alternative_id: str = Field(min_length=64, max_length=64)
    rank: int | None
    total_penalty: int | None
    assignments: list[dict[str, object]]
    breakdown: list[dict[str, object]]


class GenerationRunResponse(GenerationSchema):
    """A persisted generation run with its alternatives."""

    run_id: str
    department_id: str
    academic_term_id: str
    confirmed_snapshot_id: str | None
    snapshot_hash: str
    scope_policy_hash: str
    status: str
    meeting_count: int | None
    candidate_count: int
    alternatives_generated: int
    alternatives: list[GenerationAlternativeResponse]
    created_at: str
    expires_at: str | None


class AlternativeSelectionRequest(GenerationSchema):
    """Request to select a stored alternative from a generation run."""

    alternative_id: str = Field(min_length=64, max_length=64)


class AlternativeSelectionResponse(GenerationSchema):
    """Validated selection of a stored alternative."""

    run_id: str
    alternative_id: str
    status: Literal["selected"]
    snapshot_hash: str
    assignments: list[dict[str, object]]
    validated: bool = True

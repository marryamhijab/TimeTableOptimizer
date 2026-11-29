"""Generated timetable run and alternative persistence documents.

These models store generated alternatives *before* any timetable version is
created.  A timetable and its immutable versions are only created after an
alternative is selected and validated (see OffDayAdjustmentService).  These
documents are therefore pre-version persistence records, not timetable
versions themselves.
"""

from datetime import datetime
from enum import StrEnum

from beanie import PydanticObjectId
from pymongo import ASCENDING, IndexModel
from pydantic import Field

from app.models.base import ActorIdentity, MongoDocument, utc_now


class GenerationAlternativeStatus(StrEnum):
    """Lifecycle state of a stored alternative."""

    STORED = "stored"
    SELECTED = "selected"
    EXPIRED = "expired"


class GenerationRun(MongoDocument):
    """A persisted generation run holding generated alternatives.

    A run is created when generated alternatives are stored.  It captures the
    generation scope, snapshot/provenance hashes, and search metadata.  No
    Timetable or TimetableVersion is created at this stage; those only exist
    after an alternative is selected and validated.
    """

    department_id: PydanticObjectId
    academic_term_id: PydanticObjectId
    confirmed_snapshot_id: PydanticObjectId | None = None
    snapshot_hash: str = Field(min_length=64, max_length=64)
    scope_policy_hash: str = Field(min_length=1)
    status: str = Field(default=GenerationAlternativeStatus.STORED.value, min_length=1)
    meeting_count: int | None = Field(default=None, ge=0)
    candidate_count: int = Field(ge=0)
    alternatives_generated: int = Field(ge=0)
    created_at: datetime = Field(default_factory=utc_now)
    expires_at: datetime | None = None

    class Settings:
        name = "generation_runs"
        indexes = [
            IndexModel(
                [
                    ("department_id", ASCENDING),
                    ("academic_term_id", ASCENDING),
                    ("status", ASCENDING),
                ],
                name="ix_generation_run_department_term_status",
            ),
            IndexModel(
                [("status", ASCENDING)],
                name="ix_generation_run_status",
            ),
            IndexModel(
                [("expires_at", ASCENDING)],
                partialFilterExpression={"expires_at": {"$type": "date"}},
                name="ix_generation_run_expiration",
            ),
        ]


class GenerationAlternative(MongoDocument):
    """One stored timetable alternative from a generation run.

    References a GenerationRun and captures the complete assignment set,
    scoring breakdown, and a deterministic alternative_id bound to the
    snapshot hash and assignments.
    """

    run_id: PydanticObjectId
    alternative_id: str = Field(min_length=64, max_length=64)
    status: str = Field(
        default=GenerationAlternativeStatus.STORED.value, min_length=1
    )
    rank: int | None = Field(default=None, ge=1)
    total_penalty: int | None = Field(default=None, ge=0)
    assignments: list[dict[str, object]] = Field(default_factory=list)
    breakdown: list[dict[str, object]] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utc_now)

    class Settings:
        name = "generation_alternatives"
        indexes = [
            IndexModel(
                [("run_id", ASCENDING), ("alternative_id", ASCENDING)],
                unique=True,
                name="uq_generation_alternative_run_id",
            ),
            IndexModel(
                [("run_id", ASCENDING), ("created_at", ASCENDING)],
                name="ix_generation_alternative_run_created",
            ),
            IndexModel(
                [("status", ASCENDING)],
                name="ix_generation_alternative_status",
            ),
        ]

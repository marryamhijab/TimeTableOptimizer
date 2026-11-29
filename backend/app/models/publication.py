"""Coordinated publication batches and authoritative committed version items."""

from datetime import datetime
from enum import StrEnum

from beanie import PydanticObjectId
from pymongo import ASCENDING, DESCENDING, IndexModel
from pydantic import Field, model_validator

from app.models.base import MongoDocument, utc_now


class PublicationOperationType(StrEnum):
    INITIAL_PUBLICATION = "initial_publication"
    TIMETABLE_PUBLICATION = "timetable_publication"
    MULTI_TIMETABLE_RESOLUTION = "multi_timetable_resolution"
    RESTORATION = "restoration"
    IMPORT = "import"
    MANUAL_SAVE = "manual_save"
    RECOVERY = "recovery"


class PublicationBatchStatus(StrEnum):
    PREPARED = "prepared"
    COMMITTED = "committed"
    ABORTED = "aborted"


class PublicationBatch(MongoDocument):
    operation_type: PublicationOperationType
    status: PublicationBatchStatus = PublicationBatchStatus.PREPARED
    idempotency_key: str = Field(min_length=1)
    created_at: datetime = Field(default_factory=utc_now)
    committed_at: datetime | None = None
    failure_summary: str | None = None

    @model_validator(mode="after")
    def validate_commit_timestamp(self) -> "PublicationBatch":
        if self.status == PublicationBatchStatus.COMMITTED and self.committed_at is None:
            raise ValueError("Committed batches require committed_at.")
        if self.status != PublicationBatchStatus.COMMITTED and self.committed_at is not None:
            raise ValueError("Only committed batches may have committed_at.")
        return self

    class Settings:
        name = "publication_batches"
        indexes = [
            IndexModel(
                [("idempotency_key", ASCENDING)],
                unique=True,
                name="uq_publication_idempotency_key",
            ),
            IndexModel(
                [("status", ASCENDING), ("created_at", ASCENDING)],
                name="ix_publication_batch_recovery",
            ),
            IndexModel(
                [("status", ASCENDING), ("committed_at", DESCENDING)],
                name="ix_publication_committed_history",
            ),
        ]


class PublicationBatchItem(MongoDocument):
    batch_id: PydanticObjectId
    timetable_id: PydanticObjectId
    version_id: PydanticObjectId
    version_number: int = Field(gt=0)
    snapshot_hash: str = Field(min_length=1)
    expected_current_version_id: PydanticObjectId | None

    class Settings:
        name = "publication_batch_items"
        indexes = [
            IndexModel(
                [("batch_id", ASCENDING), ("timetable_id", ASCENDING)],
                unique=True,
                name="uq_publication_batch_timetable",
            ),
            IndexModel(
                [("version_id", ASCENDING)],
                unique=True,
                name="uq_publication_version_id",
            ),
            IndexModel(
                [("timetable_id", ASCENDING), ("version_number", ASCENDING)],
                unique=True,
                name="uq_publication_timetable_version_number",
            ),
            IndexModel(
                [("timetable_id", ASCENDING), ("version_number", DESCENDING)],
                name="ix_publication_timetable_head",
            ),
            IndexModel(
                [("batch_id", ASCENDING), ("version_id", ASCENDING)],
                name="ix_publication_batch_versions",
            ),
        ]

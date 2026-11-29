"""Persistence for generated generation runs and their alternatives.

Generated alternatives are stored *before* any timetable version is created.
A Timetable and its immutable TimetableVersion records only exist after an
alternative is selected and validated (see OffDayAdjustmentService).  This
service owns the pre-version persistence boundary: it stores generation runs,
their alternatives, and validates selections before they can be promoted to
timetable versions.
"""

import hashlib
import json
import logging
from datetime import datetime, timedelta

from beanie import PydanticObjectId
from beanie.exceptions import CollectionWasNotInitialized
from pymongo.errors import DuplicateKeyError, PyMongoError

from app.core.exceptions import GenerationServiceError
from app.database.connection import DatabaseManager
from app.models.base import utc_now
from app.models.generation import (
    GenerationAlternative,
    GenerationAlternativeStatus,
    GenerationRun,
)
from app.models.timetable import GenerationRunStatus
from app.services.generation.orchestrator import GenerationResult
from app.services.generation.solver.alternatives import alternative_identifier
from app.services.generation.solver.feasibility import SelectedMeetingAssignment
from app.services.references import (
    validate_document_references,
)

logger = logging.getLogger(__name__)


def _json_hash(value: object) -> str:
    canonical = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _assignment_to_dict(
    assignment: SelectedMeetingAssignment,
) -> dict[str, object]:
    return {
        "meeting_key": assignment.meeting_key,
        "offering_id": assignment.offering_id,
        "section_id": assignment.section_id,
        "course_id": assignment.course_id,
        "component_code": assignment.component_code,
        "weekly_meeting_index": assignment.weekly_meeting_index,
        "weekday": assignment.weekday,
        "start_minute": assignment.start_minute,
        "end_minute": assignment.end_minute,
        "instructor_id": assignment.instructor_id,
        "room_id": assignment.room_id,
    }


def _breakdown_to_dict(
    item: object,
) -> dict[str, object]:
    return {
        "constraint_id": getattr(item, "constraint_id", None),
        "kind": getattr(item, "kind", None),
        "scope_key": getattr(item, "scope_key", None),
        "raw_penalty": getattr(item, "raw_penalty", None),
        "normalized_weight": getattr(item, "normalized_weight", None),
        "contribution": getattr(item, "contribution", None),
    }


class GenerationAlternativeService:
    """Persist generated runs and alternatives; validate selections."""

    def __init__(self, database_manager: DatabaseManager) -> None:
        self.database_manager = database_manager

    async def persist_alternatives(
        self,
        *,
        scope,
        snapshot_hash: str,
        scope_policy_hash: str,
        meeting_count: int | None,
        candidate_count: int,
        alternatives_generated: int,
        alternatives: list[dict[str, object]],
        expires_in_seconds: int | None = None,
    ) -> GenerationRun:
        expires_at = (
            utc_now() + timedelta(seconds=expires_in_seconds)
            if expires_in_seconds is not None
            else None
        )
        run_id = PydanticObjectId()
        run = GenerationRun(
            id=run_id,
            department_id=scope.department_id,
            academic_term_id=scope.academic_term_id,
            confirmed_snapshot_id=scope.confirmed_snapshot_id,
            snapshot_hash=snapshot_hash,
            scope_policy_hash=scope_policy_hash,
            status=GenerationRunStatus.SUCCEEDED.value,
            meeting_count=meeting_count,
            candidate_count=candidate_count,
            alternatives_generated=alternatives_generated,
            expires_at=expires_at,
        )

        stored_alternatives: list[GenerationAlternative] = []
        for item in alternatives:
            assignments = item.get("assignments")
            if not isinstance(assignments, list):
                raise GenerationServiceError(
                    422,
                    "Every persisted alternative must contain assignments.",
                )
            alternative_id = str(item.get("alternative_id", "")).strip()
            if len(alternative_id) != 64:
                raise GenerationServiceError(
                    422,
                    "Every persisted alternative must have a deterministic 64-character ID.",
                )
            try:
                assignment_objects = tuple(
                    SelectedMeetingAssignment(
                        meeting_key=assignment["meeting_key"],
                        offering_id=assignment["offering_id"],
                        section_id=assignment["section_id"],
                        course_id=assignment["course_id"],
                        component_code=assignment["component_code"],
                        weekly_meeting_index=assignment["weekly_meeting_index"],
                        weekday=assignment["weekday"],
                        start_minute=assignment["start_minute"],
                        end_minute=assignment["end_minute"],
                        instructor_id=assignment["instructor_id"],
                        room_id=assignment["room_id"],
                    )
                    for assignment in assignments
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise GenerationServiceError(
                    422,
                    "Every persisted alternative contains invalid assignments.",
                ) from exc
            if alternative_identifier(
                snapshot_hash,
                assignment_objects,
            ) != alternative_id:
                raise GenerationServiceError(
                    422,
                    "The persisted alternative ID does not match its assignments.",
                )
            rank = item.get("rank")
            total_penalty = item.get("total_penalty")
            breakdown = item.get("breakdown", [])
            if not isinstance(breakdown, list):
                breakdown = []
            stored_alternatives.append(
                GenerationAlternative(
                    id=PydanticObjectId(),
                    run_id=run_id,
                    alternative_id=alternative_id,
                    status=GenerationAlternativeStatus.STORED.value,
                    rank=rank if isinstance(rank, int) else None,
                    total_penalty=(
                        total_penalty
                        if isinstance(total_penalty, int)
                        else None
                    ),
                    assignments=assignments,
                    breakdown=breakdown,
                )
            )

        try:
            async with self.database_manager.client.start_session() as session:
                async with await session.start_transaction():
                    await validate_document_references(run, session=session)
                    await run.insert(session=session)
                    for alternative in stored_alternatives:
                        await validate_document_references(
                            alternative,
                            session=session,
                        )
                        await alternative.insert(session=session)
        except GenerationServiceError:
            raise
        except DuplicateKeyError as exc:
            raise GenerationServiceError(
                409,
                "A generation run with conflicting identifiers already exists.",
            ) from exc
        except (PyMongoError, CollectionWasNotInitialized) as exc:
            logger.error(
                "Generation alternative persistence failed (%s)",
                type(exc).__name__,
            )
            raise GenerationServiceError(
                503,
                "The generation alternatives could not be saved.",
            ) from exc
        return run

    async def persist_generation_result(
        self,
        *,
        result: GenerationResult,
        snapshot_hash: str,
        scope_policy_hash: str,
        meeting_count: int | None,
        candidate_count: int,
        alternatives_generated: int,
        department_id: PydanticObjectId,
        academic_term_id: PydanticObjectId,
        confirmed_snapshot_id: PydanticObjectId | None = None,
        expires_in_seconds: int | None = None,
    ) -> GenerationRun:
        scope = type(
            "PersistScope",
            (),
            {
                "department_id": department_id,
                "academic_term_id": academic_term_id,
                "confirmed_snapshot_id": confirmed_snapshot_id,
            },
        )()
        alternatives: list[dict[str, object]] = []
        if result.search_result is not None and result.search_result.alternatives:
            for index, alternative in enumerate(
                result.search_result.alternatives
            ):
                alt_id = alternative_identifier(
                    snapshot_hash, alternative.assignments
                )
                rank = None
                total_penalty = None
                breakdown: list[dict[str, object]] = []
                if (
                    result.scoring_result is not None
                    and index < len(result.scoring_result.ranked_alternatives)
                ):
                    ranked = result.scoring_result.ranked_alternatives[index]
                    rank = ranked.rank
                    total_penalty = ranked.total_penalty
                    breakdown = [
                        _breakdown_to_dict(item)
                        for item in ranked.breakdown
                    ]
                alternatives.append(
                    {
                        "alternative_id": alt_id,
                        "rank": rank,
                        "total_penalty": total_penalty,
                        "assignments": [
                            _assignment_to_dict(a)
                            for a in alternative.assignments
                        ],
                        "breakdown": breakdown,
                    }
                )
        return await self.persist_alternatives(
            scope=scope,
            snapshot_hash=snapshot_hash,
            scope_policy_hash=scope_policy_hash,
            meeting_count=meeting_count,
            candidate_count=candidate_count,
            alternatives_generated=alternatives_generated,
            alternatives=alternatives,
            expires_in_seconds=expires_in_seconds,
        )

    async def get_run(
        self,
        *,
        run_id: PydanticObjectId,
    ) -> tuple[GenerationRun, list[GenerationAlternative]]:
        try:
            async with self.database_manager.client.start_session() as session:
                async with await session.start_transaction():
                    record = await (
                        GenerationRun.get_pymongo_collection()
                    ).find_one({"_id": run_id}, session=session)
                    if record is None:
                        raise GenerationServiceError(
                            404,
                            "Generation run not found.",
                        )
                    run = GenerationRun.model_validate(record)
                    rows = await (
                        GenerationAlternative.get_pymongo_collection()
                    ).find(
                        {"run_id": run_id},
                        session=session,
                    ).to_list(length=None)
                    alternatives = [
                        GenerationAlternative.model_validate(row)
                        for row in rows
                    ]
                    alternatives.sort(
                        key=lambda item: (
                            item.rank if item.rank is not None else 2**31,
                            item.created_at,
                            item.alternative_id,
                        )
                    )
                    return run, alternatives
        except GenerationServiceError:
            raise
        except (PyMongoError, CollectionWasNotInitialized) as exc:
            logger.error(
                "Generation run retrieval failed (%s)",
                type(exc).__name__,
            )
            raise GenerationServiceError(
                503,
                "The generation run could not be retrieved.",
            ) from exc

    async def select_alternative(
        self,
        *,
        run_id: PydanticObjectId,
        alternative_id: str,
    ) -> dict[str, object]:
        """Validate and select a stored alternative.

        Verifies that the run exists, the alternative belongs to the run, and
        the alternative_id matches the deterministic identifier computed from
        the stored assignments and snapshot hash.  Returns the validated
        selection payload.  Does not create a timetable version; that happens
        only after selection is validated (see OffDayAdjustmentService).
        """
        try:
            async with self.database_manager.client.start_session() as session:
                async with await session.start_transaction():
                    run_record = await (
                        GenerationRun.get_pymongo_collection()
                    ).find_one(
                        {"_id": run_id},
                        session=session,
                    )
                    if run_record is None:
                        raise GenerationServiceError(
                            404,
                            "Generation run not found.",
                        )
                    run = GenerationRun.model_validate(run_record)

                    alt_record = await (
                        GenerationAlternative.get_pymongo_collection()
                    ).find_one(
                        {
                            "run_id": run_id,
                            "alternative_id": alternative_id,
                        },
                        session=session,
                    )
                    if alt_record is None:
                        raise GenerationServiceError(
                            404,
                            "Alternative not found in this generation run.",
                        )
                    alternative = GenerationAlternative.model_validate(alt_record)

                    # Recompute the deterministic alternative_id from the
                    # stored assignments and snapshot hash to verify integrity.
                    assignments = tuple(
                        SelectedMeetingAssignment(
                            meeting_key=item["meeting_key"],
                            offering_id=item["offering_id"],
                            section_id=item["section_id"],
                            course_id=item["course_id"],
                            component_code=item["component_code"],
                            weekly_meeting_index=item["weekly_meeting_index"],
                            weekday=item["weekday"],
                            start_minute=item["start_minute"],
                            end_minute=item["end_minute"],
                            instructor_id=item["instructor_id"],
                            room_id=item["room_id"],
                        )
                        for item in alternative.assignments
                    )
                    expected_id = alternative_identifier(
                        run.snapshot_hash, assignments
                    )
                    if expected_id != alternative_id:
                        raise GenerationServiceError(
                            422,
                            "The alternative ID does not match its stored "
                            "assignments.",
                        )

                    # Mark this alternative as selected and others as not.
                    await (
                        GenerationAlternative.get_pymongo_collection()
                    ).update_many(
                        {"run_id": run_id},
                        {
                            "$set": {
                                "status": GenerationAlternativeStatus.STORED.value,
                            }
                        },
                        session=session,
                    )
                    await (
                        GenerationAlternative.get_pymongo_collection()
                    ).update_one(
                        {"_id": alternative.id},
                        {
                            "$set": {
                                "status": GenerationAlternativeStatus.SELECTED.value,
                            }
                        },
                        session=session,
                    )

        except GenerationServiceError:
            raise
        except (PyMongoError, CollectionWasNotInitialized) as exc:
            logger.error(
                "Alternative selection failed (%s)",
                type(exc).__name__,
            )
            raise GenerationServiceError(
                503,
                "The alternative could not be selected.",
            ) from exc

        return {
            "run_id": str(run_id),
            "alternative_id": alternative_id,
            "status": GenerationAlternativeStatus.SELECTED.value,
            "snapshot_hash": run.snapshot_hash,
            "assignments": alternative.assignments,
            "validated": True,
        }

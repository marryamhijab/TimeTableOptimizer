"""Pure room-allocation scope matching shared by generation code."""

from collections.abc import Sequence
from typing import Literal


AllocationPolicyName = Literal["shared", "department_exclusive"]


def allocation_applies_to_scope(
    *,
    status: str,
    weekdays: Sequence[str],
    allocation_policy: AllocationPolicyName,
    department_id: str,
    allocation_department_id: str | None,
    allowed_department_ids: tuple[str, ...] | None,
    semester_number: int,
    allowed_semester_numbers: tuple[int, ...] | None,
    section_ids: tuple[str, ...],
    allowed_section_ids: tuple[str, ...] | None,
) -> bool:
    """Match the existing GenerationScopeLoader room-allocation semantics."""

    if status != "active":
        return False
    if not weekdays:
        return False
    if (
        allocation_policy == "department_exclusive"
        and allocation_department_id != department_id
    ):
        return False
    if allowed_department_ids is not None:
        if department_id not in allowed_department_ids:
            return False
    elif allocation_department_id is not None:
        if allocation_policy == "department_exclusive":
            if allocation_department_id != department_id:
                return False
        elif allocation_department_id != department_id:
            return False
    if (
        allowed_semester_numbers is not None
        and semester_number not in allowed_semester_numbers
    ):
        return False
    if allowed_section_ids is not None:
        if not set(section_ids).intersection(allowed_section_ids):
            return False
    return True

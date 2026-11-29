"""Canonical scope identifiers used by validation revision records."""

from beanie import PydanticObjectId


def catalog_collection_scope_key(collection_name: str) -> str:
    """Track inserts, updates, and deactivations within a catalog collection."""
    return f"catalog_collection:{collection_name}"


def catalog_entity_scope_key(
    collection_name: str,
    document_id: PydanticObjectId,
) -> str:
    """Guard one catalog entity and its relationship checks."""
    return f"catalog_entity:{collection_name}:{document_id}"


def faculty_availability_default_scope_key() -> str:
    return "faculty_availability_default:institution"


def section_membership_scope_key(
    section_id: PydanticObjectId,
    academic_term_id: PydanticObjectId,
) -> str:
    """Identify active timetable membership for one section in one term."""
    return (
        f"active_timetable_membership:section:{section_id}:"
        f"term:{academic_term_id}"
    )


def timetable_head_scope_key(timetable_id: PydanticObjectId) -> str:
    return f"timetable_head:{timetable_id}"


def room_allocation_scope_key(
    room_id: PydanticObjectId,
    academic_term_id: PydanticObjectId,
) -> str:
    return f"room_allocation:room:{room_id}:term:{academic_term_id}"


def faculty_availability_scope_key(
    faculty_id: PydanticObjectId,
    academic_term_id: PydanticObjectId,
) -> str:
    return f"faculty_availability:faculty:{faculty_id}:term:{academic_term_id}"

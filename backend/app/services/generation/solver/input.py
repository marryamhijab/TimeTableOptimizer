"""Immutable, database-independent solver input derived from a generation snapshot.

This module deliberately does not import Beanie, PyMongo, or FastAPI database
lifecycles.  It converts identifiers to strings and copies only normalized catalog
values needed by the future CP-SAT model.
"""

from dataclasses import dataclass
from datetime import date, datetime
from types import MappingProxyType
from typing import Any, Mapping

from app.services.generation.solver.exceptions import SolverInputError


def _identifier(value: Any) -> str:
    if value is None:
        raise SolverInputError("A required catalog identifier is missing.")
    return str(value)


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


@dataclass(frozen=True, slots=True)
class SolverInputOptions:
    """Backward-compatible construction option; never by itself permits policy fallback."""

    # This field is intentionally not sufficient evidence of institutional policy.
    # The catalog currently has no explicit student-count-fallback policy.
    allow_section_student_count_fallback: bool = False


@dataclass(frozen=True, slots=True)
class ScopeRevisionInput:
    scope_key: str
    revision: int
    fencing_token: int
    lock_owner: str | None
    lock_expires_at: datetime | None
    pending_operation_id: str | None


@dataclass(frozen=True, slots=True)
class SectionInput:
    section_id: str
    program_id: str
    academic_term_id: str
    semester_number: int
    section_code: str
    is_active: bool
    student_count: int | None


@dataclass(frozen=True, slots=True)
class FacultyInput:
    faculty_id: str
    employee_code: str
    department_id: str | None
    eligible_course_ids: tuple[str, ...] | None
    is_active: bool


@dataclass(frozen=True, slots=True)
class RoomInput:
    room_id: str
    room_code: str
    room_type: str
    capacity: int | None
    default_allocation_policy: str
    department_id: str | None
    is_active: bool
    features: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RoomAllocationInput:
    allocation_id: str
    room_id: str
    academic_term_id: str
    allocation_key: str
    scope_key: str
    allocation_policy: str
    weekdays: tuple[str, ...]
    start_minute: int
    end_minute: int
    status: str
    department_id: str | None
    allowed_department_ids: tuple[str, ...] | None
    allowed_semester_numbers: tuple[int, ...] | None
    allowed_section_ids: tuple[str, ...] | None
    effective_start_date: date | None
    effective_end_date: date | None

    def applies_to_scope(
        self,
        *,
        academic_term_id: str,
        department_id: str,
        semester_number: int,
        section_ids: tuple[str, ...],
        term_start_date: date,
        term_end_date: date,
    ) -> bool:
        from app.services.generation.allocation_scope import (
            allocation_applies_to_scope,
        )

        if self.academic_term_id != academic_term_id:
            return False
        if not allocation_applies_to_scope(
            status=self.status,
            weekdays=self.weekdays,
            allocation_policy=self.allocation_policy,
            department_id=department_id,
            allocation_department_id=self.department_id,
            allowed_department_ids=self.allowed_department_ids,
            semester_number=semester_number,
            allowed_semester_numbers=self.allowed_semester_numbers,
            section_ids=section_ids,
            allowed_section_ids=self.allowed_section_ids,
        ):
            return False
        if self.effective_start_date is not None:
            if self.effective_start_date > term_end_date:
                return False
        if self.effective_end_date is not None:
            if self.effective_end_date < term_start_date:
                return False
        return True


@dataclass(frozen=True, slots=True)
class FacultyAvailabilityInput:
    availability_id: str
    faculty_id: str
    academic_term_id: str
    availability_type: str
    weekdays: tuple[str, ...]
    start_minute: int
    end_minute: int
    status: str
    effective_start_date: date | None
    effective_end_date: date | None


@dataclass(frozen=True, slots=True)
class SchedulingConstraintInput:
    constraint_id: str
    constraint_code: str
    scope_type: str
    scope_key: str
    scope_id: str | None
    kind: str
    strength: str
    parameters: Mapping[str, object]
    weight: float | None
    effective_term_id: str | None
    faculty_availability_default: str | None
    status: str


@dataclass(frozen=True, slots=True)
class RoomRequirementsInput:
    allowed_room_types: tuple[str, ...]
    required_room_type: str | None
    required_features: tuple[str, ...]
    expected_enrollment: int | None
    enrollment_source: str


@dataclass(frozen=True, slots=True)
class ClassMeetingInput:
    """One concrete weekly meeting produced from an actual course offering."""

    meeting_key: str
    offering_id: str
    section_id: str
    course_id: str
    offering_component_code: str
    requirement_component_code: str
    requirement_index: int
    weekly_meeting_index: int
    required_duration_minutes: int
    eligible_instructor_ids: tuple[str, ...]
    instructor_assignment_semantics: str
    room_requirements: RoomRequirementsInput
    semester_number: int | None = None
    allowed_room_ids: tuple[str, ...] | None = None
    fixed_weekday: str | None = None
    fixed_start_minute: int | None = None
    fixed_end_minute: int | None = None
    fixed_room_id: str | None = None


@dataclass(frozen=True, slots=True)
class GenerationSolverInput:
    department_id: str
    academic_term_id: str
    academic_term_timezone: str
    academic_term_start_date: date
    academic_term_end_date: date
    semester_number: int
    sections: tuple[SectionInput, ...]
    meetings: tuple[ClassMeetingInput, ...]
    faculty: tuple[FacultyInput, ...]
    rooms: tuple[RoomInput, ...]
    room_allocations: tuple[RoomAllocationInput, ...]
    faculty_availability: tuple[FacultyAvailabilityInput, ...]
    scheduling_constraints: tuple[SchedulingConstraintInput, ...]
    faculty_availability_default: str | None
    policy_snapshot: Mapping[str, object]
    scope_revisions: tuple[ScopeRevisionInput, ...]
    snapshot_hash: str
    semester_numbers: tuple[int, ...] = ()
    confirmed_working_weekdays: tuple[str, ...] | None = None

    def explicit_allocations_for_room(self, room_id: str) -> tuple[RoomAllocationInput, ...]:
        """Return only allocations present in the snapshot; never synthesize unrestricted access."""

        return tuple(
            allocation
            for allocation in self.room_allocations
            if allocation.room_id == room_id
        )


class GenerationSolverInputBuilder:
    """Convert a GenerationScopeSnapshot into pure immutable solver input."""

    INSTRUCTOR_ASSIGNMENT_UNRESOLVED = "unresolved_offering_instructor_assignment"

    def build(
        self,
        snapshot: Any,
        *,
        options: SolverInputOptions | None = None,
    ) -> GenerationSolverInput:
        # Retain the parameter for API compatibility.  No caller boolean,
        # including the legacy fallback option, proves institutional policy.
        _ = options

        department_id = _identifier(snapshot.department.id)
        term = snapshot.academic_term
        academic_term_id = _identifier(term.id)

        sections = tuple(
            SectionInput(
                section_id=_identifier(section.id),
                program_id=_identifier(section.program_id),
                academic_term_id=_identifier(section.academic_term_id),
                semester_number=section.semester_number,
                section_code=section.section_code,
                is_active=section.is_active,
                student_count=section.student_count,
            )
            for section in snapshot.sections
        )
        sections_by_id = {section.section_id: section for section in sections}

        faculty = tuple(
            FacultyInput(
                faculty_id=_identifier(item.id),
                employee_code=item.employee_code,
                department_id=(
                    _identifier(item.department_id)
                    if item.department_id is not None
                    else None
                ),
                eligible_course_ids=(
                    tuple(_identifier(course_id) for course_id in item.eligible_course_ids)
                    if item.eligible_course_ids is not None
                    else None
                ),
                is_active=item.is_active,
            )
            for item in snapshot.faculty
        )

        rooms = tuple(
            RoomInput(
                room_id=_identifier(item.id),
                room_code=item.room_code,
                room_type=item.room_type.value,
                capacity=item.capacity,
                default_allocation_policy=item.default_allocation_policy.value,
                department_id=(
                    _identifier(item.department_id)
                    if item.department_id is not None
                    else None
                ),
                is_active=item.is_active,
                features=tuple(item.features),
            )
            for item in snapshot.rooms
        )

        room_allocations = tuple(
            RoomAllocationInput(
                allocation_id=_identifier(item.id),
                room_id=_identifier(item.room_id),
                academic_term_id=_identifier(item.academic_term_id),
                allocation_key=item.allocation_key,
                scope_key=item.scope_key,
                allocation_policy=item.allocation_policy.value,
                weekdays=tuple(day.value for day in item.weekdays),
                start_minute=item.start_minute,
                end_minute=item.end_minute,
                status=item.status.value,
                department_id=(
                    _identifier(item.department_id)
                    if item.department_id is not None
                    else None
                ),
                allowed_department_ids=(
                    tuple(
                        _identifier(department_id)
                        for department_id in item.allowed_department_ids
                    )
                    if item.allowed_department_ids is not None
                    else None
                ),
                allowed_semester_numbers=(
                    tuple(item.allowed_semester_numbers)
                    if item.allowed_semester_numbers is not None
                    else None
                ),
                allowed_section_ids=(
                    tuple(
                        _identifier(section_id)
                        for section_id in item.allowed_section_ids
                    )
                    if item.allowed_section_ids is not None
                    else None
                ),
                effective_start_date=item.effective_start_date,
                effective_end_date=item.effective_end_date,
            )
            for item in snapshot.room_allocations
        )

        faculty_availability = tuple(
            FacultyAvailabilityInput(
                availability_id=_identifier(item.id),
                faculty_id=_identifier(item.faculty_id),
                academic_term_id=_identifier(item.academic_term_id),
                availability_type=item.availability_type.value,
                weekdays=tuple(day.value for day in item.weekdays),
                start_minute=item.start_minute,
                end_minute=item.end_minute,
                status=item.status.value,
                effective_start_date=item.effective_start_date,
                effective_end_date=item.effective_end_date,
            )
            for item in snapshot.faculty_availability
        )

        scheduling_constraints = tuple(
            SchedulingConstraintInput(
                constraint_id=_identifier(item.id),
                constraint_code=item.constraint_code,
                scope_type=item.scope_type.value,
                scope_key=item.scope_key,
                scope_id=_identifier(item.scope_id) if item.scope_id is not None else None,
                kind=item.kind,
                strength=item.strength,
                parameters=_freeze(item.parameters),
                weight=item.weight,
                effective_term_id=(
                    _identifier(item.effective_term_id)
                    if item.effective_term_id is not None
                    else None
                ),
                faculty_availability_default=(
                    item.faculty_availability_default.value
                    if item.faculty_availability_default is not None
                    else None
                ),
                status=item.status.value,
            )
            for item in snapshot.scheduling_constraints
        )

        meetings: list[ClassMeetingInput] = []
        if snapshot.confirmed_rows:
            meetings.extend(
                self._build_confirmed_meetings(
                    snapshot,
                    sections_by_id=sections_by_id,
                    faculty_ids={item.faculty_id for item in faculty},
                )
            )
        else:
            for offering in snapshot.course_offerings:
                offering_id = _identifier(offering.id)
                section_id = _identifier(offering.section_id)
                section = sections_by_id.get(section_id)
                if section is None:
                    raise SolverInputError(
                        f"Course offering {offering_id} references a section outside the snapshot."
                    )

                for requirement_index, requirement in enumerate(
                    offering.meeting_requirements
                ):
                    if requirement.required_room_type is not None:
                        allowed_room_types = (requirement.required_room_type.value,)
                    else:
                        allowed_room_types = tuple(
                            room_type.value for room_type in offering.allowed_room_types
                        )

                    if offering.expected_enrollment is not None:
                        expected_enrollment = offering.expected_enrollment
                        enrollment_source = "offering.expected_enrollment"
                    else:
                        raise SolverInputError(
                            "The offering has no expected_enrollment and the existing "
                            "catalog provides no explicit institutional policy permitting "
                            f"section student_count fallback (section {section_id})."
                        )

                    required_features = tuple(
                        dict.fromkeys(
                            tuple(requirement.required_features)
                            + tuple(offering.required_features)
                        )
                    )
                    for meeting_index in range(1, requirement.weekly_meetings + 1):
                        meetings.append(
                            ClassMeetingInput(
                                meeting_key=(
                                    f"{offering_id}:"
                                    f"{requirement_index + 1}:"
                                    f"{meeting_index}"
                                ),
                                offering_id=offering_id,
                                section_id=section_id,
                                course_id=_identifier(offering.course_id),
                                offering_component_code=offering.component_code,
                                requirement_component_code=requirement.component_code,
                                requirement_index=requirement_index,
                                weekly_meeting_index=meeting_index,
                                required_duration_minutes=requirement.duration_minutes,
                                eligible_instructor_ids=tuple(
                                    _identifier(instructor_id)
                                    for instructor_id in offering.instructor_ids
                                ),
                                instructor_assignment_semantics=(
                                    self.INSTRUCTOR_ASSIGNMENT_UNRESOLVED
                                ),
                                room_requirements=RoomRequirementsInput(
                                    allowed_room_types=allowed_room_types,
                                    required_room_type=(
                                        requirement.required_room_type.value
                                        if requirement.required_room_type is not None
                                        else None
                                    ),
                                    required_features=required_features,
                                    expected_enrollment=expected_enrollment,
                                    enrollment_source=enrollment_source,
                                ),
                                semester_number=section.semester_number,
                            )
                        )

        if not meetings:
            raise SolverInputError(
                "The generation scope contains no class meetings."
            )

        policy_snapshot = _freeze(snapshot.policy_snapshot)
        faculty_availability_default = policy_snapshot.get(
            "faculty_availability_default"
        )
        if faculty_availability_default is not None and not isinstance(
            faculty_availability_default, str
        ):
            faculty_availability_default = None

        revisions = tuple(
            ScopeRevisionInput(
                scope_key=item.scope_key,
                revision=item.revision,
                fencing_token=item.fencing_token,
                lock_owner=item.lock_owner,
                lock_expires_at=item.lock_expires_at,
                pending_operation_id=item.pending_operation_id,
            )
            for item in snapshot.scope_revisions
        )

        semester_numbers = tuple(
            sorted(
                set(snapshot.semester_numbers)
                or {section.semester_number for section in sections}
            )
        )
        return GenerationSolverInput(
            department_id=department_id,
            academic_term_id=academic_term_id,
            academic_term_timezone=term.timezone,
            academic_term_start_date=term.start_date,
            academic_term_end_date=term.end_date,
            semester_number=snapshot.semester_number,
            sections=sections,
            meetings=tuple(meetings),
            faculty=faculty,
            rooms=rooms,
            room_allocations=room_allocations,
            faculty_availability=faculty_availability,
            scheduling_constraints=scheduling_constraints,
            faculty_availability_default=faculty_availability_default,
            policy_snapshot=policy_snapshot,
            scope_revisions=revisions,
            snapshot_hash=snapshot.snapshot_hash,
            semester_numbers=semester_numbers,
            confirmed_working_weekdays=(
                tuple(day.value for day in snapshot.confirmed_working_weekdays)
                if snapshot.confirmed_snapshot_id is not None
                else None
            ),
        )

    def _build_confirmed_meetings(
        self,
        snapshot: Any,
        *,
        sections_by_id: Mapping[str, SectionInput],
        faculty_ids: set[str],
    ) -> list[ClassMeetingInput]:
        offerings_by_id = {
            _identifier(offering.id): offering
            for offering in snapshot.course_offerings
        }
        meetings: list[ClassMeetingInput] = []
        rows = sorted(snapshot.confirmed_rows, key=lambda row: str(row.row_id))
        for row in rows:
            section_id = _identifier(row.section_id)
            course_id = _identifier(row.course_id)
            section = sections_by_id.get(section_id)
            if (
                section is None
                or row.semester_number != section.semester_number
                or row.program_id is None
                or _identifier(row.program_id) != section.program_id
            ):
                raise SolverInputError(
                    f"Confirmed allocation row {row.row_id} does not match its section and semester."
                )
            eligible_instructors = tuple(
                _identifier(instructor_id) for instructor_id in row.teacher_ids
            )
            if not eligible_instructors or not set(eligible_instructors).issubset(
                faculty_ids
            ):
                raise SolverInputError(
                    f"Confirmed allocation row {row.row_id} has no loaded active instructor mapping."
                )

            if row.course_offering_id is not None:
                offering = offerings_by_id.get(_identifier(row.course_offering_id))
                candidates = [offering] if offering is not None else []
            else:
                component_code = (row.component_code or "").upper()
                candidates = [
                    item
                    for item in snapshot.course_offerings
                    if _identifier(item.section_id) == section_id
                    and _identifier(item.course_id) == course_id
                    and (
                        item.component_code == component_code
                        or any(
                            requirement.component_code == component_code
                            for requirement in item.meeting_requirements
                        )
                    )
                ]
            candidates = [
                offering
                for offering in candidates
                if offering is not None
                and _identifier(offering.section_id) == section_id
                and _identifier(offering.course_id) == course_id
            ]
            if len(candidates) != 1:
                raise SolverInputError(
                    f"Confirmed allocation row {row.row_id} does not map to exactly one course offering."
                )
            offering = candidates[0]
            component_code = (row.component_code or "").upper()
            matching_requirements = [
                (index, requirement)
                for index, requirement in enumerate(offering.meeting_requirements)
                if requirement.component_code == component_code
            ]
            if not matching_requirements and len(offering.meeting_requirements) == 1:
                matching_requirements = [(0, offering.meeting_requirements[0])]
            if len(matching_requirements) != 1:
                raise SolverInputError(
                    f"Confirmed allocation row {row.row_id} does not identify one catalog meeting component."
                )
            requirement_index, requirement = matching_requirements[0]
            weekly_meetings = row.weekly_meetings or requirement.weekly_meetings
            duration_minutes = row.duration_minutes or requirement.duration_minutes
            if weekly_meetings is None or duration_minutes is None:
                raise SolverInputError(
                    f"Confirmed allocation row {row.row_id} is missing meeting count or duration."
                )
            if (
                weekly_meetings > 1
                and row.fixed_start_minute is not None
            ):
                raise SolverInputError(
                    f"Confirmed allocation row {row.row_id} fixes one time for multiple weekly meetings; split the meeting pins before generation."
                )

            enrollment = row.enrollment
            enrollment_source = "confirmed_allocation.enrollment"
            if enrollment is None:
                enrollment = offering.expected_enrollment
                enrollment_source = "offering.expected_enrollment"
            if enrollment is None:
                raise SolverInputError(
                    f"Confirmed allocation row {row.row_id} and its course offering have no expected enrollment."
                )

            component_type = (
                row.component_type.value.lower()
                if row.component_type is not None
                else None
            )
            if component_type in {None, "other"}:
                component_type = (
                    (row.class_type or "").strip().casefold()
                    or component_type
                )
            if component_type in {"lab", "laboratory", "practical"}:
                component_type = "lab"
            elif component_type in {"theory", "lecture", "classroom"}:
                component_type = "theory"
            row_room_requirements = row.room_requirements
            row_allowed_types = tuple(
                room_type.value
                for room_type in row_room_requirements.allowed_room_types
            )
            if component_type == "lab":
                allowed_room_types = ("laboratory",)
                required_room_type = "laboratory"
                if row_allowed_types and "laboratory" not in row_allowed_types:
                    raise SolverInputError(
                        f"Confirmed lab row {row.row_id} has conflicting allowed room types."
                    )
            elif component_type == "theory":
                allowed_room_types = ("classroom", "hall")
                required_room_type = None
                if row_allowed_types:
                    allowed_room_types = tuple(
                        room_type
                        for room_type in allowed_room_types
                        if room_type in row_allowed_types
                    )
                    if not allowed_room_types:
                        raise SolverInputError(
                            f"Confirmed theory row {row.row_id} has no classroom or hall in its allowed room types."
                        )
                requested_type = row_room_requirements.required_room_type
                if (
                    requested_type is not None
                    and requested_type.value not in allowed_room_types
                ):
                    raise SolverInputError(
                        f"Confirmed theory row {row.row_id} requires a non-classroom room type."
                    )
                if requested_type is not None:
                    allowed_room_types = (requested_type.value,)
                    required_room_type = requested_type.value
            elif row_room_requirements.required_room_type is not None:
                allowed_room_types = (
                    row_room_requirements.required_room_type.value,
                )
                required_room_type = (
                    row_room_requirements.required_room_type.value
                )
            elif row_allowed_types:
                allowed_room_types = row_allowed_types
                required_room_type = None
            elif requirement.required_room_type is not None:
                allowed_room_types = (requirement.required_room_type.value,)
                required_room_type = requirement.required_room_type.value
            else:
                allowed_room_types = tuple(
                    room_type.value for room_type in offering.allowed_room_types
                )
                required_room_type = None

            if component_type == "lab" and (
                row_room_requirements.required_room_type is not None
                and row_room_requirements.required_room_type.value != "laboratory"
            ):
                raise SolverInputError(
                    f"Confirmed lab row {row.row_id} has conflicting room requirements."
                )
            features = tuple(
                dict.fromkeys(
                    tuple(requirement.required_features)
                    + tuple(offering.required_features)
                    + tuple(row_room_requirements.required_features)
                )
            )
            minimum_capacity = row_room_requirements.minimum_capacity
            if minimum_capacity is not None:
                enrollment = max(enrollment, minimum_capacity)

            specific_room_id = (
                _identifier(row.specific_room_id)
                if row.specific_room_id is not None
                else None
            )
            general_room_ids = tuple(
                _identifier(room_id) for room_id in row.general_room_ids
            )
            allowed_room_ids = (
                (specific_room_id,)
                if specific_room_id is not None
                else general_room_ids or None
            )
            fixed_weekday = (
                row.fixed_weekday.value.lower()
                if row.fixed_weekday is not None
                else None
            )

            for meeting_index in range(1, weekly_meetings + 1):
                meetings.append(
                    ClassMeetingInput(
                        meeting_key=f"{row.row_id}:{meeting_index}",
                        offering_id=_identifier(offering.id),
                        section_id=section_id,
                        course_id=course_id,
                        offering_component_code=offering.component_code,
                        requirement_component_code=(
                            component_code or requirement.component_code
                        ),
                        requirement_index=requirement_index,
                        weekly_meeting_index=meeting_index,
                        required_duration_minutes=duration_minutes,
                        eligible_instructor_ids=eligible_instructors,
                        instructor_assignment_semantics="eligible_choices",
                        room_requirements=RoomRequirementsInput(
                            allowed_room_types=allowed_room_types,
                            required_room_type=required_room_type,
                            required_features=features,
                            expected_enrollment=enrollment,
                            enrollment_source=enrollment_source,
                        ),
                        semester_number=section.semester_number,
                        allowed_room_ids=allowed_room_ids,
                        fixed_weekday=fixed_weekday,
                        fixed_start_minute=row.fixed_start_minute,
                        fixed_end_minute=row.fixed_end_minute,
                        fixed_room_id=specific_room_id,
                    )
                )
        return meetings

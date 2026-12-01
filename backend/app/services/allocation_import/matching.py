"""Pure matching of parsed department and hall allocation source records."""

from collections import defaultdict
from dataclasses import dataclass
from typing import Iterable, Sequence

from app.models.imports import (
    AllocationMatchMethod,
    AllocationMatchStatus,
    AllocationIssueSeverity,
    AllocationValidationIssue,
)
from app.services.allocation_import.parser import (
    AllocationWorkbookParser,
    ParsedAllocationRow,
)


@dataclass(frozen=True)
class MatchedAllocationSubject:
    """A department source subject and its resolved or unresolved hall data."""

    department_rows: tuple[ParsedAllocationRow, ...]
    hall_rows: tuple[ParsedAllocationRow, ...]
    status: AllocationMatchStatus
    matching_method: AllocationMatchMethod | None
    assigned_hall_label: str | None
    validation_warnings: tuple[AllocationValidationIssue, ...]
    validation_errors: tuple[AllocationValidationIssue, ...]


@dataclass(frozen=True)
class UnmatchedHallAllocationRecord:
    """A hall source record retained because it was not safely matched."""

    hall_rows: tuple[ParsedAllocationRow, ...]
    validation_warnings: tuple[AllocationValidationIssue, ...]
    validation_errors: tuple[AllocationValidationIssue, ...]


@dataclass(frozen=True)
class AllocationMatchingResult:
    department_subjects: tuple[MatchedAllocationSubject, ...]
    unmatched_hall_records: tuple[UnmatchedHallAllocationRecord, ...]


@dataclass(frozen=True)
class _SourceSubject:
    rows: tuple[ParsedAllocationRow, ...]
    normalized_course_code: str | None
    normalized_subject_name: str | None


def match_allocation_sources(
    department_rows: Sequence[ParsedAllocationRow],
    hall_rows: Sequence[ParsedAllocationRow],
) -> AllocationMatchingResult:
    """Match logical source records without modifying their parsed values.

    Component rows produced from one workbook source row are grouped by their
    shared source_record_id so theory/lab splitting does not appear as a
    duplicate subject.
    """
    departments = _group_source_rows(department_rows)
    halls = _group_source_rows(hall_rows)
    department_errors: list[list[AllocationValidationIssue]] = [
        [] for _ in departments
    ]
    hall_errors: list[list[AllocationValidationIssue]] = [[] for _ in halls]
    department_candidates: list[set[int]] = [
        set() for _ in departments
    ]
    fallback_hall_owners: dict[int, set[int]] = defaultdict(set)
    proposals: dict[int, tuple[int, AllocationMatchMethod]] = {}
    department_warnings: list[list[AllocationValidationIssue]] = [
        [] for _ in departments
    ]

    _mark_duplicate_codes(
        departments,
        department_errors,
        source_name="department",
    )
    _mark_duplicate_codes(halls, hall_errors, source_name="hall")
    _mark_missing_identifiers(departments, department_errors, "department")
    _mark_missing_identifiers(halls, hall_errors, "hall")

    for department_index, department in enumerate(departments):
        if department_errors[department_index]:
            continue

        code_matches = [
            hall_index
            for hall_index, hall in enumerate(halls)
            if department.normalized_course_code is not None
            and hall.normalized_course_code
            == department.normalized_course_code
        ]
        if code_matches:
            department_candidates[department_index].update(code_matches)
            if len(code_matches) != 1:
                department_errors[department_index].append(
                    _issue(
                        "multiple_hall_matches",
                        "More than one Hall Allocation record has this normalized Course Code.",
                        "course_code",
                    )
                )
                continue
            hall_index = code_matches[0]
            if hall_errors[hall_index]:
                department_errors[department_index].append(
                    _issue(
                        "hall_course_code_not_unique",
                        "The matching Hall Allocation Course Code is duplicated or invalid.",
                        "course_code",
                    )
                )
                continue
            proposals[department_index] = (
                hall_index,
                AllocationMatchMethod.COURSE_CODE,
            )
            continue

        same_name_halls = [
            hall_index
            for hall_index, hall in enumerate(halls)
            if department.normalized_subject_name is not None
            and hall.normalized_subject_name
            == department.normalized_subject_name
        ]
        conflicting_codes = [
            hall_index
            for hall_index in same_name_halls
            if department.normalized_course_code is not None
            and halls[hall_index].normalized_course_code is not None
            and department.normalized_course_code
            != halls[hall_index].normalized_course_code
        ]
        if conflicting_codes:
            department_candidates[department_index].update(conflicting_codes)
            for hall_index in conflicting_codes:
                department_errors[department_index].append(
                    _issue(
                        "course_code_conflict",
                        (
                            "Course Codes conflict for the same normalized Subject Name: "
                            f"department '{_original_code(department)}' and "
                            f"hall '{_original_code(halls[hall_index])}'. "
                            "Subject Name fallback is not allowed."
                        ),
                        "course_code",
                    )
                )
            continue

        fallback_matches = [
            hall_index
            for hall_index in same_name_halls
            if department.normalized_subject_name is not None
            and (
                department.normalized_course_code is None
                or halls[hall_index].normalized_course_code is None
            )
        ]
        if not fallback_matches:
            department_warnings[department_index].append(
                _issue(
                    "hall_record_unmatched",
                    "No Hall Allocation record matched this department subject; assign a hall or room before confirmation.",
                    "room_label",
                    AllocationIssueSeverity.WARNING,
                )
            )
            continue

        department_candidates[department_index].update(fallback_matches)
        for hall_index in fallback_matches:
            fallback_hall_owners[hall_index].add(department_index)

        normalized_name = department.normalized_subject_name
        same_name_department_count = sum(
            item.normalized_subject_name == normalized_name
            for item in departments
        )
        same_name_hall_count = sum(
            item.normalized_subject_name == normalized_name
            for item in halls
        )
        if same_name_department_count > 1:
            department_errors[department_index].append(
                _issue(
                    "duplicate_department_subject_name",
                    "Subject Name fallback is ambiguous because the Department Allocation contains duplicate normalized Subject Names.",
                    "course_name",
                )
            )
        if same_name_hall_count > 1:
            department_errors[department_index].append(
                _issue(
                    "duplicate_hall_subject_name",
                    "Subject Name fallback is ambiguous because the Hall Allocation contains duplicate normalized Subject Names.",
                    "course_name",
                )
            )
            for hall_index in same_name_halls:
                hall_errors[hall_index].append(
                    _issue(
                        "duplicate_hall_subject_name",
                        "Duplicate normalized Subject Name in Hall Allocation records used for fallback matching.",
                        "course_name",
                    )
                )
        if len(fallback_matches) > 1:
            department_errors[department_index].append(
                _issue(
                    "multiple_hall_matches",
                    "More than one Hall Allocation record could match this Subject Name.",
                    "course_name",
                )
            )
            for hall_index in fallback_matches:
                hall_errors[hall_index].append(
                    _issue(
                        "multiple_hall_matches",
                        "This Hall Allocation record is one of multiple possible Subject Name matches.",
                        "course_name",
                    )
                )
        if (
            same_name_department_count > 1
            or same_name_hall_count > 1
            or len(fallback_matches) > 1
        ):
            continue

        hall_index = fallback_matches[0]
        if hall_errors[hall_index]:
            department_errors[department_index].append(
                _issue(
                    "hall_subject_not_unique",
                    "The matching Hall Allocation record is duplicated or invalid.",
                    "course_name",
                )
            )
            continue
        proposals[department_index] = (
            hall_index,
            AllocationMatchMethod.SUBJECT_NAME,
        )

    for hall_index, department_indexes in fallback_hall_owners.items():
        if len(department_indexes) <= 1:
            continue
        hall_errors[hall_index].append(
            _issue(
                "multiple_department_matches",
                "More than one department subject could map to this Hall Allocation record.",
                "course_name",
            )
        )
        for department_index in department_indexes:
            department_errors[department_index].append(
                _issue(
                    "multiple_department_matches",
                    "More than one department subject could map to the same Hall Allocation record.",
                    "course_name",
                )
            )

    matched_halls: set[int] = set()
    subjects: list[MatchedAllocationSubject] = []
    for department_index, department in enumerate(departments):
        hall_index: int | None = None
        method: AllocationMatchMethod | None = None
        assigned_hall_label: str | None = None
        proposal = proposals.get(department_index)
        if proposal is not None:
            proposed_hall_index, proposed_method = proposal
            if (
                not department_errors[department_index]
                and not hall_errors[proposed_hall_index]
            ):
                hall_index = proposed_hall_index
                method = proposed_method
                assigned_hall_label, room_error = _hall_label(
                    halls[hall_index]
                )
                if room_error is not None:
                    department_errors[department_index].append(room_error)
                    hall_errors[hall_index].append(room_error)
                    hall_index = None
                    method = None
                    assigned_hall_label = None
                else:
                    matched_halls.add(hall_index)

        related_hall_indexes = department_candidates[department_index]
        if hall_index is not None:
            related_hall_indexes = {hall_index}
        related_hall_rows = tuple(
            row
            for related_index in sorted(related_hall_indexes)
            for row in halls[related_index].rows
        )
        source_issues = _collect_issues(
            department.rows,
            (
                row
                for related_index in sorted(related_hall_indexes)
                for row in halls[related_index].rows
            ),
        )
        errors = _unique_issues(
            [
                *source_issues,
                *department_errors[department_index],
            ],
            severity=AllocationIssueSeverity.ERROR,
        )
        warnings = _unique_issues(
            [
                *source_issues,
                *department_warnings[department_index],
            ],
            severity=AllocationIssueSeverity.WARNING,
        )

        if errors:
            status = AllocationMatchStatus.MATCH_ERROR
            method = None
            assigned_hall_label = None
        elif method == AllocationMatchMethod.COURSE_CODE:
            status = AllocationMatchStatus.MATCHED_BY_COURSE_CODE
        elif method == AllocationMatchMethod.SUBJECT_NAME:
            status = AllocationMatchStatus.MATCHED_BY_SUBJECT_NAME
            warnings = _unique_issues(
                [
                    *warnings,
                    _issue(
                        "subject_name_fallback",
                        "Matched by normalized Subject Name because a Course Code was missing.",
                        "course_name",
                        AllocationIssueSeverity.WARNING,
                    ),
                ],
                severity=AllocationIssueSeverity.WARNING,
            )
        else:
            status = AllocationMatchStatus.UNASSIGNED

        subjects.append(
            MatchedAllocationSubject(
                department_rows=department.rows,
                hall_rows=related_hall_rows,
                status=status,
                matching_method=method,
                assigned_hall_label=assigned_hall_label,
                validation_warnings=warnings,
                validation_errors=errors,
            )
        )

    unmatched_halls = []
    for hall_index, hall in enumerate(halls):
        if hall_index in matched_halls:
            continue
        errors = _unique_issues(
            [
                *_collect_issues(hall.rows),
                *hall_errors[hall_index],
            ],
            severity=AllocationIssueSeverity.ERROR,
        )
        if not errors:
            errors = (
                _issue(
                    "hall_record_unmatched",
                    "This Hall Allocation record did not match a department subject.",
                    "course_code",
                    AllocationIssueSeverity.ERROR,
                ),
            )
        unmatched_halls.append(
            UnmatchedHallAllocationRecord(
                hall_rows=hall.rows,
                validation_warnings=_unique_issues(
                    _collect_issues(hall.rows),
                    severity=AllocationIssueSeverity.WARNING,
                ),
                validation_errors=errors,
            )
        )

    return AllocationMatchingResult(
        department_subjects=tuple(subjects),
        unmatched_hall_records=tuple(unmatched_halls),
    )


def _group_source_rows(
    rows: Sequence[ParsedAllocationRow],
) -> tuple[_SourceSubject, ...]:
    grouped: dict[object, list[ParsedAllocationRow]] = {}
    for row in rows:
        grouped.setdefault(row.source_record_id, []).append(row)
    return tuple(
        _SourceSubject(
            rows=tuple(source_rows),
            normalized_course_code=_normalize_match_value(
                source_rows[0].normalized_values.get("course_code")
            ),
            normalized_subject_name=_normalize_match_value(
                source_rows[0].normalized_values.get("course_name")
            ),
        )
        for source_rows in grouped.values()
    )


def _normalize_match_value(value: object) -> str | None:
    text = AllocationWorkbookParser._text(value)
    if text is None:
        return None
    normalized = " ".join(text.split()).casefold()
    return normalized or None


def _mark_duplicate_codes(
    subjects: Sequence[_SourceSubject],
    errors: list[list[AllocationValidationIssue]],
    *,
    source_name: str,
) -> None:
    groups: dict[str, list[int]] = defaultdict(list)
    for index, subject in enumerate(subjects):
        if subject.normalized_course_code is not None:
            groups[subject.normalized_course_code].append(index)
    for normalized_code, indexes in groups.items():
        if len(indexes) < 2:
            continue
        for index in indexes:
            errors[index].append(
                _issue(
                    f"duplicate_{source_name}_course_code",
                    (
                        f"Duplicate normalized Course Code '{normalized_code}' "
                        f"in {source_name} source records."
                    ),
                    "course_code",
                )
            )


def _mark_missing_identifiers(
    subjects: Sequence[_SourceSubject],
    errors: list[list[AllocationValidationIssue]],
    source_name: str,
) -> None:
    for index, subject in enumerate(subjects):
        if (
            subject.normalized_course_code is None
            and subject.normalized_subject_name is None
        ):
            errors[index].append(
                _issue(
                    "missing_subject_identifiers",
                    (
                        f"{source_name.title()} source row requires a Course "
                        "Code or Subject Name."
                    ),
                    "course_code",
                )
            )


def _hall_label(
    subject: _SourceSubject,
) -> tuple[str | None, AllocationValidationIssue | None]:
    labels: dict[str, str] = {}
    for row in subject.rows:
        label = AllocationWorkbookParser._text(
            row.normalized_values.get("room_label")
        )
        if label is not None:
            labels.setdefault(" ".join(label.split()).casefold(), label)
    if len(labels) > 1:
        return None, _issue(
            "conflicting_hall_labels",
            "One Hall Allocation source record contains conflicting hall or room labels.",
            "room_label",
        )
    if not labels:
        return None, _issue(
            "hall_room_missing",
            "The matched Hall Allocation record has no hall or room label.",
            "room_label",
        )
    return next(iter(labels.values())), None


def _original_code(subject: _SourceSubject) -> str:
    value = subject.rows[0].normalized_values.get("course_code")
    return str(value).strip() if value is not None else ""


def _collect_issues(
    *row_groups: Iterable[ParsedAllocationRow],
) -> list[AllocationValidationIssue]:
    return [
        issue
        for rows in row_groups
        for row in rows
        for issue in row.validation_issues
    ]


def _unique_issues(
    issues: Iterable[AllocationValidationIssue],
    *,
    severity: AllocationIssueSeverity,
) -> tuple[AllocationValidationIssue, ...]:
    result = []
    seen = set()
    for issue in issues:
        if issue.severity != severity:
            continue
        key = (issue.code, issue.message, issue.field_path)
        if key not in seen:
            seen.add(key)
            result.append(issue)
    return tuple(result)


def _issue(
    code: str,
    message: str,
    field_path: str | None,
    severity: AllocationIssueSeverity = AllocationIssueSeverity.ERROR,
) -> AllocationValidationIssue:
    return AllocationValidationIssue(
        code=code,
        message=message,
        field_path=field_path,
        severity=severity,
    )

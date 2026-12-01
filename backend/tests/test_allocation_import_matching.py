from uuid import uuid4

import pytest

from app.models.imports import AllocationIssueSeverity
from app.services.allocation_import.matching import (
    AllocationMatchMethod,
    AllocationMatchStatus,
    match_allocation_sources,
)
from app.services.allocation_import.parser import ParsedAllocationRow


def _row(
    *,
    course_code: str | None,
    course_name: str | None,
    room_label: str | None = None,
    source_record_id=None,
    source_row: int = 1,
) -> ParsedAllocationRow:
    return ParsedAllocationRow(
        row_id=uuid4(),
        source_record_id=source_record_id or uuid4(),
        source_sheet="Sheet1",
        source_row=source_row,
        raw_extracted_values={
            "Course Code": course_code,
            "Subject Name": course_name,
            "Hall": room_label,
        },
        normalized_values={
            "course_code": course_code,
            "course_name": course_name,
            "room_label": room_label,
        },
        validation_issues=(),
    )


def test_matches_exact_course_code_and_preserves_original_values():
    department = _row(
        course_code=" CS101 ",
        course_name="Algorithms",
    )
    hall = _row(
        course_code="CS101",
        course_name="Different display title",
        room_label=" Hall A ",
    )

    result = match_allocation_sources([department], [hall])

    subject = result.department_subjects[0]
    assert subject.status == AllocationMatchStatus.MATCHED_BY_COURSE_CODE
    assert subject.matching_method == AllocationMatchMethod.COURSE_CODE
    assert subject.assigned_hall_label == "Hall A"
    assert subject.department_rows == (department,)
    assert subject.hall_rows == (hall,)
    assert department.raw_extracted_values["Course Code"] == " CS101 "
    assert hall.raw_extracted_values["Hall"] == " Hall A "
    assert result.unmatched_hall_records == ()


def test_course_code_matching_is_case_and_whitespace_insensitive():
    result = match_allocation_sources(
        [_row(course_code="  cs   101  ", course_name="Math")],
        [_row(course_code="CS 101", course_name="Math", room_label="R1")],
    )

    assert (
        result.department_subjects[0].status
        == AllocationMatchStatus.MATCHED_BY_COURSE_CODE
    )


@pytest.mark.parametrize(
    ("department_code", "hall_code"),
    [
        ("CS101", None),
        (None, "CS101"),
        (None, None),
    ],
)
def test_subject_name_fallback_warns_when_a_course_code_is_missing(
    department_code,
    hall_code,
):
    result = match_allocation_sources(
        [
            _row(
                course_code=department_code,
                course_name="  Intro   to AI ",
            )
        ],
        [
            _row(
                course_code=hall_code,
                course_name="intro to ai",
                room_label="Lab 2",
            )
        ],
    )

    subject = result.department_subjects[0]
    assert subject.status == AllocationMatchStatus.MATCHED_BY_SUBJECT_NAME
    assert subject.matching_method == AllocationMatchMethod.SUBJECT_NAME
    assert subject.assigned_hall_label == "Lab 2"
    assert any(
        issue.code == "subject_name_fallback"
        and issue.severity == AllocationIssueSeverity.WARNING
        for issue in subject.validation_warnings
    )


def test_course_code_conflict_does_not_fall_back_to_subject_name():
    result = match_allocation_sources(
        [_row(course_code="CS101", course_name="Algorithms")],
        [
            _row(
                course_code="CS102",
                course_name="Algorithms",
                room_label="Hall A",
            )
        ],
    )

    subject = result.department_subjects[0]
    assert subject.status == AllocationMatchStatus.MATCH_ERROR
    assert subject.matching_method is None
    assert subject.assigned_hall_label is None
    assert subject.hall_rows
    assert any(
        issue.code == "course_code_conflict"
        and "CS101" in issue.message
        and "CS102" in issue.message
        for issue in subject.validation_errors
    )
    assert len(result.unmatched_hall_records) == 1


@pytest.mark.parametrize("source_type", ["department", "hall"])
def test_source_row_without_code_and_subject_name_is_an_error(source_type):
    row = _row(course_code=None, course_name=None, room_label="Hall A")
    department_rows = [row] if source_type == "department" else [
        _row(course_code="CS101", course_name="Algorithms")
    ]
    hall_rows = [row] if source_type == "hall" else []

    result = match_allocation_sources(department_rows, hall_rows)

    issue_rows = (
        result.department_subjects[0].validation_errors
        if source_type == "department"
        else result.unmatched_hall_records[0].validation_errors
    )
    assert any(
        issue.code == "missing_subject_identifiers"
        and issue.severity == AllocationIssueSeverity.ERROR
        for issue in issue_rows
    )


def test_unmatched_department_subject_is_preserved_as_unassigned():
    department = _row(course_code="CS101", course_name="Algorithms")

    result = match_allocation_sources([department], [])

    subject = result.department_subjects[0]
    assert subject.department_rows == (department,)
    assert subject.status == AllocationMatchStatus.UNASSIGNED
    assert subject.assigned_hall_label is None
    assert any(
        issue.code == "hall_record_unmatched"
        for issue in subject.validation_warnings
    )


def test_unmatched_hall_source_record_is_retained_with_an_error():
    hall = _row(
        course_code="CS999",
        course_name="Hall-only subject",
        room_label="Hall Z",
    )

    result = match_allocation_sources([], [hall])

    assert len(result.unmatched_hall_records) == 1
    unmatched = result.unmatched_hall_records[0]
    assert unmatched.hall_rows == (hall,)
    assert any(
        issue.code == "hall_record_unmatched"
        for issue in unmatched.validation_errors
    )


@pytest.mark.parametrize(
    ("department_codes", "hall_codes", "expected_issue"),
    [
        (
            ["CS 101", " cs   101 "],
            [],
            "duplicate_department_course_code",
        ),
        ([], ["CS 101", " cs   101 "], "duplicate_hall_course_code"),
    ],
)
def test_duplicate_normalized_course_codes_are_errors(
    department_codes,
    hall_codes,
    expected_issue,
):
    department_rows = [
        _row(course_code=code, course_name=f"Department {index}")
        for index, code in enumerate(department_codes)
    ]
    hall_rows = [
        _row(
            course_code=code,
            course_name=f"Hall {index}",
            room_label=f"R{index}",
        )
        for index, code in enumerate(hall_codes)
    ]

    result = match_allocation_sources(department_rows, hall_rows)

    issues = [
        issue
        for subject in result.department_subjects
        for issue in subject.validation_errors
    ] + [
        issue
        for record in result.unmatched_hall_records
        for issue in record.validation_errors
    ]
    assert any(issue.code == expected_issue for issue in issues)
    if department_codes:
        assert all(
            subject.status == AllocationMatchStatus.MATCH_ERROR
            for subject in result.department_subjects
        )


@pytest.mark.parametrize(
    ("department_rows", "hall_rows", "expected_issue"),
    [
        (
            [
                _row(course_code=None, course_name="Calculus"),
                _row(course_code=None, course_name=" calculus "),
            ],
            [_row(course_code="M101", course_name="Calculus", room_label="R1")],
            "duplicate_department_subject_name",
        ),
        (
            [_row(course_code="M101", course_name="Calculus")],
            [
                _row(course_code=None, course_name="Calculus", room_label="R1"),
                _row(course_code=None, course_name=" calculus ", room_label="R2"),
            ],
            "duplicate_hall_subject_name",
        ),
    ],
)
def test_duplicate_names_are_errors_when_fallback_is_needed(
    department_rows,
    hall_rows,
    expected_issue,
):
    result = match_allocation_sources(department_rows, hall_rows)

    assert all(
        subject.status == AllocationMatchStatus.MATCH_ERROR
        for subject in result.department_subjects
    )
    assert any(
        issue.code == expected_issue
        for subject in result.department_subjects
        for issue in subject.validation_errors
    )


def test_multiple_hall_matches_are_not_arbitrarily_selected():
    result = match_allocation_sources(
        [_row(course_code=None, course_name="Calculus")],
        [
            _row(course_code="M101", course_name="Calculus", room_label="R1"),
            _row(course_code="M102", course_name="Calculus", room_label="R2"),
        ],
    )

    subject = result.department_subjects[0]
    assert subject.status == AllocationMatchStatus.MATCH_ERROR
    assert subject.assigned_hall_label is None
    assert len(subject.hall_rows) == 2
    assert any(
        issue.code == "multiple_hall_matches"
        for issue in subject.validation_errors
    )


def test_multiple_department_subjects_cannot_claim_one_hall_record():
    result = match_allocation_sources(
        [
            _row(course_code="M101", course_name="Calculus"),
            _row(course_code="M102", course_name=" calculus "),
        ],
        [_row(course_code=None, course_name="Calculus", room_label="R1")],
    )

    assert all(
        subject.status == AllocationMatchStatus.MATCH_ERROR
        for subject in result.department_subjects
    )
    assert all(
        any(
            issue.code == "multiple_department_matches"
            for issue in subject.validation_errors
        )
        for subject in result.department_subjects
    )
    assert any(
        issue.code == "multiple_department_matches"
        for record in result.unmatched_hall_records
        for issue in record.validation_errors
    )


def test_similar_but_not_equal_subject_names_do_not_fuzzy_match():
    result = match_allocation_sources(
        [_row(course_code=None, course_name="Introduction to AI")],
        [
            _row(
                course_code=None,
                course_name="Introduction to Artificial Intelligence",
                room_label="R1",
            )
        ],
    )

    assert (
        result.department_subjects[0].status
        == AllocationMatchStatus.UNASSIGNED
    )
    assert len(result.unmatched_hall_records) == 1


def test_component_rows_from_one_source_record_are_not_duplicate_subjects():
    source_record_id = uuid4()
    department_rows = [
        _row(
            course_code="CS101",
            course_name="Algorithms",
            source_record_id=source_record_id,
            source_row=2,
        ),
        _row(
            course_code="CS101",
            course_name="Algorithms",
            source_record_id=source_record_id,
            source_row=2,
        ),
    ]
    hall = _row(
        course_code="CS101",
        course_name="Algorithms",
        room_label="Hall A",
    )

    result = match_allocation_sources(department_rows, [hall])

    assert len(result.department_subjects) == 1
    assert result.department_subjects[0].department_rows == tuple(
        department_rows
    )
    assert (
        result.department_subjects[0].status
        == AllocationMatchStatus.MATCHED_BY_COURSE_CODE
    )

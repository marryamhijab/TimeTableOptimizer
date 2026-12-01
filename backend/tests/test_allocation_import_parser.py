import asyncio
import io
import sys
import types
from pathlib import Path

import pytest
from beanie import PydanticObjectId
from fastapi import UploadFile
from openpyxl import Workbook

from app.core.exceptions import AllocationImportServiceError
from app.models.base import Weekday
from app.models.imports import AllocationComponentType, ImportFormat
from app.services.allocation_import.parser import AllocationWorkbookParser
from app.services.allocation_import.storage import AllocationFileStorage


def _parse(
    parser: AllocationWorkbookParser,
    path: Path,
    source_format: ImportFormat,
):
    return parser.parse(
        path,
        source_format,
        department_id=PydanticObjectId(),
        academic_term_id=PydanticObjectId(),
        content_sha256="a" * 64,
    )


def _make_xlsx(path: Path) -> None:
    workbook = Workbook()
    first = workbook.active
    first.title = "Semester One"
    first.merge_cells("A1:J1")
    first["A1"] = "Teacher Allocation"
    first.append(
        [
            "Semester",
            "Program",
            "Section",
            "Course Name",
            "Course Code",
            "Teacher",
            "Credits",
            "Room",
            "Day",
            "Start Time",
        ]
    )
    first.append(
        [
            "Semester 1",
            "BSCS",
            "A",
            "Object Oriented Programming",
            "CS201",
            "A. Teacher",
            "4(2+2)",
            "Lab 2",
            "Mon",
            "9:00 AM",
        ]
    )
    first["K2"] = "End Time"
    first["K3"] = "10:30 AM"
    first["L2"] = "Duration"
    first["L3"] = "90 min"

    second = workbook.create_sheet("Semester Two")
    second.append(
        ["Course", "Course Code", "Teacher", "Credit Hours", "Semester"]
    )
    second.append(["Programming", "CS101", None, "3(3+0)", "2"])
    workbook.save(path)


def test_csv_header_detection_credit_split_and_incomplete_rows(tmp_path):
    path = tmp_path / "allocations.csv"
    path.write_text(
        "Teacher Allocation,,,,\n"
        "Semester,Course Name,Course Code,Teacher,Credits\n"
        "1,Object Oriented Programming,CS201,A. Teacher,4(2+2)\n"
        "2,Programming,CS101,,3(3+0)\n",
        encoding="utf-8",
    )

    result = _parse(AllocationWorkbookParser(), path, ImportFormat.CSV)

    assert result.sheet_count == 1
    assert len(result.rows) == 3
    theory, lab, incomplete = result.rows
    assert theory.normalized_values["course_credit_hours"] == 4
    assert theory.normalized_values["component_credit_hours"] == 2
    assert theory.normalized_values["component_type"] == AllocationComponentType.THEORY
    assert lab.normalized_values["component_credit_hours"] == 2
    assert lab.normalized_values["component_type"] == AllocationComponentType.LAB
    assert theory.source_row == 3
    assert theory.raw_extracted_values["Credits"] == "4(2+2)"
    assert incomplete.normalized_values["semester_number"] == 2
    assert any(
        issue.code == "incomplete_allocation_row"
        for issue in incomplete.validation_issues
    )


@pytest.mark.parametrize("hall_header", ["Hall", "Hall Code", "Room Code"])
def test_hall_header_alias_is_preserved_as_a_room_label(
    tmp_path,
    hall_header,
):
    path = tmp_path / "hall-allocation.csv"
    path.write_text(
        f"Course Code,Subject Name,{hall_header}\n"
        "CS101,Algorithms,Main Hall\n",
        encoding="utf-8",
    )

    result = _parse(AllocationWorkbookParser(), path, ImportFormat.CSV)

    assert len(result.rows) == 1
    assert result.rows[0].normalized_values["room_label"] == "Main Hall"
    assert result.rows[0].raw_extracted_values[hall_header] == "Main Hall"


def test_xlsx_multiple_sheets_merged_title_and_fixed_schedule_values(tmp_path):
    path = tmp_path / "allocations.xlsx"
    _make_xlsx(path)

    result = _parse(AllocationWorkbookParser(), path, ImportFormat.XLSX)

    assert result.sheet_count == 2
    assert len(result.rows) == 3
    first_components = result.rows[:2]
    assert {row.source_sheet for row in first_components} == {"Semester One"}
    assert first_components[0].normalized_values["semester_number"] == 1
    assert first_components[0].normalized_values["program_label"] == "BSCS"
    assert first_components[0].normalized_values["room_label"] == "Lab 2"
    assert first_components[0].normalized_values["fixed_weekday"] == Weekday.MONDAY
    assert first_components[0].normalized_values["fixed_start_minute"] == 540
    assert first_components[0].normalized_values["fixed_end_minute"] == 630
    assert first_components[0].normalized_values["duration_minutes"] == 90
    assert result.rows[2].source_sheet == "Semester Two"


def test_ambiguous_values_are_preserved_with_warnings(tmp_path):
    path = tmp_path / "ambiguous.csv"
    path.write_text(
        "Course Name,Course Code,Teacher,Credits,Day,Start Time,End Time\n"
        "Math,M101,Dr X,3 theory + lab,Monsoon,soon,11:00\n",
        encoding="utf-8",
    )

    result = _parse(AllocationWorkbookParser(), path, ImportFormat.CSV)

    row = result.rows[0]
    assert row.normalized_values["credit_notation"] == "3 theory + lab"
    assert row.normalized_values["course_credit_hours"] is None
    assert row.normalized_values["fixed_weekday"] is None
    assert row.normalized_values["fixed_start_minute"] is None
    assert row.normalized_values["fixed_end_minute"] is None
    assert {issue.code for issue in row.validation_issues} >= {
        "ambiguous_credit_notation",
        "ambiguous_weekday",
        "ambiguous_time",
        "incomplete_fixed_time",
    }


def test_unrecognized_sheet_rows_remain_visible(tmp_path):
    path = tmp_path / "unmapped.csv"
    path.write_text("Allocation list\nvalue 1,value 2\n", encoding="utf-8")

    result = _parse(AllocationWorkbookParser(), path, ImportFormat.CSV)

    assert len(result.rows) == 2
    assert all(
        any(issue.code == "header_not_detected" for issue in row.validation_issues)
        for row in result.rows
    )
    assert result.rows[1].raw_extracted_values == {
        "column_1": "value 1",
        "column_2": "value 2",
    }


def test_xls_sheet_parser_uses_xlrd_workbook_api(tmp_path, monkeypatch):
    path = tmp_path / "allocations.xls"
    path.write_bytes(b"synthetic xls")

    class FakeCell:
        def __init__(self, value):
            self.value = value
            self.ctype = 1

    class FakeSheet:
        name = "Legacy"
        nrows = 2
        ncols = 4
        merged_cells = []

        def __init__(self):
            self.rows = [
                ["Course Name", "Course Code", "Teacher", "Credits"],
                ["Physics", "PHY1", "Dr X", "3(2+1)"],
            ]

        def cell(self, row, column):
            return FakeCell(self.rows[row][column])

    class FakeWorkbook:
        datemode = 0

        def __init__(self):
            self.sheet = FakeSheet()

        def sheets(self):
            return [self.sheet]

        def release_resources(self):
            return None

    fake_xlrd = types.SimpleNamespace(
        XLRDError=ValueError,
        XL_CELL_DATE=3,
        open_workbook=lambda **_: FakeWorkbook(),
    )
    monkeypatch.setitem(sys.modules, "xlrd", fake_xlrd)

    result = _parse(AllocationWorkbookParser(), path, ImportFormat.XLS)

    assert len(result.rows) == 2
    assert result.rows[0].normalized_values["course_name"] == "Physics"


def test_storage_generates_opaque_name_and_hashes_bounded_csv(tmp_path):
    async def run():
        payload = b"Course Name,Course Code,Teacher\nMath,M101,Dr X\n"
        storage = AllocationFileStorage(tmp_path, max_upload_bytes=100)
        upload = UploadFile(
            filename=r"C:\fakepath\allocations.csv",
            file=io.BytesIO(payload),
        )

        stored = await storage.store(upload)

        assert stored.original_filename == "allocations.csv"
        assert stored.size_bytes == len(payload)
        assert len(stored.sha256) == 64
        assert stored.storage_key.endswith(".csv")
        assert storage.resolve(stored.storage_key).read_bytes() == payload

    asyncio.run(run())


def test_storage_rejects_unsupported_and_mismatched_content(tmp_path):
    async def run():
        storage = AllocationFileStorage(tmp_path, max_upload_bytes=1000)
        unsupported = UploadFile(
            filename="allocation.docx",
            file=io.BytesIO(b"data"),
        )
        mismatch = UploadFile(
            filename="allocation.xlsx",
            file=io.BytesIO(b"not an xlsx"),
        )

        with pytest.raises(AllocationImportServiceError) as unsupported_error:
            await storage.store(unsupported)
        with pytest.raises(AllocationImportServiceError) as mismatch_error:
            await storage.store(mismatch)

        assert unsupported_error.value.status_code == 415
        assert mismatch_error.value.status_code == 422
        assert list(tmp_path.iterdir()) == []

    asyncio.run(run())


def test_storage_enforces_size_and_cleans_temporary_file(tmp_path):
    async def run():
        storage = AllocationFileStorage(tmp_path, max_upload_bytes=8)
        upload = UploadFile(
            filename="allocation.csv",
            file=io.BytesIO(b"Course,Teacher\nMath,Dr X\n"),
        )

        with pytest.raises(AllocationImportServiceError) as error:
            await storage.store(upload)

        assert error.value.status_code == 413
        assert list(tmp_path.iterdir()) == []

    asyncio.run(run())

"""Parsers for allocation CSV and spreadsheet files."""

import csv
import io
import logging
import math
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from beanie import PydanticObjectId

from app.core.exceptions import AllocationImportServiceError
from app.models.base import Weekday
from app.models.imports import (
    AllocationComponentType,
    AllocationIssueSeverity,
    AllocationRoomRequirements,
    AllocationValidationIssue,
    ImportFormat,
)

logger = logging.getLogger(__name__)

PARSER_VERSION = "1.0"
_MAX_ROWS_PER_SHEET = 20_000
_MAX_ROWS_PER_WORKBOOK = 20_000
_MAX_COLUMNS_PER_SHEET = 256
_MAX_CELLS_PER_WORKBOOK = 500_000
_HEADER_SEARCH_ROWS = 30
_MAX_SOURCE_VALUE_LENGTH = 4_096

_HEADER_ALIASES = {
    "department": ("department", "dept"),
    "program": ("program", "degree", "programme", "degree program"),
    "semester": ("semester", "sem", "term semester"),
    "section": ("section", "sec", "class section"),
    "course_name": ("course name", "course title", "subject name", "subject"),
    "course_code": ("course code", "subject code", "course id", "code"),
    "teacher": ("teacher", "instructor", "faculty", "assigned teacher"),
    "credit": ("credit hours", "credits", "credit hour", "cr hours", "credit"),
    "class_type": ("class type", "type", "component type"),
    "room": (
        "room",
        "room name",
        "room code",
        "hall",
        "hall name",
        "hall code",
        "location",
        "venue",
        "classroom",
    ),
    "weekday": ("day", "weekday", "day of week"),
    "start_time": ("start time", "from", "time from", "start"),
    "end_time": ("end time", "to", "time to", "end"),
    "duration": ("duration", "duration minutes", "class duration"),
    "weekly_meetings": (
        "weekly meetings",
        "meetings per week",
        "sessions per week",
    ),
    "enrollment": ("enrollment", "students", "student count", "class size"),
}
_CREDIT_SPLIT_PATTERN = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*\(\s*(\d+(?:\.\d+)?)\s*\+\s*"
    r"(\d+(?:\.\d+)?)\s*\)\s*$"
)
_PLAIN_CREDIT_PATTERN = re.compile(r"^\s*\d+(?:\.\d+)?\s*$")
_SEMESTER_PATTERN = re.compile(r"(?<!\d)(\d+)(?!\d)")
_DURATION_PATTERN = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*(minutes?|mins?|hours?|hrs?)\s*$",
    re.IGNORECASE,
)
_WEEKDAY_ALIASES = {
    "mon": Weekday.MONDAY,
    "monday": Weekday.MONDAY,
    "tue": Weekday.TUESDAY,
    "tues": Weekday.TUESDAY,
    "tuesday": Weekday.TUESDAY,
    "wed": Weekday.WEDNESDAY,
    "wednesday": Weekday.WEDNESDAY,
    "thu": Weekday.THURSDAY,
    "thur": Weekday.THURSDAY,
    "thurs": Weekday.THURSDAY,
    "thursday": Weekday.THURSDAY,
    "fri": Weekday.FRIDAY,
    "friday": Weekday.FRIDAY,
    "sat": Weekday.SATURDAY,
    "saturday": Weekday.SATURDAY,
    "sun": Weekday.SUNDAY,
    "sunday": Weekday.SUNDAY,
}


@dataclass(frozen=True)
class ParsedAllocationRow:
    row_id: UUID
    source_record_id: UUID
    source_sheet: str
    source_row: int
    raw_extracted_values: dict[str, object]
    normalized_values: dict[str, Any]
    validation_issues: tuple[AllocationValidationIssue, ...]


@dataclass(frozen=True)
class AllocationParseResult:
    rows: tuple[ParsedAllocationRow, ...]
    sheet_count: int
    parser_warnings: tuple[str, ...]


class AllocationWorkbookParser:
    def parse(
        self,
        path: Path,
        source_format: ImportFormat,
        *,
        department_id: PydanticObjectId,
        academic_term_id: PydanticObjectId,
        content_sha256: str,
    ) -> AllocationParseResult:
        try:
            if source_format == ImportFormat.CSV:
                sheets = [("CSV", self._read_csv(path))]
            elif source_format == ImportFormat.XLSX:
                sheets = self._read_xlsx(path)
            elif source_format == ImportFormat.XLS:
                sheets = self._read_xls(path)
            else:
                raise AllocationImportServiceError(
                    415,
                    "Only XLSX, XLS, and CSV allocation files are supported.",
                )
        except AllocationImportServiceError:
            raise
        except (
            OSError,
            ValueError,
            csv.Error,
            KeyError,
            IndexError,
            SyntaxError,
        ) as exc:
            logger.info(
                "Allocation parser rejected a source file (%s)",
                type(exc).__name__,
            )
            raise AllocationImportServiceError(
                422,
                "The allocation workbook could not be parsed.",
            ) from exc

        rows: list[ParsedAllocationRow] = []
        warnings: list[str] = []
        total_cells = 0
        for sheet_name, values in sheets:
            total_cells += sum(len(row) for row in values)
            if total_cells > _MAX_CELLS_PER_WORKBOOK:
                raise AllocationImportServiceError(
                    422,
                    "The workbook contains too many cells to safely process.",
                )
            sheet_rows, sheet_warnings = self._parse_sheet(
                sheet_name,
                values,
                content_sha256=content_sha256,
                department_id=department_id,
                academic_term_id=academic_term_id,
            )
            rows.extend(sheet_rows)
            warnings.extend(sheet_warnings)
            if len(rows) > _MAX_ROWS_PER_WORKBOOK:
                raise AllocationImportServiceError(
                    422,
                    "The workbook contains too many allocation rows to safely process.",
                )

        if not rows:
            raise AllocationImportServiceError(
                422,
                "No non-empty allocation rows were found in the uploaded file.",
            )
        if len(warnings) > 50:
            warnings = warnings[:49]
            warnings.append("Additional sheet-level parser warnings were omitted.")
        return AllocationParseResult(
            rows=tuple(rows),
            sheet_count=len(sheets),
            parser_warnings=tuple(warnings[:50]),
        )

    @staticmethod
    def _read_csv(path: Path) -> list[list[object]]:
        raw = path.read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1252")
        try:
            dialect = csv.Sniffer().sniff(
                text[:8_192],
                delimiters=",;\t|",
            )
        except csv.Error:
            dialect = csv.excel
        rows = list(
            csv.reader(
                io.StringIO(text, newline=""),
                dialect=dialect,
                strict=True,
            )
        )
        if len(rows) > _MAX_ROWS_PER_SHEET:
            raise ValueError("CSV contains too many rows.")
        if any(len(row) > _MAX_COLUMNS_PER_SHEET for row in rows):
            raise ValueError("CSV contains too many columns.")
        return [list(row) for row in rows]

    @staticmethod
    def _read_xlsx(path: Path) -> list[tuple[str, list[list[object]]]]:
        try:
            from openpyxl import load_workbook
            from openpyxl.utils.exceptions import InvalidFileException
        except ImportError as exc:
            raise AllocationImportServiceError(
                503,
                "XLSX parsing is unavailable because its parser dependency is not installed.",
            ) from exc

        try:
            workbook = load_workbook(path, data_only=False, read_only=False)
        except (
            OSError,
            ValueError,
            zipfile.BadZipFile,
            InvalidFileException,
            SyntaxError,
            KeyError,
            IndexError,
        ) as exc:
            raise ValueError("Invalid XLSX workbook.") from exc
        try:
            result = []
            cell_count = 0
            for sheet in workbook.worksheets:
                if (
                    sheet.max_row > _MAX_ROWS_PER_SHEET
                    or sheet.max_column > _MAX_COLUMNS_PER_SHEET
                ):
                    raise ValueError("XLSX sheet exceeds the parser limits.")
                cell_count += sheet.max_row * sheet.max_column
                if cell_count > _MAX_CELLS_PER_WORKBOOK:
                    raise ValueError("XLSX workbook exceeds the parser limits.")
                values = [
                    [cell.value for cell in row]
                    for row in sheet.iter_rows()
                ]
                for merged_range in sheet.merged_cells.ranges:
                    first = sheet.cell(
                        merged_range.min_row, merged_range.min_col
                    ).value
                    if first is None:
                        continue
                    for row_index in range(
                        merged_range.min_row - 1, merged_range.max_row
                    ):
                        for column_index in range(
                            merged_range.min_col - 1, merged_range.max_col
                        ):
                            if values[row_index][column_index] is None:
                                values[row_index][column_index] = first
                result.append((sheet.title, values))
            return result
        finally:
            workbook.close()

    @staticmethod
    def _read_xls(path: Path) -> list[tuple[str, list[list[object]]]]:
        try:
            import xlrd
        except ImportError as exc:
            raise AllocationImportServiceError(
                503,
                "XLS parsing is unavailable because its parser dependency is not installed.",
            ) from exc

        try:
            workbook = xlrd.open_workbook(filename=str(path), on_demand=True)
        except xlrd.XLRDError as exc:
            raise ValueError("Invalid XLS workbook.") from exc
        try:
            result = []
            cell_count = 0
            for sheet in workbook.sheets():
                if (
                    sheet.nrows > _MAX_ROWS_PER_SHEET
                    or sheet.ncols > _MAX_COLUMNS_PER_SHEET
                ):
                    raise ValueError("XLS sheet exceeds the parser limits.")
                cell_count += sheet.nrows * sheet.ncols
                if cell_count > _MAX_CELLS_PER_WORKBOOK:
                    raise ValueError("XLS workbook exceeds the parser limits.")
                values = []
                for row_index in range(sheet.nrows):
                    row_values = []
                    for column_index in range(sheet.ncols):
                        cell = sheet.cell(row_index, column_index)
                        value = cell.value
                        if cell.ctype == xlrd.XL_CELL_DATE:
                            value = xlrd.xldate.xldate_as_datetime(
                                value, workbook.datemode
                            )
                        row_values.append(value)
                    values.append(row_values)
                for row_start, row_end, col_start, col_end in sheet.merged_cells:
                    first = values[row_start][col_start]
                    if first in (None, ""):
                        continue
                    for row_index in range(row_start, row_end):
                        for column_index in range(col_start, col_end):
                            if values[row_index][column_index] in (None, ""):
                                values[row_index][column_index] = first
                result.append((sheet.name, values))
            return result
        except xlrd.XLRDError as exc:
            raise ValueError("Invalid XLS workbook data.") from exc
        finally:
            workbook.release_resources()

    def _parse_sheet(
        self,
        sheet_name: str,
        values: list[list[object]],
        *,
        content_sha256: str,
        department_id: PydanticObjectId,
        academic_term_id: PydanticObjectId,
    ) -> tuple[list[ParsedAllocationRow], list[str]]:
        header = self._find_header(values)
        warnings: list[str] = []
        rows: list[ParsedAllocationRow] = []
        if header is None:
            warnings.append(
                f"Sheet '{sheet_name}' has no recognizable header; rows are preserved as raw preview data."
            )
            for row_number, raw_row in enumerate(values, start=1):
                if not any(self._has_value(value) for value in raw_row):
                    continue
                raw_values = self._raw_mapping(
                    [f"column_{index + 1}" for index in range(len(raw_row))],
                    raw_row,
                )
                issue = self._issue(
                    "header_not_detected",
                    "No recognizable allocation headers were found for this sheet.",
                )
                issues = [issue]
                if self._has_truncated_value(raw_row):
                    issues.append(self._truncated_value_issue())
                rows.append(
                    self._make_row(
                        content_sha256,
                        sheet_name,
                        row_number,
                        "unmapped",
                        raw_values,
                        {
                            "department_id": department_id,
                            "academic_term_id": academic_term_id,
                        },
                        tuple(issues),
                    )
                )
            return rows, warnings

        header_index, header_width, field_by_column = header
        header_rows = values[header_index : header_index + header_width]
        header_names = self._unique_header_names(
            [
                " ".join(
                    text
                    for text in (
                        self._text(row[column_index])
                        if column_index < len(row)
                        else None
                        for row in header_rows
                    )
                    if text
                )
                for column_index in range(
                    max((len(row) for row in header_rows), default=0)
                )
            ]
        )
        for row_number, raw_row in enumerate(
            values[header_index + header_width :],
            start=header_index + header_width + 1,
        ):
            if not any(self._has_value(value) for value in raw_row):
                continue
            if self._header_score(raw_row) >= 3:
                warnings.append(
                    f"Repeated header row skipped on sheet '{sheet_name}' at row {row_number}."
                )
                continue

            keys = [
                header_names[index] if index < len(header_names) else f"column_{index + 1}"
                for index in range(len(raw_row))
            ]
            raw_values = self._raw_mapping(keys, raw_row)
            source_values: dict[str, object] = {}
            for column_index, field_name in field_by_column.items():
                if column_index < len(raw_row):
                    source_values[field_name] = raw_row[column_index]
            parsed_rows, _ = self._normalize_row(
                source_values,
                raw_values,
                content_sha256,
                sheet_name,
                row_number,
                department_id,
                academic_term_id,
            )
            if self._has_truncated_value(raw_row):
                issue = self._truncated_value_issue()
                parsed_rows = [
                    replace(
                        parsed_row,
                        validation_issues=parsed_row.validation_issues + (issue,),
                    )
                    for parsed_row in parsed_rows
                ]
            rows.extend(parsed_rows)
        return rows, warnings

    def _normalize_row(
        self,
        source_values: dict[str, object],
        raw_values: dict[str, object],
        content_sha256: str,
        sheet_name: str,
        row_number: int,
        department_id: PydanticObjectId,
        academic_term_id: PydanticObjectId,
    ) -> tuple[list[ParsedAllocationRow], tuple[AllocationValidationIssue, ...]]:
        issues: list[AllocationValidationIssue] = []
        course_name = self._text(source_values.get("course_name"))
        course_code = self._text(source_values.get("course_code"))
        teacher_text = self._text(source_values.get("teacher"))
        credit_notation = self._text(source_values.get("credit"))
        semester_value = source_values.get("semester")
        semester_text = self._text(semester_value)
        semester_number = self._parse_semester(semester_value, issues)
        if semester_text is None:
            issues.append(
                self._issue(
                    "missing_semester",
                    "Semester is not available for this row.",
                    "semester_number",
                )
            )
        if not course_name and not course_code and not teacher_text:
            issues.append(
                self._issue(
                    "incomplete_allocation_row",
                    "This non-empty row has no course or teacher value to identify the allocation.",
                )
            )
        else:
            missing = [
                label
                for label, value in (
                    ("course name", course_name),
                    ("course code", course_code),
                    ("teacher", teacher_text),
                )
                if not value
            ]
            if missing:
                issues.append(
                    self._issue(
                        "incomplete_allocation_row",
                        "Missing " + ", ".join(missing) + ".",
                    )
                )

        credit_total, theory_hours, lab_hours = self._parse_credit(
            credit_notation, issues
        )
        weekday = self._parse_weekday(
            self._text(source_values.get("weekday")), issues
        )
        start_time = self._parse_time(
            source_values.get("start_time"), "start_time", issues
        )
        end_time = self._parse_time(
            source_values.get("end_time"), "end_time", issues
        )
        if (start_time is None) != (end_time is None):
            issues.append(
                self._issue(
                    "incomplete_fixed_time",
                    "A fixed meeting requires both a valid start and end time.",
                    "fixed_start_minute",
                )
            )
            start_time = end_time = None
        elif start_time is not None and end_time is not None and start_time >= end_time:
            issues.append(
                self._issue(
                    "invalid_fixed_time",
                    "The end time must be later than the start time.",
                    "fixed_end_minute",
                )
            )
            start_time = end_time = None

        duration_minutes = self._parse_duration(
            source_values.get("duration"), issues
        )
        weekly_meetings = self._parse_integer(
            source_values.get("weekly_meetings"),
            "weekly_meetings",
            issues,
        )
        if weekly_meetings == 0:
            issues.append(
                self._issue(
                    "invalid_weekly_meetings",
                    "Weekly meetings must be greater than zero.",
                    "weekly_meetings",
                )
            )
            weekly_meetings = None
        enrollment = self._parse_integer(
            source_values.get("enrollment"), "enrollment", issues
        )
        program_label = self._text(source_values.get("program"))
        section_label = self._text(source_values.get("section"))
        department_label = self._text(source_values.get("department"))
        room_label = self._text(source_values.get("room"))
        class_type = self._text(source_values.get("class_type"))
        teacher_labels = self._parse_teacher_labels(teacher_text)
        if credit_notation is None:
            issues.append(
                self._issue(
                    "missing_credit_notation",
                    "Credit hours are not available for this row.",
                    "credit_notation",
                )
            )
        if section_label is None:
            issues.append(
                self._issue(
                    "missing_section",
                    "Section is not available for this row.",
                    "section_label",
                )
            )
        base_values: dict[str, Any] = {
            "department_id": department_id,
            "academic_term_id": academic_term_id,
            "department_label": department_label,
            "program_label": program_label,
            "semester_number": semester_number,
            "section_label": section_label,
            "course_code": course_code,
            "course_name": course_name,
            "teacher_labels": teacher_labels,
            "credit_notation": credit_notation,
            "course_credit_hours": credit_total,
            "weekly_meetings": weekly_meetings,
            "duration_minutes": duration_minutes,
            "class_type": class_type,
            "enrollment": enrollment,
            "room_label": room_label,
            "room_requirements": AllocationRoomRequirements(),
            "general_room_ids": (),
            "specific_room_id": None,
            "fixed_weekday": weekday,
            "fixed_start_minute": start_time,
            "fixed_end_minute": end_time,
        }

        components: list[tuple[str, AllocationComponentType | None, Decimal | None]]
        if theory_hours is not None or lab_hours is not None:
            components = []
            if theory_hours is not None and theory_hours > 0:
                components.append(
                    ("THEORY", AllocationComponentType.THEORY, theory_hours)
                )
            if lab_hours is not None and lab_hours > 0:
                components.append(("LAB", AllocationComponentType.LAB, lab_hours))
            if not components:
                components = [("", None, None)]
        else:
            component_type = self._component_type(class_type)
            components = [("", component_type, credit_total)]

        parsed_rows = []
        for component_code, component_type, component_hours in components:
            component_issues = list(issues)
            values = dict(base_values)
            values["component_code"] = component_code or None
            values["component_type"] = component_type
            values["component_credit_hours"] = component_hours
            parsed_rows.append(
                self._make_row(
                    content_sha256,
                    sheet_name,
                    row_number,
                    component_code or "allocation",
                    raw_values,
                    values,
                    tuple(component_issues),
                )
            )
        return parsed_rows, tuple(issues)

    def _find_header(
        self, values: list[list[object]]
    ) -> tuple[int, int, dict[int, str]] | None:
        best: tuple[int, int, dict[int, str]] | None = None
        best_score = 0
        for start in range(min(len(values), _HEADER_SEARCH_ROWS)):
            for width in (1, 2):
                if start + width > len(values):
                    continue
                columns = max(len(row) for row in values[start : start + width])
                fields: dict[int, str] = {}
                for column_index in range(columns):
                    combined = " ".join(
                        text
                        for text in (
                            self._text(values[row_index][column_index])
                            if column_index < len(values[row_index])
                            else None
                            for row_index in range(start, start + width)
                        )
                        if text
                    )
                    match = self._match_header(combined)
                    if match and match not in fields.values():
                        fields[column_index] = match
                score = len(fields)
                if score > best_score:
                    best = (start, width, fields)
                    best_score = score
        return best if best_score >= 3 else None

    def _header_score(self, row: list[object]) -> int:
        return len(
            {
                match
                for value in row
                if (match := self._match_header(self._text(value) or ""))
            }
        )

    @staticmethod
    def _match_header(value: str) -> str | None:
        normalized = re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()
        if not normalized:
            return None
        if normalized in {
            "hall code",
            "hall id",
            "room code",
            "room id",
        }:
            return "room"
        for field_name, aliases in _HEADER_ALIASES.items():
            if any(
                normalized == alias
                or normalized.endswith(" " + alias)
                or normalized.startswith(alias + " ")
                for alias in aliases
            ):
                return field_name
        return None

    @staticmethod
    def _unique_header_names(row: list[object]) -> list[str]:
        seen: dict[str, int] = {}
        names = []
        for index, value in enumerate(row):
            name = AllocationWorkbookParser._text(value) or f"column_{index + 1}"
            occurrence = seen.get(name, 0)
            seen[name] = occurrence + 1
            names.append(name if occurrence == 0 else f"{name}_{occurrence + 1}")
        return names

    def _parse_credit(
        self,
        value: str | None,
        issues: list[AllocationValidationIssue],
    ) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
        if not value:
            return None, None, None
        split_match = _CREDIT_SPLIT_PATTERN.match(value)
        if split_match:
            total, theory, lab = (Decimal(part) for part in split_match.groups())
            if theory + lab != total:
                issues.append(
                    self._issue(
                        "credit_total_mismatch",
                        "The theory and lab credits do not sum to the stated total; all values were preserved.",
                        "credit_notation",
                    )
                )
            return total, theory, lab
        if _PLAIN_CREDIT_PATTERN.match(value):
            try:
                return Decimal(value.strip()), None, None
            except InvalidOperation:
                pass
        issues.append(
            self._issue(
                "ambiguous_credit_notation",
                "Credit notation could not be interpreted; the original value was preserved.",
                "credit_notation",
            )
        )
        return None, None, None

    def _parse_semester(
        self,
        value: object | None,
        issues: list[AllocationValidationIssue],
    ) -> int | None:
        if value is None or value == "":
            return None
        if isinstance(value, int) and not isinstance(value, bool):
            if value > 0:
                return value
        if isinstance(value, float) and math.isfinite(value) and value.is_integer():
            if value > 0:
                return int(value)
        text = self._text(value)
        if text is None:
            return None
        matches = _SEMESTER_PATTERN.findall(text)
        if len(matches) == 1 and int(matches[0]) > 0:
            return int(matches[0])
        issues.append(
            self._issue(
                "ambiguous_semester",
                "Semester could not be determined unambiguously; the original value was preserved.",
                "semester_number",
            )
        )
        return None

    def _parse_weekday(
        self,
        value: str | None,
        issues: list[AllocationValidationIssue],
    ) -> Weekday | None:
        if not value:
            return None
        weekday = _WEEKDAY_ALIASES.get(value.strip().lower().rstrip("."))
        if weekday is None:
            issues.append(
                self._issue(
                    "ambiguous_weekday",
                    "Weekday could not be interpreted; the original value was preserved.",
                    "fixed_weekday",
                )
            )
        return weekday

    def _parse_time(
        self,
        value: object,
        field_name: str,
        issues: list[AllocationValidationIssue],
    ) -> int | None:
        if value in (None, ""):
            return None
        if isinstance(value, datetime):
            return value.hour * 60 + value.minute
        if isinstance(value, time):
            return value.hour * 60 + value.minute
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if math.isfinite(float(value)) and 0 <= float(value) < 1:
                return round(float(value) * 24 * 60) % 1440
        text = self._text(value)
        if text:
            for time_format in (
                "%H:%M",
                "%H:%M:%S",
                "%I:%M %p",
                "%I %p",
                "%I:%M%p",
            ):
                try:
                    parsed = datetime.strptime(text.upper(), time_format)
                    return parsed.hour * 60 + parsed.minute
                except ValueError:
                    continue
        issues.append(
            self._issue(
                "ambiguous_time",
                "Time could not be interpreted; the original value was preserved.",
                field_name,
            )
        )
        return None

    def _parse_duration(
        self,
        value: object,
        issues: list[AllocationValidationIssue],
    ) -> int | None:
        if value in (None, ""):
            return None
        if isinstance(value, datetime):
            minutes = value.hour * 60 + value.minute
            if 0 < minutes <= 1440:
                return minutes
        if isinstance(value, timedelta):
            minutes = round(value.total_seconds() / 60)
            if 0 < minutes <= 1440:
                return minutes
        if isinstance(value, time):
            minutes = value.hour * 60 + value.minute
            if 0 < minutes <= 1440:
                return minutes
        text = self._text(value)
        match = _DURATION_PATTERN.match(text or "")
        if match:
            quantity = Decimal(match.group(1))
            unit = match.group(2).lower()
            minutes = quantity * (Decimal(60) if unit.startswith(("hour", "hr")) else Decimal(1))
            if minutes == minutes.to_integral_value() and 0 < minutes <= 1440:
                return int(minutes)
        if text and re.fullmatch(r"\d{1,2}:\d{2}", text):
            hours, minutes = (int(part) for part in text.split(":"))
            total_minutes = hours * 60 + minutes
            if 0 < total_minutes <= 1440 and minutes < 60:
                return total_minutes
        issues.append(
            self._issue(
                "ambiguous_duration",
                "Duration was preserved as raw data because its unit or value was ambiguous.",
                "duration_minutes",
            )
        )
        return None

    def _parse_integer(
        self,
        value: object,
        field_name: str,
        issues: list[AllocationValidationIssue],
    ) -> int | None:
        if value in (None, ""):
            return None
        if isinstance(value, int) and not isinstance(value, bool):
            if value >= 0:
                return value
        if isinstance(value, float) and math.isfinite(value) and value.is_integer():
            if value >= 0:
                return int(value)
        text = self._text(value)
        if text and re.fullmatch(r"\d+", text):
            return int(text)
        issues.append(
            self._issue(
                f"ambiguous_{field_name}",
                f"{field_name.replace('_', ' ').capitalize()} could not be interpreted as a whole number.",
                field_name,
            )
        )
        return None

    @staticmethod
    def _parse_teacher_labels(value: str | None) -> tuple[str, ...]:
        if not value:
            return ()
        teachers = [
            item.strip()
            for item in re.split(r"[;\n&]+", value)
            if item.strip()
        ]
        return tuple(teachers or [value])

    @staticmethod
    def _component_type(value: str | None) -> AllocationComponentType | None:
        if not value:
            return None
        normalized = value.strip().lower()
        if "lab" in normalized or "practical" in normalized:
            return AllocationComponentType.LAB
        if "theory" in normalized or "lecture" in normalized:
            return AllocationComponentType.THEORY
        return None

    @staticmethod
    def _raw_mapping(keys: list[str], row: list[object]) -> dict[str, object]:
        result = {}
        for index, value in enumerate(row):
            key = keys[index] if index < len(keys) else f"column_{index + 1}"
            result[key] = AllocationWorkbookParser._raw_value(value)
        return result

    @staticmethod
    def _raw_value(value: object) -> object:
        if isinstance(value, str):
            return (
                value
                if len(value) <= _MAX_SOURCE_VALUE_LENGTH
                else value[:_MAX_SOURCE_VALUE_LENGTH] + "...[truncated]"
            )
        if value is None or isinstance(value, (int, bool)):
            return value
        if isinstance(value, float):
            return value if math.isfinite(value) else str(value)
        if isinstance(value, (datetime, date, time)):
            return value.isoformat()
        if isinstance(value, Decimal):
            return str(value)
        if isinstance(value, timedelta):
            return str(value)
        if isinstance(value, UUID):
            return str(value)
        return str(value)

    @staticmethod
    def _text(value: object) -> str | None:
        if value is None:
            return None
        if isinstance(value, float) and not math.isfinite(value):
            return None
        text = str(value).strip()
        if len(text) > _MAX_SOURCE_VALUE_LENGTH:
            return text[:_MAX_SOURCE_VALUE_LENGTH]
        return text or None

    @staticmethod
    def _has_truncated_value(row: list[object]) -> bool:
        return any(
            isinstance(value, str)
            and len(value) > _MAX_SOURCE_VALUE_LENGTH
            for value in row
        )

    @classmethod
    def _truncated_value_issue(cls) -> AllocationValidationIssue:
        return cls._issue(
            "source_value_truncated",
            (
                "A source cell exceeded the preview size limit; its original "
                "value remains available in the stored source file."
            ),
        )

    @staticmethod
    def _has_value(value: object) -> bool:
        return AllocationWorkbookParser._text(value) is not None

    @staticmethod
    def _issue(
        code: str, message: str, field_path: str | None = None
    ) -> AllocationValidationIssue:
        return AllocationValidationIssue(
            code=code,
            severity=AllocationIssueSeverity.WARNING,
            message=message,
            field_path=field_path,
        )

    @staticmethod
    def _make_row(
        content_sha256: str,
        sheet_name: str,
        source_row: int,
        component: str,
        raw_values: dict[str, object],
        normalized_values: dict[str, Any],
        issues: tuple[AllocationValidationIssue, ...],
    ) -> ParsedAllocationRow:
        namespace = uuid5(
            NAMESPACE_URL,
            f"allocation:{content_sha256}:{sheet_name}:{source_row}",
        )
        row_id = uuid5(namespace, component.lower())
        source_record_id = uuid5(namespace, "source-record")
        return ParsedAllocationRow(
            row_id=row_id,
            source_record_id=source_record_id,
            source_sheet=sheet_name,
            source_row=source_row,
            raw_extracted_values=dict(raw_values),
            normalized_values=normalized_values,
            validation_issues=issues,
        )

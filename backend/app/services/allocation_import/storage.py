"""Bounded local storage for allocation-import source files."""

import csv
import hashlib
import io
import logging
import os
import re
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path

from fastapi import UploadFile

from app.core.exceptions import AllocationImportServiceError
from app.models.imports import AllocationSourceRole, ImportFormat

logger = logging.getLogger(__name__)

_SUPPORTED_FORMATS = {
    ".csv": ImportFormat.CSV,
    ".xlsx": ImportFormat.XLSX,
    ".xls": ImportFormat.XLS,
}
_OLE_COMPOUND_SIGNATURE = bytes.fromhex("D0CF11E0A1B11AE1")
_STORAGE_KEY_PATTERN = re.compile(r"^[0-9a-f]{32}\.(csv|xlsx|xls)$")
_CHUNK_SIZE = 64 * 1024
_MAX_XLSX_EXPANDED_BYTES = 50 * 1024 * 1024


@dataclass(frozen=True)
class StoredAllocationFile:
    source_role: AllocationSourceRole
    storage_key: str
    format: ImportFormat
    size_bytes: int
    sha256: str
    original_filename: str


class AllocationFileStorage:
    def __init__(self, directory: Path, max_upload_bytes: int) -> None:
        self.directory = directory
        self.max_upload_bytes = max_upload_bytes

    async def store(
        self,
        upload: UploadFile,
        *,
        source_role: AllocationSourceRole = AllocationSourceRole.DEPARTMENT,
    ) -> StoredAllocationFile:
        filename = self._safe_original_filename(upload.filename)
        suffix = Path(filename).suffix.lower()
        source_format = _SUPPORTED_FORMATS.get(suffix)
        if source_format is None:
            raise AllocationImportServiceError(
                415,
                "Unsupported allocation file type. Upload an XLSX, XLS, or CSV file.",
            )

        temporary_path: Path | None = None
        digest = hashlib.sha256()
        size = 0
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            temporary_path = self.directory / f".{uuid.uuid4().hex}.upload"
            with temporary_path.open("xb") as target:
                while True:
                    chunk = await upload.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > self.max_upload_bytes:
                        raise AllocationImportServiceError(
                            413,
                            "Allocation file exceeds the configured upload-size limit.",
                        )
                    digest.update(chunk)
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())

            if size == 0:
                raise AllocationImportServiceError(
                    422,
                    "The uploaded allocation file is empty.",
                )
            self._validate_content(temporary_path, source_format)

            storage_key = f"{uuid.uuid4().hex}{suffix}"
            final_path = self.directory / storage_key
            os.replace(temporary_path, final_path)
            temporary_path = None
            return StoredAllocationFile(
                source_role=source_role,
                storage_key=storage_key,
                format=source_format,
                size_bytes=size,
                sha256=digest.hexdigest(),
                original_filename=filename,
            )
        except AllocationImportServiceError:
            raise
        except OSError as exc:
            logger.error("Allocation file storage failed (%s)", type(exc).__name__)
            raise AllocationImportServiceError(
                503,
                "The allocation file could not be stored.",
            ) from exc
        finally:
            if temporary_path is not None:
                self._unlink_quietly(temporary_path)

    def resolve(self, storage_key: str) -> Path:
        if not _STORAGE_KEY_PATTERN.fullmatch(storage_key):
            raise AllocationImportServiceError(
                500,
                "The stored allocation-file reference is invalid.",
            )
        return self.directory / storage_key

    def delete(self, storage_key: str) -> None:
        path = self.resolve(storage_key)
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(
                "Allocation-file cleanup failed for a stored object (%s)",
                type(exc).__name__,
            )

    @staticmethod
    def _safe_original_filename(filename: str | None) -> str:
        if not filename or "\x00" in filename:
            raise AllocationImportServiceError(
                422,
                "A valid allocation filename is required.",
            )
        basename = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
        if not basename or len(basename) > 255:
            raise AllocationImportServiceError(
                422,
                "The allocation filename must be between 1 and 255 characters.",
            )
        return basename

    @classmethod
    def _validate_content(
        cls, path: Path, source_format: ImportFormat
    ) -> None:
        try:
            with path.open("rb") as source:
                signature = source.read(8)
            if source_format == ImportFormat.XLSX:
                cls._validate_xlsx(path)
            elif source_format == ImportFormat.XLS:
                if signature != _OLE_COMPOUND_SIGNATURE:
                    raise ValueError("Invalid XLS signature.")
            else:
                cls._validate_csv(path)
        except (
            OSError,
            ValueError,
            zipfile.BadZipFile,
            zipfile.LargeZipFile,
            csv.Error,
            NotImplementedError,
            RuntimeError,
        ) as exc:
            raise AllocationImportServiceError(
                422,
                "The file content does not match a valid XLSX, XLS, or CSV document.",
            ) from exc

    @staticmethod
    def _validate_xlsx(path: Path) -> None:
        with zipfile.ZipFile(path) as archive:
            names = set(archive.namelist())
            if (
                "[Content_Types].xml" not in names
                or "xl/workbook.xml" not in names
            ):
                raise ValueError("Required XLSX workbook entries are missing.")
            expanded_size = sum(info.file_size for info in archive.infolist())
            if expanded_size > _MAX_XLSX_EXPANDED_BYTES:
                raise ValueError("The XLSX expanded content exceeds its limit.")
            for info in archive.infolist():
                if info.compress_size == 0 and info.file_size > 0:
                    raise ValueError("Invalid XLSX compression metadata.")
                if (
                    info.compress_size > 0
                    and info.file_size / info.compress_size > 1000
                ):
                    raise ValueError("The XLSX compression ratio is excessive.")
            bad_file = archive.testzip()
            if bad_file is not None:
                raise ValueError("The XLSX archive contains corrupt data.")

    @staticmethod
    def _validate_csv(path: Path) -> None:
        raw = path.read_bytes()
        if b"\x00" in raw:
            raise ValueError("CSV content contains binary data.")
        decoded: str
        try:
            decoded = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            decoded = raw.decode("cp1252")

        rows = csv.reader(io.StringIO(decoded, newline=""), strict=True)
        if not any(row and any(cell.strip() for cell in row) for row in rows):
            raise ValueError("CSV content contains no records.")

    @staticmethod
    def _unlink_quietly(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning(
                "Temporary allocation-file cleanup failed (%s)",
                type(exc).__name__,
            )

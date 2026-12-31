"""Bounded, formula-safe Excel reader, template generator, and unrevealed exporter."""

from __future__ import annotations

import csv
import itertools
import zipfile
from collections.abc import Iterable, Mapping, Sequence
from io import BytesIO, StringIO
from pathlib import Path
from typing import NamedTuple, cast

import openpyxl
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.worksheet.worksheet import Worksheet

from backend.constants import (
    CHECK_IN_SPECS,
    COL_ADDRESS,
    COL_EMAIL,
    COL_NAME,
    COL_PHONE,
    DEFAULT_MISSING_PHONE_TEXT,
    EXPECTED_INPUT_HEADERS,
    MAX_EXCEL_FILE_BYTES,
    MAX_PARTICIPANTS,
    MAX_WORKSHEET_SCAN_COLS,
    MAX_WORKSHEET_SCAN_ROWS,
    MAX_XLSX_ARCHIVE_ENTRIES,
    MAX_XLSX_UNCOMPRESSED_BYTES,
    MIN_PARTICIPANTS,
    PAIRINGS_EXPORT_HEADERS,
    PAIRINGS_SHEET_NAME,
    PARTICIPANTS_DEFAULT_SHEET_NAME,
    UNREVEALED_EXPORT_HEADERS,
    UNREVEALED_SHEET_NAME,
    XLSX_ZIP_MAGIC_PREFIX,
    CheckInPurpose,
    DispatchExportLabel,
    ParticipantStatus,
)
from backend.models.domain import DrawManifest, ParticipantInput, UnrevealedExportRow
from backend.security.sanitize import (
    neutralize_formula_prefix,
    normalize_phone_number,
    sanitize_cell_text,
    validate_and_normalize_email,
)

_WORKBOOK_OPEN_ERRORS: tuple[type[Exception], ...] = (
    InvalidFileException,
    zipfile.BadZipFile,
    zipfile.LargeZipFile,
    OSError,
    EOFError,
    KeyError,
    ValueError,
    TypeError,
    IndexError,
    SyntaxError,
)


class ExcelValidationError(ValueError):
    """Raised when an input or unrevealed Excel file fails header or row validation."""

    def __init__(self, message: str, *, errors: list[str] | None = None) -> None:
        """Initialize a validation error with one or more row-level messages."""
        self.errors: list[str] = errors or [message]
        super().__init__(message)


class _NormalizedParticipantFields(NamedTuple):
    """Sanitized participant row fields prior to deterministic sorting and ID assignment."""

    name: str
    email: str
    address: str
    phone: str
    interests: str
    please_avoid: str


class _SourcedParticipantFields(NamedTuple):
    """Normalized participant fields associated with their pre-sort registration ID."""

    source_giver_id: str | None
    fields: _NormalizedParticipantFields


def _check_file_bounds(file_path: Path) -> None:
    """Raise ExcelValidationError if a workbook path or file size is invalid."""
    if not file_path.exists() or not file_path.is_file():
        msg = f"Excel file not found: '{file_path}'."
        raise ExcelValidationError(msg)
    size_bytes = file_path.stat().st_size
    if size_bytes > MAX_EXCEL_FILE_BYTES:
        msg = (
            f"Excel file size ({size_bytes} bytes) exceeds maximum allowed size "
            f"({MAX_EXCEL_FILE_BYTES} bytes)."
        )
        raise ExcelValidationError(msg)


def _inspect_xlsx_zip_bounds(raw_bytes: bytes, *, label: str = "Excel") -> None:
    """Reject empty, oversized, malformed, or excessively expanded XLSX archives.

    Raises:
        ExcelValidationError: If the archive or its entries exceed validation bounds.
    """
    if not raw_bytes:
        msg = f"Uploaded {label} file is empty."
        raise ExcelValidationError(msg)
    if len(raw_bytes) > MAX_EXCEL_FILE_BYTES:
        msg = (
            f"{label} file size ({len(raw_bytes)} bytes) exceeds maximum allowed size "
            f"({MAX_EXCEL_FILE_BYTES} bytes)."
        )
        raise ExcelValidationError(msg)

    try:
        with zipfile.ZipFile(BytesIO(raw_bytes), mode="r") as archive:
            entries = archive.infolist()
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, EOFError, ValueError) as exc:
        msg = f"Unable to open {label} workbook: {type(exc).__name__}."
        raise ExcelValidationError(msg) from exc

    if not entries or len(entries) > MAX_XLSX_ARCHIVE_ENTRIES:
        msg = (
            f"{label} workbook archive entry count ({len(entries)}) exceeds safe limit "
            f"({MAX_XLSX_ARCHIVE_ENTRIES})."
        )
        raise ExcelValidationError(msg)

    total_uncompressed = 0
    for info in entries:
        if info.file_size < 0:
            msg = f"{label} workbook contains an invalid negative archive entry size."
            raise ExcelValidationError(msg)
        total_uncompressed += info.file_size
        if total_uncompressed > MAX_XLSX_UNCOMPRESSED_BYTES:
            msg = (
                f"{label} workbook uncompressed XML size exceeds maximum allowed limit "
                f"({MAX_XLSX_UNCOMPRESSED_BYTES} bytes)."
            )
            raise ExcelValidationError(msg)


def _extract_header_tuple(row: tuple[object, ...], width: int) -> tuple[str, ...]:
    """Return a width-padded tuple of trimmed header text."""
    padded = list(row[:width]) + [None] * max(0, width - len(row))
    return tuple("" if cell is None else str(cell).strip() for cell in padded)


def _rows_as_objects(
    ws: object,
    *,
    max_rows: int = MAX_WORKSHEET_SCAN_ROWS,
    max_cols: int = MAX_WORKSHEET_SCAN_COLS,
) -> list[tuple[object, ...]]:
    """Return worksheet rows within configured row and column bounds.

    Raises:
        ExcelValidationError: If the bounded row count exceeds the configured maximum.
    """
    iter_rows_fn = getattr(ws, "iter_rows", None)
    if not callable(iter_rows_fn):
        return []
    row_stream = iter_rows_fn(values_only=True, max_col=max_cols)
    bounded = [
        tuple(itertools.islice(row, max_cols)) for row in itertools.islice(row_stream, max_rows + 1)
    ]
    if len(bounded) > max_rows:
        msg = f"Worksheet row count exceeds maximum scannable limit of {max_rows}."
        raise ExcelValidationError(msg)
    return bounded


def _select_input_worksheet(
    wb: openpyxl.Workbook,
    sheet_name: str | None,
) -> list[tuple[object, ...]]:
    """Select the requested or matching worksheet and return bounded row tuples.

    Raises:
        ExcelValidationError: If the named sheet or readable worksheet cannot be selected.
    """
    if sheet_name is not None:
        if sheet_name not in wb.sheetnames:
            msg = f"Worksheet '{sheet_name}' not found in workbook (available: {wb.sheetnames})."
            raise ExcelValidationError(msg)
        return _rows_as_objects(wb[sheet_name])

    active_ws = wb.active
    if active_ws is not None:
        active_rows = _rows_as_objects(active_ws)
        if active_rows and (
            _extract_header_tuple(active_rows[0], len(EXPECTED_INPUT_HEADERS))
            == EXPECTED_INPUT_HEADERS
        ):
            return active_rows

    for candidate_name in wb.sheetnames:
        candidate_rows = _rows_as_objects(wb[candidate_name])
        if candidate_rows and (
            _extract_header_tuple(candidate_rows[0], len(EXPECTED_INPUT_HEADERS))
            == EXPECTED_INPUT_HEADERS
        ):
            return candidate_rows

    if active_ws is not None:
        return _rows_as_objects(active_ws)
    msg = "Workbook contains no readable worksheets."
    raise ExcelValidationError(msg)


def _is_blank_value(value: object) -> bool:
    """Return whether a worksheet cell value is None or whitespace-only."""
    return value is None or str(value).strip() == ""


def _canonical_participant_name(name: str) -> str:
    """Return a normalized lowercase name used for duplicate-name checks."""
    return name.lstrip("'").strip().lower()


def _validate_participant_fields(
    *,
    raw_name: object,
    raw_email: object,
    raw_address: object,
    raw_phone: object,
    raw_interests: object,
    raw_avoid: object,
    row_num: int | None = None,
    require_phone: bool = False,
) -> tuple[_NormalizedParticipantFields, list[str]]:
    """Return normalized participant fields and accumulated validation errors.

    Raises:
        No documented exceptions; invalid input is represented in the returned error list.
    """
    errors: list[str] = []
    name = sanitize_cell_text(raw_name)
    interests = sanitize_cell_text(raw_interests)
    address = sanitize_cell_text(raw_address)
    please_avoid = sanitize_cell_text(raw_avoid)

    if not name:
        errors.append(
            f"Row {row_num}: missing required field '{COL_NAME}'."
            if row_num is not None
            else f"Missing required field '{COL_NAME}'."
        )
    if not address:
        errors.append(
            f"Row {row_num}: missing required field '{COL_ADDRESS}'."
            if row_num is not None
            else f"Missing required field '{COL_ADDRESS}'."
        )

    phone = ""
    if _is_blank_value(raw_phone) or str(raw_phone).strip() == DEFAULT_MISSING_PHONE_TEXT:
        if require_phone:
            errors.append(
                f"Row {row_num}: missing required field '{COL_PHONE}'."
                if row_num is not None
                else f"Missing required field '{COL_PHONE}'."
            )
        else:
            phone = DEFAULT_MISSING_PHONE_TEXT
    else:
        try:
            phone = normalize_phone_number(raw_phone)
            if require_phone and not phone.startswith("+"):
                errors.append("Phone Number must include a country code (for example, +91).")
        except ValueError as exc:
            errors.append(
                f"Row {row_num} ({COL_PHONE}): {exc}"
                if row_num is not None
                else f"Invalid {COL_PHONE}: {exc}"
            )

    email = ""
    if _is_blank_value(raw_email):
        errors.append(
            f"Row {row_num}: missing required field '{COL_EMAIL}'."
            if row_num is not None
            else f"Missing required field '{COL_EMAIL}'."
        )
    else:
        try:
            email = validate_and_normalize_email(raw_email)
        except ValueError as exc:
            errors.append(
                f"Row {row_num} ({COL_EMAIL}): {exc}"
                if row_num is not None
                else f"Invalid {COL_EMAIL}: {exc}"
            )

    return (
        _NormalizedParticipantFields(
            name=name,
            email=email,
            address=address,
            phone=phone,
            interests=interests,
            please_avoid=please_avoid,
        ),
        errors,
    )


def _participant_sort_key(record: _NormalizedParticipantFields) -> tuple[str, str]:
    """Return the canonical name and email tuple used for deterministic sorting."""
    return _canonical_participant_name(record.name), record.email


def _participant_from_fields(
    giver_id: str,
    record: _NormalizedParticipantFields,
) -> ParticipantInput:
    """Return a participant record assembled from an assigned giver ID and fields."""
    return ParticipantInput(
        giver_id=giver_id,
        name=record.name,
        email=record.email,
        address=record.address,
        phone=record.phone,
        interests=record.interests,
        please_avoid=record.please_avoid,
    )


def _build_sorted_participants(
    records: Sequence[_NormalizedParticipantFields],
) -> list[ParticipantInput]:
    """Sort normalized participant records deterministically and assign p_001..p_NNN IDs."""
    sorted_records = sorted(records, key=_participant_sort_key)
    return [
        _participant_from_fields(f"p_{idx:03d}", record)
        for idx, record in enumerate(sorted_records, start=1)
    ]


def _build_sorted_registration_records(
    records: Sequence[_SourcedParticipantFields],
) -> tuple[list[ParticipantInput], dict[str, str], dict[str | None, str]]:
    """Return sorted participants plus old-ID and source-ID remapping dictionaries."""
    sorted_records = sorted(records, key=lambda item: _participant_sort_key(item.fields))
    participants = [
        _participant_from_fields(f"p_{idx:03d}", record.fields)
        for idx, record in enumerate(sorted_records, start=1)
    ]
    old_to_new_giver_id_map: dict[str, str] = {}
    source_to_new_giver_id_map: dict[str | None, str] = {}
    for source_record, participant in zip(sorted_records, participants, strict=True):
        source_giver_id = source_record.source_giver_id
        if source_giver_id is not None:
            old_to_new_giver_id_map[source_giver_id] = participant.giver_id
        source_to_new_giver_id_map[source_giver_id] = participant.giver_id
    return participants, old_to_new_giver_id_map, source_to_new_giver_id_map


def read_participants_excel_bytes(
    raw_bytes: bytes,
    *,
    sheet_name: str | None = None,
) -> list[ParticipantInput]:
    """Return validated participants parsed from raw XLSX bytes.

    Raises:
        ExcelValidationError: If archive, worksheet, header, or participant validation fails.
    """
    _inspect_xlsx_zip_bounds(raw_bytes, label="Excel")

    try:
        wb = openpyxl.load_workbook(BytesIO(raw_bytes), read_only=True, data_only=False)
    except _WORKBOOK_OPEN_ERRORS as exc:
        msg = f"Unable to open Excel workbook: {type(exc).__name__}."
        raise ExcelValidationError(msg) from exc

    try:
        rows = _select_input_worksheet(wb, sheet_name)
    except ExcelValidationError:
        raise
    except _WORKBOOK_OPEN_ERRORS as exc:
        msg = f"Unable to read Excel worksheet XML: {type(exc).__name__}."
        raise ExcelValidationError(msg) from exc
    finally:
        wb.close()

    return _parse_participant_rows(rows)


def read_participants_csv_bytes(raw_bytes: bytes) -> list[ParticipantInput]:
    """Return validated participants parsed from UTF-8 CSV bytes.

    Raises:
        ExcelValidationError: If encoding, bounds, header, or participant validation fails.
    """
    if not raw_bytes:
        msg = "Uploaded CSV file is empty."
        raise ExcelValidationError(msg)
    if len(raw_bytes) > MAX_EXCEL_FILE_BYTES:
        msg = (
            f"CSV file size ({len(raw_bytes)} bytes) exceeds maximum allowed size "
            f"({MAX_EXCEL_FILE_BYTES} bytes)."
        )
        raise ExcelValidationError(msg)

    try:
        decoded = raw_bytes.decode("utf-8-sig")
        reader = csv.reader(StringIO(decoded))
        rows: list[tuple[object, ...]] = [
            tuple(row[:MAX_WORKSHEET_SCAN_COLS])
            for row in itertools.islice(reader, MAX_WORKSHEET_SCAN_ROWS + 1)
        ]
    except (UnicodeDecodeError, csv.Error, ValueError) as exc:
        msg = f"Unable to parse CSV file: {type(exc).__name__}."
        raise ExcelValidationError(msg) from exc

    if len(rows) > MAX_WORKSHEET_SCAN_ROWS:
        msg = f"CSV row count exceeds maximum scannable limit of {MAX_WORKSHEET_SCAN_ROWS}."
        raise ExcelValidationError(msg)

    return _parse_participant_rows(rows)


def read_participants_tabular_bytes(
    raw_bytes: bytes,
    *,
    filename: str = "",
    sheet_name: str | None = None,
) -> list[ParticipantInput]:
    """Return validated participants parsed from XLSX or CSV bytes.

    Raises:
        ExcelValidationError: If the selected format or participant data fails validation.
    """
    lower_name = filename.strip().lower()
    if lower_name.endswith(".csv") or (
        not raw_bytes.startswith(XLSX_ZIP_MAGIC_PREFIX) and not lower_name.endswith(".xlsx")
    ):
        return read_participants_csv_bytes(raw_bytes)
    return read_participants_excel_bytes(raw_bytes, sheet_name=sheet_name)


def read_participants_excel(
    file_path: Path,
    *,
    sheet_name: str | None = None,
) -> list[ParticipantInput]:
    """Return validated participants read from a combined XLSX or CSV file.

    Raises:
        ExcelValidationError: If the path, file bounds, format, or participant
            data fails validation.
    """
    _check_file_bounds(file_path)
    return read_participants_tabular_bytes(
        file_path.read_bytes(),
        filename=file_path.name,
        sheet_name=sheet_name,
    )


def _parse_participant_rows(rows: list[tuple[object, ...]]) -> list[ParticipantInput]:
    """Return sorted participants from tabular rows.

    Raises:
        ExcelValidationError: If headers, bounds, duplicates, required fields,
            or counts are invalid.
    """
    if not rows:
        msg = "Excel worksheet is empty; expected header row."
        raise ExcelValidationError(msg)

    header_width = len(EXPECTED_INPUT_HEADERS)
    actual_headers = _extract_header_tuple(rows[0], header_width)
    if actual_headers != EXPECTED_INPUT_HEADERS:
        msg = (
            f"Invalid worksheet header row: expected {list(EXPECTED_INPUT_HEADERS)}, "
            f"got {list(actual_headers)}."
        )
        raise ExcelValidationError(msg)

    row_errors: list[str] = []
    seen_names: dict[str, int] = {}
    seen_emails: dict[str, int] = {}
    raw_records: list[_NormalizedParticipantFields] = []

    for row_num, raw_row in enumerate(rows[1:], start=2):
        cells = list(raw_row[:header_width]) + [None] * max(0, header_width - len(raw_row))
        raw_name, raw_interests, raw_address, raw_phone, raw_email, raw_avoid = cells

        # Ignore formatted blank rows where both Name and Email-id are blank
        if _is_blank_value(raw_name) and _is_blank_value(raw_email):
            continue

        if len(raw_records) >= MAX_PARTICIPANTS:
            msg = f"Participant count exceeds maximum limit of {MAX_PARTICIPANTS}."
            raise ExcelValidationError(msg)

        normalized, field_errors = _validate_participant_fields(
            raw_name=raw_name,
            raw_email=raw_email,
            raw_address=raw_address,
            raw_phone=raw_phone,
            raw_interests=raw_interests,
            raw_avoid=raw_avoid,
            row_num=row_num,
        )
        row_errors.extend(field_errors)

        if normalized.name:
            canonical_name = _canonical_participant_name(normalized.name)
            if canonical_name in seen_names:
                first_seen = seen_names[canonical_name]
                row_errors.append(
                    f"Row {row_num}: duplicate {COL_NAME} '{normalized.name}' "
                    f"(first seen at Row {first_seen})."
                )
            else:
                seen_names[canonical_name] = row_num

        if normalized.email:
            if normalized.email in seen_emails:
                first_seen_email = seen_emails[normalized.email]
                row_errors.append(
                    f"Row {row_num}: duplicate {COL_EMAIL} '{normalized.email}' "
                    f"(first seen at Row {first_seen_email})."
                )
            else:
                seen_emails[normalized.email] = row_num

        raw_records.append(normalized)

    if row_errors:
        joined = "\n".join(row_errors)
        raise ExcelValidationError(f"Excel validation failed:\n{joined}", errors=row_errors)

    if len(raw_records) < MIN_PARTICIPANTS:
        msg = (
            f"At least {MIN_PARTICIPANTS} valid participants are required "
            f"(found {len(raw_records)})."
        )
        raise ExcelValidationError(msg)

    return _build_sorted_participants(raw_records)


def _participant_fields(participant: ParticipantInput) -> _NormalizedParticipantFields:
    """Return normalized field storage extracted from a participant record."""
    return _NormalizedParticipantFields(
        name=participant.name,
        email=participant.email,
        address=participant.address,
        phone=participant.phone,
        interests=participant.interests,
        please_avoid=participant.please_avoid,
    )


def _validate_registration_fields(
    *,
    name: str,
    email: str,
    address: str,
    phone: str,
    interests: str,
    please_avoid: str,
) -> _NormalizedParticipantFields:
    """Return normalized registration fields or raise the first aggregate validation error.

    Raises:
        ExcelValidationError: If required fields or registration field formats are invalid.
    """
    normalized, field_errors = _validate_participant_fields(
        raw_name=name,
        raw_email=email,
        raw_address=address,
        raw_phone=phone,
        raw_interests=interests,
        raw_avoid=please_avoid,
        row_num=None,
        require_phone=True,
    )
    if field_errors:
        raise ExcelValidationError(field_errors[0], errors=field_errors)
    return normalized


def _ensure_unique_registration_identity(
    existing: Sequence[ParticipantInput],
    *,
    name: str,
    email: str | None,
    exclude_giver_id: str | None = None,
) -> None:
    """Raise ExcelValidationError if name or email duplicates an existing registration.

    Raises:
        ExcelValidationError: If the canonical name or email is already registered.
    """
    canonical_name = _canonical_participant_name(name)
    for participant in existing:
        if participant.giver_id == exclude_giver_id:
            continue
        if _canonical_participant_name(participant.name) == canonical_name:
            msg = f"A participant with duplicate {COL_NAME} '{name}' is already registered."
            raise ExcelValidationError(msg)
        if email is not None and participant.email.lower() == email:
            msg = f"A participant with duplicate {COL_EMAIL} '{email}' is already registered."
            raise ExcelValidationError(msg)


def _sourced_participants(existing: Sequence[ParticipantInput]) -> list[_SourcedParticipantFields]:
    """Return registration records tagged with their existing giver IDs."""
    return [
        _SourcedParticipantFields(participant.giver_id, _participant_fields(participant))
        for participant in existing
    ]


def _find_registration(
    existing: Sequence[ParticipantInput],
    target_giver_id: str,
) -> tuple[int, ParticipantInput]:
    """Return a registration's index and record, or raise KeyError for an unknown ID.

    Raises:
        KeyError: If target_giver_id is not present in existing.
    """
    for index, participant in enumerate(existing):
        if participant.giver_id == target_giver_id:
            return index, participant
    raise KeyError(target_giver_id)


def validate_and_append_registration_with_map(
    existing: Sequence[ParticipantInput],
    *,
    name: str,
    email: str,
    address: str,
    phone: str = "",
    interests: str = "",
    please_avoid: str = "",
) -> tuple[list[ParticipantInput], dict[str, str], str]:
    """Return sorted records, old-to-new ID mappings, and the appended giver ID.

    Raises:
        ExcelValidationError: If the participant limit or registration fields are invalid.
    """
    if len(existing) >= MAX_PARTICIPANTS:
        msg = f"Participant count exceeds maximum limit of {MAX_PARTICIPANTS}."
        raise ExcelValidationError(msg)

    normalized = _validate_registration_fields(
        name=name,
        email=email,
        address=address,
        phone=phone,
        interests=interests,
        please_avoid=please_avoid,
    )
    _ensure_unique_registration_identity(
        existing,
        name=normalized.name,
        email=normalized.email,
    )

    records = _sourced_participants(existing)
    records.append(_SourcedParticipantFields(None, normalized))
    participants, old_to_new, source_to_new = _build_sorted_registration_records(records)
    return participants, old_to_new, source_to_new[None]


def validate_and_append_registration(
    existing: Sequence[ParticipantInput],
    *,
    name: str,
    email: str,
    address: str,
    phone: str = "",
    interests: str = "",
    please_avoid: str = "",
) -> list[ParticipantInput]:
    """Return sorted records after validating and appending a self-service registration.

    Raises:
        ExcelValidationError: If the participant limit or registration fields are invalid.
    """
    participants, _, _ = validate_and_append_registration_with_map(
        existing,
        name=name,
        email=email,
        address=address,
        phone=phone,
        interests=interests,
        please_avoid=please_avoid,
    )
    return participants


def validate_and_update_registration(
    existing: Sequence[ParticipantInput],
    *,
    target_giver_id: str,
    name: str,
    email: str,
    address: str,
    phone: str = "",
    interests: str = "",
    please_avoid: str = "",
) -> tuple[list[ParticipantInput], dict[str, str], ParticipantInput]:
    """Return sorted records, ID mappings, and the updated participant record.

    Raises:
        KeyError: If the target giver ID does not exist.
        ExcelValidationError: If fields or registration uniqueness are invalid.
    """
    target_index, target = _find_registration(existing, target_giver_id)
    normalized = _validate_registration_fields(
        name=name,
        email=email,
        address=address,
        phone=phone,
        interests=interests,
        please_avoid=please_avoid,
    )
    _ensure_unique_registration_identity(
        existing,
        name=normalized.name,
        email=normalized.email,
        exclude_giver_id=target_giver_id,
    )

    records = _sourced_participants(existing)
    records[target_index] = _SourcedParticipantFields(target.giver_id, normalized)
    participants, old_to_new, source_to_new = _build_sorted_registration_records(records)
    updated_giver_id = source_to_new[target.giver_id]
    updated = next(
        participant for participant in participants if participant.giver_id == updated_giver_id
    )
    return participants, old_to_new, updated


def validate_and_rename_registration(
    existing: Sequence[ParticipantInput],
    *,
    target_giver_id: str,
    name: str,
) -> tuple[list[ParticipantInput], dict[str, str], ParticipantInput]:
    """Return sorted records, ID mappings, and the renamed participant record.

    Raises:
        KeyError: If the target giver ID does not exist.
        ExcelValidationError: If the name is missing or duplicates another registration.
    """
    target_index, target = _find_registration(existing, target_giver_id)
    cleaned_name = sanitize_cell_text(name)
    if not cleaned_name:
        msg = f"Missing required field '{COL_NAME}'."
        raise ExcelValidationError(msg)

    _ensure_unique_registration_identity(
        existing,
        name=cleaned_name,
        email=None,
        exclude_giver_id=target_giver_id,
    )
    target_fields = _NormalizedParticipantFields(
        name=cleaned_name,
        email=target.email,
        address=target.address,
        phone=target.phone,
        interests=target.interests,
        please_avoid=target.please_avoid,
    )
    records = _sourced_participants(existing)
    records[target_index] = _SourcedParticipantFields(target.giver_id, target_fields)
    participants, old_to_new, source_to_new = _build_sorted_registration_records(records)
    renamed_giver_id = source_to_new[target.giver_id]
    renamed = next(
        participant for participant in participants if participant.giver_id == renamed_giver_id
    )
    return participants, old_to_new, renamed


def remove_and_reindex_registration(
    existing: Sequence[ParticipantInput],
    *,
    target_giver_id: str,
) -> tuple[list[ParticipantInput], dict[str, str], ParticipantInput]:
    """Return reindexed records, old-to-new ID mappings, and the removed record.

    Raises:
        KeyError: If the target giver ID does not exist.
    """
    target_index, removed = _find_registration(existing, target_giver_id)
    records = _sourced_participants(existing)
    del records[target_index]
    participants, old_to_new, _ = _build_sorted_registration_records(records)
    return participants, old_to_new, removed


def _write_safe_string_row(ws: Worksheet, row_index: int, values: tuple[str, ...]) -> None:
    """Write a row of strictly string-typed, formula-neutralized cells."""
    for col_index, raw_val in enumerate(values, start=1):
        safe_val = neutralize_formula_prefix(raw_val)
        cell = ws.cell(row=row_index, column=col_index)
        cell.data_type = "s"
        cell.value = safe_val


def _build_safe_workbook_bytes(
    *,
    sheet_title: str,
    headers: tuple[str, ...],
    rows: Iterable[tuple[str, ...]],
) -> bytes:
    """Build an in-memory .xlsx workbook with formula-neutralized string cells."""
    wb = openpyxl.Workbook()
    try:
        ws = wb.active
        if ws is None:
            ws = wb.create_sheet(title=sheet_title)
        else:
            ws.title = sheet_title

        _write_safe_string_row(ws, 1, headers)
        for row_idx, row_values in enumerate(rows, start=2):
            _write_safe_string_row(ws, row_idx, row_values)

        buffer = BytesIO()
        wb.save(buffer)
        return buffer.getvalue()
    finally:
        wb.close()


def export_registrations_excel_bytes(participants: Sequence[ParticipantInput]) -> bytes:
    """Export collected participant registrations to a standard .xlsx workbook."""
    return _build_safe_workbook_bytes(
        sheet_title=PARTICIPANTS_DEFAULT_SHEET_NAME,
        headers=EXPECTED_INPUT_HEADERS,
        rows=(
            (p.name, p.interests, p.address, p.phone, p.email, p.please_avoid) for p in participants
        ),
    )


def generate_sample_template_bytes() -> bytes:
    """Generate a clean sample .xlsx input workbook with the exact required headers."""
    return _build_safe_workbook_bytes(
        sheet_title=PARTICIPANTS_DEFAULT_SHEET_NAME,
        headers=EXPECTED_INPUT_HEADERS,
        rows=(
            (
                "johndoe",
                "Books, desk plants",
                "101 Sample Street, Building A",
                "9876543210",
                "johndoe@example.com",
                "Strong fragrances",
            ),
        ),
    )


def export_unrevealed_excel_bytes(
    manifest: DrawManifest,
    *,
    include_fallback_sent: bool = False,
) -> bytes:
    """Export unrevealed participant metadata (.xlsx) with zero recipient spoilers."""
    allowed_statuses = (
        {ParticipantStatus.PENDING, ParticipantStatus.FALLBACK_SENT}
        if include_fallback_sent
        else {ParticipantStatus.PENDING}
    )
    return _build_safe_workbook_bytes(
        sheet_title=UNREVEALED_SHEET_NAME,
        headers=UNREVEALED_EXPORT_HEADERS,
        rows=(
            (
                entry.giver_id,
                entry.giver_name,
                entry.giver_email,
                entry.status.value,
                manifest.draw_id,
            )
            for entry in manifest.entries
            if entry.status in allowed_statuses
        ),
    )


def export_check_in_excel_bytes(
    manifest: DrawManifest, purpose: CheckInPurpose = CheckInPurpose.DISPATCH
) -> bytes:
    """Return an XLSX export of participants without a positive check-in answer.

    Raises:
        KeyError: If purpose is not a configured check-in purpose.
    """
    spec = CHECK_IN_SPECS[purpose]
    answers = [cast(bool | None, getattr(entry, spec.status_attr)) for entry in manifest.entries]
    return _build_safe_workbook_bytes(
        sheet_title=spec.export_sheet_name,
        headers=spec.export_headers,
        rows=(
            (
                entry.giver_id,
                entry.giver_name,
                entry.giver_email,
                entry.status.value,
                (
                    DispatchExportLabel.NO.value
                    if answer is False
                    else DispatchExportLabel.UNANSWERED.value
                ),
                manifest.draw_id,
            )
            for entry, answer in zip(manifest.entries, answers, strict=True)
            if answer is not True
        ),
    )


def export_undispatched_excel_bytes(manifest: DrawManifest) -> bytes:
    """Export participants who have not yet confirmed gift dispatch (.xlsx, zero spoilers)."""
    return export_check_in_excel_bytes(manifest, CheckInPurpose.DISPATCH)


def export_unreceived_excel_bytes(manifest: DrawManifest) -> bytes:
    """Export participants who have not yet confirmed gift receipt (.xlsx, zero spoilers)."""
    return export_check_in_excel_bytes(manifest, CheckInPurpose.RECEIPT)


def export_pairings_excel_bytes(
    manifest: DrawManifest,
    pairings_by_giver_id: Mapping[str, str],
) -> bytes:
    """Export full Santa -> Recipient pairings (.xlsx) for the Reveal Day game."""
    return _build_safe_workbook_bytes(
        sheet_title=PAIRINGS_SHEET_NAME,
        headers=PAIRINGS_EXPORT_HEADERS,
        rows=(
            (
                entry.giver_id,
                entry.giver_name,
                entry.giver_email,
                pairings_by_giver_id.get(entry.giver_id, ""),
                entry.status.value,
                manifest.draw_id,
            )
            for entry in manifest.entries
        ),
    )


def read_unrevealed_excel(file_path: Path) -> list[UnrevealedExportRow]:
    """Return validated unrevealed rows read from a downloaded XLSX file.

    Raises:
        ExcelValidationError: If file, archive, header, status, or row metadata is invalid.
    """
    _check_file_bounds(file_path)
    raw_bytes = file_path.read_bytes()
    _inspect_xlsx_zip_bounds(raw_bytes, label="Unrevealed Excel")

    try:
        wb = openpyxl.load_workbook(BytesIO(raw_bytes), read_only=True, data_only=False)
    except _WORKBOOK_OPEN_ERRORS as exc:
        msg = f"Unable to open unrevealed Excel workbook: {type(exc).__name__}."
        raise ExcelValidationError(msg) from exc

    try:
        ws = wb[UNREVEALED_SHEET_NAME] if UNREVEALED_SHEET_NAME in wb.sheetnames else wb.active
        if ws is None:
            msg = "Unrevealed Excel workbook has no readable worksheet."
            raise ExcelValidationError(msg)
        rows = _rows_as_objects(ws)
    except ExcelValidationError:
        raise
    except _WORKBOOK_OPEN_ERRORS as exc:
        msg = f"Unable to read unrevealed Excel worksheet XML: {type(exc).__name__}."
        raise ExcelValidationError(msg) from exc
    finally:
        wb.close()

    if not rows:
        msg = "Unrevealed Excel worksheet is empty."
        raise ExcelValidationError(msg)

    header_width = len(UNREVEALED_EXPORT_HEADERS)
    actual_headers = _extract_header_tuple(rows[0], header_width)
    if actual_headers != UNREVEALED_EXPORT_HEADERS:
        msg = (
            f"Invalid unrevealed worksheet headers: expected {list(UNREVEALED_EXPORT_HEADERS)}, "
            f"got {list(actual_headers)}."
        )
        raise ExcelValidationError(msg)

    results: list[UnrevealedExportRow] = []
    errors: list[str] = []

    for row_num, raw_row in enumerate(rows[1:], start=2):
        cells = list(raw_row[:header_width]) + [None] * max(0, header_width - len(raw_row))
        raw_gid, raw_name, raw_email, raw_status, raw_draw_id = cells
        if _is_blank_value(raw_gid) and _is_blank_value(raw_email):
            continue

        if len(results) >= MAX_PARTICIPANTS:
            msg = f"Unrevealed row count exceeds maximum limit of {MAX_PARTICIPANTS}."
            raise ExcelValidationError(msg)

        giver_id = sanitize_cell_text(raw_gid).lstrip("'")
        name = sanitize_cell_text(raw_name)
        draw_id = sanitize_cell_text(raw_draw_id).lstrip("'")
        status_str = sanitize_cell_text(raw_status).lstrip("'")

        try:
            email = validate_and_normalize_email(raw_email)
        except ValueError as exc:
            errors.append(f"Row {row_num}: {exc}")
            continue

        try:
            status = ParticipantStatus(status_str)
        except ValueError:
            errors.append(f"Row {row_num}: invalid status '{status_str}'.")
            continue

        if not giver_id or not name or not draw_id:
            errors.append(f"Row {row_num}: missing required unrevealed export metadata.")
            continue

        results.append(
            UnrevealedExportRow(
                giver_id=giver_id,
                name=name,
                email=email,
                status=status,
                draw_id=draw_id,
            )
        )

    if errors:
        raise ExcelValidationError("\n".join(errors), errors=errors)

    return results

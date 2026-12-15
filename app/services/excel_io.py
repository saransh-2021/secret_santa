"""Bounded, formula-safe Excel reader, template generator, and unrevealed exporter."""

from __future__ import annotations

from collections.abc import Mapping
from io import BytesIO
from pathlib import Path

import openpyxl
from openpyxl.worksheet.worksheet import Worksheet

from app.constants import (
    COL_ADDRESS,
    COL_EMAIL,
    COL_NAME,
    COL_PHONE,
    DEFAULT_MISSING_PHONE_TEXT,
    EXPECTED_INPUT_HEADERS,
    MAX_EXCEL_FILE_BYTES,
    MAX_PARTICIPANTS,
    MIN_PARTICIPANTS,
    PAIRINGS_EXPORT_HEADERS,
    PAIRINGS_SHEET_NAME,
    PARTICIPANTS_DEFAULT_SHEET_NAME,
    UNDISPATCHED_EXPORT_HEADERS,
    UNDISPATCHED_SHEET_NAME,
    UNREVEALED_EXPORT_HEADERS,
    UNREVEALED_SHEET_NAME,
    ParticipantStatus,
)
from app.models.domain import DrawManifest, ParticipantInput, UnrevealedExportRow
from app.security.sanitize import (
    neutralize_formula_prefix,
    normalize_phone_number,
    sanitize_cell_text,
    validate_and_normalize_email,
)


class ExcelValidationError(ValueError):
    """Raised when an input or unrevealed Excel file fails header or row validation."""

    def __init__(self, message: str, *, errors: list[str] | None = None) -> None:
        self.errors: list[str] = errors or [message]
        super().__init__(message)


def _check_file_bounds(file_path: Path) -> None:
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


def _extract_header_tuple(row: tuple[object, ...], width: int) -> tuple[str, ...]:
    padded = list(row[:width]) + [None] * max(0, width - len(row))
    return tuple("" if cell is None else str(cell).strip() for cell in padded)


def _rows_as_objects(ws: object) -> list[tuple[object, ...]]:
    iter_rows_fn = getattr(ws, "iter_rows", None)
    if not callable(iter_rows_fn):
        return []
    return [tuple(row) for row in iter_rows_fn(values_only=True)]


def _select_input_worksheet(
    wb: openpyxl.Workbook,
    sheet_name: str | None,
) -> list[tuple[object, ...]]:
    """Select requested or matching worksheet and materialize bounded rows."""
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
    return value is None or str(value).strip() == ""


def read_participants_excel(
    file_path: Path,
    *,
    sheet_name: str | None = None,
) -> list[ParticipantInput]:
    """Read and validate participant records from a single combined Excel worksheet."""
    _check_file_bounds(file_path)

    try:
        wb = openpyxl.load_workbook(file_path, read_only=True, data_only=False)
    except Exception as exc:
        msg = f"Unable to open Excel workbook: {type(exc).__name__}."
        raise ExcelValidationError(msg) from exc

    try:
        rows = _select_input_worksheet(wb, sheet_name)
    finally:
        wb.close()

    if not rows:
        msg = "Excel worksheet is empty; expected header row."
        raise ExcelValidationError(msg)

    actual_headers = _extract_header_tuple(rows[0], len(EXPECTED_INPUT_HEADERS))
    if actual_headers != EXPECTED_INPUT_HEADERS:
        msg = (
            f"Invalid worksheet header row: expected {list(EXPECTED_INPUT_HEADERS)}, "
            f"got {list(actual_headers)}."
        )
        raise ExcelValidationError(msg)

    row_errors: list[str] = []
    seen_names: dict[str, int] = {}
    seen_emails: dict[str, int] = {}
    raw_records: list[tuple[str, str, str, str, str, str]] = []

    for row_num, raw_row in enumerate(rows[1:], start=2):
        cells = list(raw_row[:6]) + [None] * max(0, 6 - len(raw_row))
        raw_name, raw_interests, raw_address, raw_phone, raw_email, raw_avoid = cells

        # Ignore formatted blank rows where both Name and Email-id are blank
        if _is_blank_value(raw_name) and _is_blank_value(raw_email):
            continue

        if len(raw_records) >= MAX_PARTICIPANTS:
            msg = f"Participant count exceeds maximum limit of {MAX_PARTICIPANTS}."
            raise ExcelValidationError(msg)

        name = sanitize_cell_text(raw_name)
        interests = sanitize_cell_text(raw_interests)
        address = sanitize_cell_text(raw_address)
        please_avoid = sanitize_cell_text(raw_avoid)

        if not name:
            row_errors.append(f"Row {row_num}: missing required field '{COL_NAME}'.")
        if not address:
            row_errors.append(f"Row {row_num}: missing required field '{COL_ADDRESS}'.")

        phone = ""
        if _is_blank_value(raw_phone):
            phone = DEFAULT_MISSING_PHONE_TEXT
        else:
            try:
                phone = normalize_phone_number(raw_phone)
            except ValueError as exc:
                row_errors.append(f"Row {row_num} ({COL_PHONE}): {exc}")

        email = ""
        if _is_blank_value(raw_email):
            row_errors.append(f"Row {row_num}: missing required field '{COL_EMAIL}'.")
        else:
            try:
                email = validate_and_normalize_email(raw_email)
            except ValueError as exc:
                row_errors.append(f"Row {row_num} ({COL_EMAIL}): {exc}")

        if name:
            canonical_name = name.lstrip("'").strip().lower()
            if canonical_name in seen_names:
                first_seen = seen_names[canonical_name]
                row_errors.append(
                    f"Row {row_num}: duplicate {COL_NAME} '{name}' "
                    f"(first seen at Row {first_seen})."
                )
            else:
                seen_names[canonical_name] = row_num

        if email:
            if email in seen_emails:
                first_seen_email = seen_emails[email]
                row_errors.append(
                    f"Row {row_num}: duplicate {COL_EMAIL} '{email}' "
                    f"(first seen at Row {first_seen_email})."
                )
            else:
                seen_emails[email] = row_num

        raw_records.append((name, email, address, phone, interests, please_avoid))

    if row_errors:
        joined = "\n".join(row_errors)
        raise ExcelValidationError(f"Excel validation failed:\n{joined}", errors=row_errors)

    if len(raw_records) < MIN_PARTICIPANTS:
        msg = (
            f"At least {MIN_PARTICIPANTS} valid participants are required "
            f"(found {len(raw_records)})."
        )
        raise ExcelValidationError(msg)

    raw_records.sort(key=lambda item: (item[0].lstrip("'").lower(), item[1]))
    participants = [
        ParticipantInput(
            giver_id=f"p_{idx:03d}",
            name=rec[0],
            email=rec[1],
            address=rec[2],
            phone=rec[3],
            interests=rec[4],
            please_avoid=rec[5],
        )
        for idx, rec in enumerate(raw_records, start=1)
    ]
    return participants


def _write_safe_string_row(ws: Worksheet, row_index: int, values: tuple[str, ...]) -> None:
    """Write a row of strictly string-typed, formula-neutralized cells."""
    for col_index, raw_val in enumerate(values, start=1):
        safe_val = neutralize_formula_prefix(raw_val)
        cell = ws.cell(row=row_index, column=col_index)
        cell.data_type = "s"
        cell.value = safe_val


def generate_sample_template_bytes() -> bytes:
    """Generate a clean sample .xlsx input workbook with the exact required headers."""
    wb = openpyxl.Workbook()
    ws = wb.active
    if ws is None:
        ws = wb.create_sheet(title=PARTICIPANTS_DEFAULT_SHEET_NAME)
    else:
        ws.title = PARTICIPANTS_DEFAULT_SHEET_NAME

    _write_safe_string_row(ws, 1, EXPECTED_INPUT_HEADERS)
    _write_safe_string_row(
        ws,
        2,
        (
            "johndoe",
            "Books, desk plants",
            "101 Sample Street, Building A",
            "9876543210",
            "johndoe@example.com",
            "Strong fragrances",
        ),
    )

    buffer = BytesIO()
    wb.save(buffer)
    wb.close()
    return buffer.getvalue()


def export_undispatched_excel_bytes(manifest: DrawManifest) -> bytes:
    """Export participants who have not confirmed dispatch, without recipient details."""
    workbook = openpyxl.Workbook()
    worksheet = workbook.active
    if worksheet is None:
        worksheet = workbook.create_sheet(title=UNDISPATCHED_SHEET_NAME)
    else:
        worksheet.title = UNDISPATCHED_SHEET_NAME
    _write_safe_string_row(worksheet, 1, UNDISPATCHED_EXPORT_HEADERS)
    row_index = 2
    for entry in manifest.entries:
        if entry.dispatched is True:
            continue
        _write_safe_string_row(
            worksheet,
            row_index,
            (
                entry.giver_id,
                entry.giver_name,
                entry.giver_email,
                entry.status.value,
                "NO" if entry.dispatched is False else "UNANSWERED",
                manifest.draw_id,
            ),
        )
        row_index += 1
    buffer = BytesIO()
    workbook.save(buffer)
    workbook.close()
    return buffer.getvalue()


def export_unrevealed_excel_bytes(
    manifest: DrawManifest,
    *,
    include_fallback_sent: bool = False,
) -> bytes:
    """Export unrevealed participant metadata (.xlsx) with zero recipient spoilers."""
    wb = openpyxl.Workbook()
    ws = wb.active
    if ws is None:
        ws = wb.create_sheet(title=UNREVEALED_SHEET_NAME)
    else:
        ws.title = UNREVEALED_SHEET_NAME

    _write_safe_string_row(ws, 1, UNREVEALED_EXPORT_HEADERS)

    allowed_statuses = (
        {ParticipantStatus.PENDING, ParticipantStatus.FALLBACK_SENT}
        if include_fallback_sent
        else {ParticipantStatus.PENDING}
    )

    row_idx = 2
    for entry in manifest.entries:
        if entry.status in allowed_statuses:
            _write_safe_string_row(
                ws,
                row_idx,
                (
                    entry.giver_id,
                    entry.giver_name,
                    entry.giver_email,
                    entry.status.value,
                    manifest.draw_id,
                ),
            )
            row_idx += 1

    buffer = BytesIO()
    wb.save(buffer)
    wb.close()
    return buffer.getvalue()


def export_pairings_excel_bytes(
    manifest: DrawManifest,
    pairings_by_giver_id: Mapping[str, str],
) -> bytes:
    """Export full Santa -> Recipient pairings (.xlsx) for the Reveal Day game."""
    wb = openpyxl.Workbook()
    ws = wb.active
    if ws is None:
        ws = wb.create_sheet(title=PAIRINGS_SHEET_NAME)
    else:
        ws.title = PAIRINGS_SHEET_NAME

    _write_safe_string_row(ws, 1, PAIRINGS_EXPORT_HEADERS)

    for row_idx, entry in enumerate(manifest.entries, start=2):
        recipient_name = pairings_by_giver_id.get(entry.giver_id, "")
        _write_safe_string_row(
            ws,
            row_idx,
            (
                entry.giver_id,
                entry.giver_name,
                entry.giver_email,
                recipient_name,
                entry.status.value,
                manifest.draw_id,
            ),
        )

    buffer = BytesIO()
    wb.save(buffer)
    wb.close()
    return buffer.getvalue()


def read_unrevealed_excel(file_path: Path) -> list[UnrevealedExportRow]:
    """Read and validate the downloaded unrevealed .xlsx file for targeted fallback runs."""
    _check_file_bounds(file_path)

    try:
        wb = openpyxl.load_workbook(file_path, read_only=True, data_only=False)
    except Exception as exc:
        msg = f"Unable to open unrevealed Excel workbook: {type(exc).__name__}."
        raise ExcelValidationError(msg) from exc

    try:
        ws = wb[UNREVEALED_SHEET_NAME] if UNREVEALED_SHEET_NAME in wb.sheetnames else wb.active
        if ws is None:
            msg = "Unrevealed Excel workbook has no readable worksheet."
            raise ExcelValidationError(msg)
        rows = _rows_as_objects(ws)
    finally:
        wb.close()

    if not rows:
        msg = "Unrevealed Excel worksheet is empty."
        raise ExcelValidationError(msg)

    actual_headers = _extract_header_tuple(rows[0], len(UNREVEALED_EXPORT_HEADERS))
    if actual_headers != UNREVEALED_EXPORT_HEADERS:
        msg = (
            f"Invalid unrevealed worksheet headers: expected {list(UNREVEALED_EXPORT_HEADERS)}, "
            f"got {list(actual_headers)}."
        )
        raise ExcelValidationError(msg)

    results: list[UnrevealedExportRow] = []
    errors: list[str] = []

    for row_num, raw_row in enumerate(rows[1:], start=2):
        cells = list(raw_row[:5]) + [None] * max(0, 5 - len(raw_row))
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

"""TDD tests for Excel input/export parsing, normalization, and formula-injection sanitization."""

from __future__ import annotations

import zipfile
from io import BytesIO
from pathlib import Path

import openpyxl
import pytest

from backend.constants import (
    DEFAULT_MISSING_PHONE_TEXT,
    EXPECTED_INPUT_HEADERS,
    MAX_EXCEL_FILE_BYTES,
    MAX_WORKSHEET_SCAN_ROWS,
    MAX_XLSX_ARCHIVE_ENTRIES,
    PAIRINGS_EXPORT_HEADERS,
    UNREVEALED_EXPORT_HEADERS,
    AppEnv,
    ParticipantStatus,
)
from backend.models.domain import (
    DrawManifest,
    EncryptedBlob,
    EncryptedEntry,
    ProofReport,
    compute_manifest_hash,
)
from backend.security.sanitize import (
    neutralize_formula_prefix,
    normalize_phone_number,
    validate_and_normalize_email,
)
from backend.services.excel_io import (
    ExcelValidationError,
    export_pairings_excel_bytes,
    export_registrations_excel_bytes,
    export_unrevealed_excel_bytes,
    generate_sample_template_bytes,
    read_participants_csv_bytes,
    read_participants_excel,
    read_participants_excel_bytes,
    read_participants_tabular_bytes,
    read_unrevealed_excel,
    validate_and_append_registration,
)


def _write_workbook(
    path: Path,
    headers: tuple[str, ...],
    rows: list[list[object]],
    sheet_name: str = "Participants",
) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = sheet_name
    ws.append(list(headers))
    for row in rows:
        ws.append(row)
    wb.save(path)
    wb.close()
    return path


def test_phone_normalization_handles_int_float_and_rejects_formulas() -> None:
    """Normalize integer, float .0, and spaced phone numbers while rejecting non-phone payloads."""
    assert normalize_phone_number(9876543210) == "9876543210"
    assert normalize_phone_number(9876543210.0) == "9876543210"
    assert normalize_phone_number("  9876543210.0  ") == "9876543210"
    assert normalize_phone_number("+91 98765-43210") == "+91 98765-43210"
    assert normalize_phone_number("'+91 98765-43210") == "+91 98765-43210"

    for invalid in ("", "123", "=CMD|' /C calc'!A0", "+SUM(A1:A2)", "abc-def-ghij"):
        with pytest.raises(ValueError, match="Phone Number"):
            normalize_phone_number(invalid)


def test_email_validation_blocks_crlf_and_malformed_addresses() -> None:
    """Normalize valid emails to lowercase and reject header injection or malformed strings."""
    assert validate_and_normalize_email("  JohnDoe@Example.COM ") == "johndoe@example.com"
    for bad in (
        "",
        "not-an-email",
        "johndoe@example.com\r\nBcc:evil@example.com",
        "johndoe@example.com\nSubject:injected",
        "john doe@example.com",
    ):
        with pytest.raises(ValueError, match="Email-id"):
            validate_and_normalize_email(bad)


def test_formula_neutralization_handles_all_dangerous_prefixes() -> None:
    """Neutralize =, +, -, @, tab, and CR prefixes on untrusted spreadsheet strings."""
    for payload in (
        "=CMD|' /C calc'!A0",
        "+SUM(1,2)",
        "-2+3",
        "@SUM(A1:A5)",
        "\t=1+1",
        "\r=1+1",
    ):
        safe = neutralize_formula_prefix(payload)
        assert safe.startswith("'")
        assert not safe.startswith(("=", "+", "-", "@", "\t", "\r"))

    assert neutralize_formula_prefix("Books and coffee") == "Books and coffee"
    assert neutralize_formula_prefix("'=already_escaped") == "'=already_escaped"


def test_read_participants_excel_parses_optional_hints_and_ignores_trailing_blanks(
    tmp_path: Path,
) -> None:
    """Parse valid sheet with optional fields, missing phone fallback, and 25 trailing blanks."""
    rows: list[list[object]] = [
        [
            "johndoe",
            "Sci-fi books, dark chocolate",
            "101 Oak Street, Floor 2",
            9876543210.0,
            "johndoe@example.com",
            "Perfumes",
        ],
        [
            "janedoe",
            None,
            "202 Pine Avenue, Apt 4B",
            None,
            "janedoe@example.com",
            None,
        ],
        [
            "alexroe",
            "Board games",
            "303 Cedar Lane",
            " 9988776655.0 ",
            "alexroe@example.com",
            "",
        ],
        [
            "samroe",
            "Puzzles",
            "404 Birch Road",
            "   ",
            "samroe@example.com",
            "",
        ],
    ]
    # Append 25 trailing blank formatted rows (Name and Email-id both blank)
    rows.extend([[None, None, None, None, None, None] for _ in range(20)])
    rows.extend([["   ", "  ", "", None, "   ", None] for _ in range(5)])

    xlsx_path = _write_workbook(tmp_path / "team.xlsx", EXPECTED_INPUT_HEADERS, rows)
    participants = read_participants_excel(xlsx_path)

    assert len(participants) == 4
    by_email = {p.email: p for p in participants}
    assert by_email["johndoe@example.com"].phone == "9876543210"
    assert by_email["johndoe@example.com"].interests == "Sci-fi books, dark chocolate"
    assert by_email["johndoe@example.com"].please_avoid == "Perfumes"

    assert DEFAULT_MISSING_PHONE_TEXT == "ask the admins for the contact number"
    assert by_email["janedoe@example.com"].phone == "ask the admins for the contact number"
    assert by_email["janedoe@example.com"].interests == ""
    assert by_email["janedoe@example.com"].please_avoid == ""

    assert by_email["alexroe@example.com"].phone == "9988776655"
    assert by_email["samroe@example.com"].phone == "ask the admins for the contact number"


def test_read_participants_excel_fails_fast_with_row_level_errors(tmp_path: Path) -> None:
    """Missing required fields, malformed phone, and duplicates report exact 1-based row numbers."""
    rows: list[list[object]] = [
        ["johndoe", "", "101 Oak St", 9876543210, "johndoe@example.com", ""],
        ["janedoe", "", "", 9876543211, "janedoe@example.com", ""],  # Row 3 missing Address
        ["alexroe", "", "303 Cedar", "123", "alexroe@example.com", ""],  # Row 4 invalid Phone
        ["JOHNDOE", "", "404 Birch", 9876543213, "other@example.com", ""],  # Row 5 duplicate Name
        ["samroe", "", "505 Elm", 9876543214, "johndoe@example.com", ""],  # Row 6 duplicate Email
        ["patroe", "", "606 Maple", 9876543215, None, ""],  # Row 7 missing Email-id
    ]
    xlsx_path = _write_workbook(tmp_path / "invalid.xlsx", EXPECTED_INPUT_HEADERS, rows)

    with pytest.raises(ExcelValidationError) as exc_info:
        read_participants_excel(xlsx_path)

    message = str(exc_info.value)
    assert "Row 3" in message
    assert "Address" in message
    assert "Row 4" in message
    assert "Phone Number" in message
    assert "Row 5" in message
    assert "Row 6" in message
    assert "Row 7" in message
    assert "Email-id" in message


def test_read_participants_excel_rejects_wrong_headers_and_oversized_files(
    tmp_path: Path,
) -> None:
    """Reject mismatched headers and files exceeding MAX_EXCEL_FILE_BYTES."""
    bad_headers = ("Full Name", "Hobby", "Street", "Mobile", "Mail", "Avoid")
    bad_path = _write_workbook(
        tmp_path / "bad_headers.xlsx",
        bad_headers,
        [["johndoe", "", "Addr", 9876543210, "johndoe@example.com", ""]],
    )
    with pytest.raises(ExcelValidationError, match="header"):
        read_participants_excel(bad_path)

    huge_path = tmp_path / "huge.xlsx"
    huge_path.write_bytes(b"0" * (MAX_EXCEL_FILE_BYTES + 1))
    with pytest.raises(ExcelValidationError, match="size"):
        read_participants_excel(huge_path)


def test_formula_injection_neutralized_on_read_and_unrevealed_export(tmp_path: Path) -> None:
    """Neutralize spreadsheet formulas both during participant import and unrevealed export."""
    rows: list[list[object]] = [
        [
            "=johndoe",
            "+Desk gadgets",
            "@101 Evil Formula Ave",
            9876543210,
            "johndoe@example.com",
            "-Sharp items",
        ],
        [
            "janedoe",
            "Tea",
            "202 Safe Street",
            9876543211,
            "janedoe@example.com",
            "",
        ],
    ]
    xlsx_path = _write_workbook(tmp_path / "formulas.xlsx", EXPECTED_INPUT_HEADERS, rows)
    participants = read_participants_excel(xlsx_path)
    p_map = {p.email: p for p in participants}
    p_john = p_map["johndoe@example.com"]
    assert p_john.name.startswith("'")
    assert p_john.interests.startswith("'")
    assert p_john.address.startswith("'")
    assert p_john.please_avoid.startswith("'")

    # Construct manifest with a dangerous-looking giver_name to test export sanitization too
    entries = [
        EncryptedEntry(
            giver_id="p_001",
            giver_name="=EvilFormulaName",
            giver_email="johndoe@example.com",
            user_encrypted_blob=EncryptedBlob(
                salt_hex="11" * 16, nonce_hex="22" * 12, ciphertext_hex="33" * 32
            ),
            fallback_encrypted_blob=EncryptedBlob(
                salt_hex="44" * 16, nonce_hex="55" * 12, ciphertext_hex="66" * 32
            ),
            commitment_salt_hex="77" * 16,
            match_commitment_hash="88" * 32,
            status=ParticipantStatus.PENDING,
        ),
        EncryptedEntry(
            giver_id="p_002",
            giver_name="janedoe",
            giver_email="janedoe@example.com",
            user_encrypted_blob=EncryptedBlob(
                salt_hex="99" * 16, nonce_hex="aa" * 12, ciphertext_hex="bb" * 32
            ),
            fallback_encrypted_blob=EncryptedBlob(
                salt_hex="cc" * 16, nonce_hex="dd" * 12, ciphertext_hex="ee" * 32
            ),
            commitment_salt_hex="ff" * 16,
            match_commitment_hash="12" * 32,
            status=ParticipantStatus.REVEALED,
            reveal_count=1,
        ),
    ]
    proof = ProofReport(
        participant_count=2,
        bijection_verified=True,
        zero_self_matches=True,
        zero_mutual_swaps=True,
        single_cycle_verified=True,
        cycle_length=2,
        user_pin_decrypt_verified=True,
        fallback_key_decrypt_verified=True,
        commitment_hashes_verified=True,
        verified_at="2026-12-11T00:00:00+00:00",
    )
    manifest = DrawManifest(
        draw_id="draw-exp-1",
        environment=AppEnv.TEST,
        created_at="2026-12-11T00:00:00+00:00",
        event_title="Secret Santa 2026",
        budget_label="Rs 500/-",
        dispatch_date_label="Dec 15th",
        reveal_date_label="Dec 22nd",
        proof_report=proof,
        entries=entries,
        manifest_hash=compute_manifest_hash(
            draw_id="draw-exp-1",
            environment=AppEnv.TEST,
            created_at="2026-12-11T00:00:00+00:00",
            entries=entries,
        ),
    )

    exported_bytes = export_unrevealed_excel_bytes(manifest)
    wb_exp = openpyxl.load_workbook(BytesIO(exported_bytes), data_only=False)
    ws_exp = wb_exp.active
    assert ws_exp is not None
    header_vals = tuple(cell.value for cell in next(ws_exp.iter_rows(min_row=1, max_row=1)))
    assert header_vals == UNREVEALED_EXPORT_HEADERS

    name_cell = ws_exp.cell(row=2, column=2)
    assert str(name_cell.value).startswith("'")
    assert name_cell.data_type == "s"
    wb_exp.close()

    export_file = tmp_path / "unrevealed.xlsx"
    export_file.write_bytes(exported_bytes)
    imported_unrevealed = read_unrevealed_excel(export_file)
    assert len(imported_unrevealed) == 1
    assert imported_unrevealed[0].giver_id == "p_001"
    assert imported_unrevealed[0].email == "johndoe@example.com"
    assert imported_unrevealed[0].draw_id == "draw-exp-1"

    template_bytes = generate_sample_template_bytes()
    wb_tpl = openpyxl.load_workbook(BytesIO(template_bytes), read_only=True)
    ws_tpl = wb_tpl.active
    assert ws_tpl is not None
    tpl_headers = tuple(next(ws_tpl.iter_rows(values_only=True)))
    assert tpl_headers == EXPECTED_INPUT_HEADERS
    wb_tpl.close()

    # Verify Reveal Day pairings Excel exporter neutralizes formulas on both Santa & Recipient
    pairings_bytes = export_pairings_excel_bytes(
        manifest,
        {"p_001": "+DangerousRecipient", "p_002": "=EvilFormulaName"},
    )
    wb_pair = openpyxl.load_workbook(BytesIO(pairings_bytes), data_only=False)
    ws_pair = wb_pair.active
    assert ws_pair is not None
    pair_headers = tuple(cell.value for cell in next(ws_pair.iter_rows(min_row=1, max_row=1)))
    assert pair_headers == PAIRINGS_EXPORT_HEADERS
    santa_cell = ws_pair.cell(row=2, column=2)
    recip_cell = ws_pair.cell(row=2, column=4)
    assert str(santa_cell.value).startswith("'")
    assert str(recip_cell.value).startswith("'")
    assert santa_cell.data_type == "s"
    assert recip_cell.data_type == "s"
    wb_pair.close()


def test_csv_ingestion_and_self_service_registration_validation() -> None:
    """Verify CSV ingestion, tabular auto-detection, registration append, and .xlsx export."""
    csv_text = (
        "Name,Interests,Address,Phone Number,Email-id,Please Avoid (Optional)\n"
        'John Doe,Mountain climbing,"Some amazing address, Apt 4B",'
        "9876543210,johndoe@example.com,Allergic to peanuts\n"
        "=Jane Doe,+Tea,202 Pine St,,janesmith@example.com,-Candles\n"
        ",,,,\n"
    )
    parsed_csv = read_participants_csv_bytes(csv_text.encode("utf-8"))
    assert len(parsed_csv) == 2
    by_email = {p.email: p for p in parsed_csv}
    assert by_email["johndoe@example.com"].name == "John Doe"
    assert by_email["johndoe@example.com"].interests == "Mountain climbing"
    assert by_email["johndoe@example.com"].please_avoid == "Allergic to peanuts"
    assert by_email["janesmith@example.com"].name.startswith("'")
    assert by_email["janesmith@example.com"].phone == DEFAULT_MISSING_PHONE_TEXT

    # Auto-detect CSV via read_participants_tabular_bytes
    auto_csv = read_participants_tabular_bytes(
        csv_text.encode("utf-8-sig"),
        filename="team.csv",
    )
    assert auto_csv == parsed_csv

    # Validate & append self-service registration entries
    roster = validate_and_append_registration(
        [],
        name="John Doe",
        email="johndoe@example.com",
        address="Some amazing address that has a lovely house",
        phone="+91 98765 43210",
        interests="Mountain climbing",
        please_avoid="Allergic to peanuts",
    )
    roster = validate_and_append_registration(
        roster,
        name="Jane Smith",
        email="janesmith@example.com",
        address="202 Pine St",
        phone="+91 98765 43211",
        interests="Books",
        please_avoid="",
    )
    assert len(roster) == 2
    assert [p.giver_id for p in roster] == ["p_001", "p_002"]

    with pytest.raises(ExcelValidationError, match="Phone Number"):
        validate_and_append_registration(
            roster,
            name="Alex Smith",
            email="alexsmith@example.com",
            address="303 Elm St",
            phone="",
        )

    # Duplicate name or email fails closed
    with pytest.raises(ExcelValidationError, match="duplicate"):
        validate_and_append_registration(
            roster,
            name="john doe",
            email="new@example.com",
            address="303 Elm St",
            phone="+91 98765 43212",
        )
    with pytest.raises(ExcelValidationError, match="duplicate"):
        validate_and_append_registration(
            roster,
            name="Alex Rivera",
            email="JOHNDOE@example.com",
            address="303 Elm St",
            phone="+91 98765 43213",
        )

    # Export collected registrations to .xlsx and re-ingest cleanly
    reg_xlsx = export_registrations_excel_bytes(roster)
    roundtrip = read_participants_tabular_bytes(reg_xlsx, filename="registrations.xlsx")
    assert roundtrip == roster


def test_xlsx_zip_bomb_entry_flood_row_cap_and_corrupt_inputs_fail_closed() -> None:
    """Reject zip-bomb XML payloads, archive entry floods, excessive rows, and corrupt bytes."""
    # 1) Small compressed .xlsx archive expanding past MAX_XLSX_UNCOMPRESSED_BYTES (25 MiB)
    bomb_buf = BytesIO()
    with zipfile.ZipFile(bomb_buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/worksheets/sheet1.xml", b"0" * (26 * 1024 * 1024))
    bomb_bytes = bomb_buf.getvalue()
    assert len(bomb_bytes) < MAX_EXCEL_FILE_BYTES
    with pytest.raises(ExcelValidationError, match="uncompressed XML size"):
        read_participants_excel_bytes(bomb_bytes)

    # 2) Archive entry flood exceeding MAX_XLSX_ARCHIVE_ENTRIES
    flood_buf = BytesIO()
    with zipfile.ZipFile(flood_buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for idx in range(MAX_XLSX_ARCHIVE_ENTRIES + 5):
            zf.writestr(f"entry_{idx}.xml", b"<x/>")
    with pytest.raises(ExcelValidationError, match="archive entry count"):
        read_participants_excel_bytes(flood_buf.getvalue())

    # 3) Corrupt non-zip bytes pretending to be .xlsx and invalid UTF-8 CSV bytes
    with pytest.raises(ExcelValidationError, match="Unable to open Excel workbook"):
        read_participants_excel_bytes(b"not-a-valid-zip-archive")
    with pytest.raises(ExcelValidationError, match="Unable to parse CSV file"):
        read_participants_csv_bytes(b"\xff\xfe\xfa\x00invalid-utf8")

    # 4) CSV exceeding MAX_WORKSHEET_SCAN_ROWS (even with blank lines) fails closed
    excessive_csv = "Name,Interests,Address,Phone Number,Email-id,Please Avoid (Optional)\n" + (
        ",,,,,\n" * (MAX_WORKSHEET_SCAN_ROWS + 2)
    )
    with pytest.raises(ExcelValidationError, match="scannable limit"):
        read_participants_csv_bytes(excessive_csv.encode("utf-8"))

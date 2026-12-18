"""Input normalization, email/phone validation, and spreadsheet formula neutralization."""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

from backend.constants import (
    FORBIDDEN_WEBHOOK_HOST_SUFFIXES,
    FORBIDDEN_WEBHOOK_HOSTNAMES,
    FORMULA_DANGEROUS_PREFIXES,
    MAX_PHONE_DIGITS,
    MIN_PHONE_DIGITS,
    RESERVED_TEST_EMAIL_DOMAINS,
    RESERVED_TEST_EMAIL_SUFFIXES,
)

_EMAIL_PATTERN = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_PHONE_ALLOWED_PATTERN = re.compile(r"^\+?[0-9][0-9\-\s()]{5,24}$")


def neutralize_formula_prefix(value: str) -> str:
    """Prepend a literal single quote if value begins with a spreadsheet formula trigger."""
    if not value:
        return ""
    if value.startswith("'"):
        return value
    if value.startswith(FORMULA_DANGEROUS_PREFIXES):
        return f"'{value}"
    return value


def sanitize_cell_text(raw: object) -> str:
    """Clean cell value into a safe UTF-8 text string neutralized against formula injection."""
    if raw is None:
        return ""
    # Strip NUL characters and normalize line endings while preserving internal newlines
    cleaned_raw = str(raw).replace("\x00", "").replace("\r\n", "\n")
    # If raw began with \t or \r formula triggers before stripping spaces, preserve safety
    stripped_spaces = cleaned_raw.strip(" \n")
    if not stripped_spaces:
        return ""
    neutralized = neutralize_formula_prefix(stripped_spaces)
    return neutralized.strip()


def normalize_phone_number(raw: object) -> str:
    """Normalize Excel integer, float (.0), or formatted string phone numbers safely."""
    if raw is None or isinstance(raw, bool):
        msg = "Phone Number is required."
        raise ValueError(msg)

    if isinstance(raw, int):
        candidate = str(raw)
    elif isinstance(raw, float):
        candidate = str(int(raw)) if raw.is_integer() else str(raw)
    else:
        candidate = str(raw).replace("\x00", "").strip()
        if candidate.endswith(".0") and candidate[:-2].lstrip("+").isdigit():
            candidate = candidate[:-2]

    if not candidate:
        msg = "Phone Number is required."
        raise ValueError(msg)

    if not _PHONE_ALLOWED_PATTERN.match(candidate):
        msg = f"Invalid Phone Number format: '{candidate}'."
        raise ValueError(msg)

    digit_count = sum(ch.isdigit() for ch in candidate)
    if digit_count < MIN_PHONE_DIGITS or digit_count > MAX_PHONE_DIGITS:
        msg = (
            f"Phone Number must contain between {MIN_PHONE_DIGITS} and "
            f"{MAX_PHONE_DIGITS} digits (got {digit_count})."
        )
        raise ValueError(msg)

    return candidate


def validate_and_normalize_email(raw: object) -> str:
    """Validate email syntax, block CRLF header injection, and normalize to lowercase."""
    if raw is None:
        msg = "Email-id is required."
        raise ValueError(msg)

    raw_text = str(raw)
    if "\r" in raw_text or "\n" in raw_text or "\x00" in raw_text:
        msg = "Email-id contains forbidden control characters."
        raise ValueError(msg)

    candidate = raw_text.strip().lower()
    if not candidate:
        msg = "Email-id is required."
        raise ValueError(msg)

    if not _EMAIL_PATTERN.match(candidate):
        msg = f"Invalid Email-id address: '{candidate}'."
        raise ValueError(msg)

    return candidate


def is_reserved_test_email(address: str) -> bool:
    """Report whether an address uses a domain reserved for testing, so no real person gets it."""
    domain = address.rpartition("@")[2].strip().lower()
    return domain in RESERVED_TEST_EMAIL_DOMAINS or domain.endswith(RESERVED_TEST_EMAIL_SUFFIXES)


def validate_https_webhook_url(raw_url: str) -> str:
    """Validate an outbound HTTPS webhook URL against SSRF, private IPs, and credential leaks."""
    cleaned = raw_url.strip()
    if not cleaned:
        msg = "Webhook URL must not be empty."
        raise ValueError(msg)
    if any(ch in cleaned for ch in ("\r", "\n", "\t", " ", "\x00")):
        msg = "Webhook URL contains forbidden whitespace or control characters."
        raise ValueError(msg)

    try:
        parsed = urlsplit(cleaned)
    except ValueError as exc:
        msg = "Malformed webhook URL."
        raise ValueError(msg) from exc

    if parsed.scheme.lower() != "https":
        msg = "GOOGLE_SCRIPT_WEBHOOK_URL must start with 'https://'."
        raise ValueError(msg)

    if parsed.username is not None or parsed.password is not None:
        msg = "Webhook URL must not contain embedded credentials."
        raise ValueError(msg)

    hostname = parsed.hostname
    if not hostname or not parsed.netloc:
        msg = "Webhook URL is missing a valid hostname."
        raise ValueError(msg)

    try:
        _ = parsed.port
    except ValueError as exc:
        msg = "Webhook URL contains an invalid port."
        raise ValueError(msg) from exc

    lowered_host = hostname.lower().rstrip(".")
    if lowered_host in FORBIDDEN_WEBHOOK_HOSTNAMES or lowered_host.endswith(
        FORBIDDEN_WEBHOOK_HOST_SUFFIXES
    ):
        msg = "Webhook URL must not target localhost or internal hostnames."
        raise ValueError(msg)

    try:
        ip_obj = ipaddress.ip_address(lowered_host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None and not ip_obj.is_global:
        msg = "Webhook URL must not target loopback, private, link-local, or reserved IPs."
        raise ValueError(msg)

    return cleaned

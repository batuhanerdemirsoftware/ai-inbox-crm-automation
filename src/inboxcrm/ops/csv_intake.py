"""Validate a contact spreadsheet (CSV or XLSX rows from n8n) before anything reaches the CRM."""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel

from inboxcrm.ops.triage.rules import FREE_MAIL_DOMAINS
from inboxcrm.ops.triage.schema import EMAIL_RE

MAX_ROWS = 5000
ALIASES = {
    "email": ("email", "e-mail", "email address", "mail"),
    "firstname": ("firstname", "first name", "first_name", "given name"),
    "lastname": ("lastname", "last name", "last_name", "surname", "family name"),
    "company": ("company", "company name", "organisation", "organization"),
    "website": ("website", "domain", "company domain", "url"),
    "phone": ("phone", "phone number", "telephone", "mobile"),
    "jobtitle": ("jobtitle", "job title", "job_title", "title", "role"),
}
_FORMULA = re.compile(r"^[=+\-@\t\r]")


class ImportRow(BaseModel):
    """A valid row, as HubSpot properties plus the company to link."""

    row: int
    contact: dict[str, str]
    company: dict[str, str] | None


class RowError(BaseModel):
    """Why a row was rejected (1-based row number, header row excluded)."""

    row: int
    email: str | None
    errors: list[str]


class ImportReport(BaseModel):
    """The validation result handed back to the workflow and shown in the console."""

    total: int
    valid: list[ImportRow]
    invalid: list[RowError]
    warnings: list[str]


def _column_map(headers: list[str]) -> tuple[dict[str, str], list[str]]:
    mapping: dict[str, str] = {}
    unknown: list[str] = []
    for header in headers:
        norm = header.strip().lower()
        field = next((f for f, names in ALIASES.items() if norm in names), None)
        if field and field not in mapping:
            mapping[field] = header
        else:
            unknown.append(header)
    return mapping, unknown


def _domain(website: str) -> str | None:
    host = re.sub(r"^[a-z]+://", "", website.strip().lower()).split("/")[0]
    host = host.removeprefix("www.")
    return host if re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", host) else None


def validate_rows(rows: list[dict[str, Any]]) -> ImportReport:
    """Check every row; nothing is partially imported from an invalid row."""
    warnings: list[str] = []
    if len(rows) > MAX_ROWS:
        warnings.append(f"only the first {MAX_ROWS} rows were read")
        rows = rows[:MAX_ROWS]
    headers = list(dict.fromkeys(h for r in rows for h in r))
    columns, unknown = _column_map(headers)
    if unknown:
        warnings.append("ignored columns: " + ", ".join(sorted(unknown)))
    if "email" not in columns:
        return ImportReport(
            total=len(rows),
            valid=[],
            invalid=[RowError(row=0, email=None, errors=["no e-mail column"])],
            warnings=warnings,
        )
    seen: dict[str, int] = {}
    valid: list[ImportRow] = []
    invalid: list[RowError] = []
    for n, raw in enumerate(rows, start=1):
        value = {f: str(raw.get(col) or "").strip() for f, col in columns.items()}
        errors: list[str] = []
        email = value["email"].lower()
        if not EMAIL_RE.fullmatch(email):
            errors.append("invalid e-mail address")
        elif email in seen:
            errors.append(f"duplicate of row {seen[email]}")
        else:
            seen[email] = n
        for field, text in value.items():
            if _FORMULA.match(text) and not (field == "phone" and text.startswith("+")):
                errors.append(f"{field} looks like a spreadsheet formula")
            if len(text) > 200:
                errors.append(f"{field} is too long")
        phone = value.get("phone", "")
        if phone and not 7 <= len(re.sub(r"\D", "", phone)) <= 15:
            errors.append("phone number has an invalid length")
        if errors:
            invalid.append(RowError(row=n, email=email or None, errors=errors))
            continue
        contact = {
            k: v
            for k, v in value.items()
            if v and k in ("email", "firstname", "lastname", "phone", "jobtitle")
        }
        contact["email"] = email
        domain = _domain(value.get("website", "")) or email.rpartition("@")[2]
        company = None
        if domain not in FREE_MAIL_DOMAINS:
            name = value.get("company") or domain.split(".")[0].replace("-", " ").title()
            company = {"name": name, "domain": domain}
        valid.append(ImportRow(row=n, contact=contact, company=company))
    return ImportReport(total=len(rows), valid=valid, invalid=invalid, warnings=warnings)

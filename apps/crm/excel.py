"""Clients as a spreadsheet: export, import, and the blank template.

The sheet is the same in all three directions, because an export that cannot be
fed back in is a report, not a backup. :data:`COLUMNS` is the one list of
``(header, field)`` pairs that export writes, the template ships and import
reads, so a column can never exist in one and be missing from another.

Import is deliberately forgiving about arrangement and strict about meaning:
headers are matched case-insensitively, in any order, and unknown columns are
ignored. Values are then put through exactly the same service functions the
API uses, so the duplicate-phone rule, the capability checks and the paywall do
not acquire a second implementation that can disagree with the first. A bad row
is reported with its line number and the rest of the file still lands.

The update key is ``external_ref`` — the same reference the database already
makes unique per team — so re-running an import updates rather than duplicates.
A row without one is a new client.
"""

from __future__ import annotations

import io
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from apps.core.phone import normalize_phone

from .models import Client, ClientKind, ClientSource, ClientStatus
from .services import CrmError, create_client, update_client

XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
XLSX_EXTENSION = ".xlsx"

#: ``(header, field)`` in the order they appear in the sheet. The headers are
#: the template's first row and are matched back on import.
COLUMNS: tuple[tuple[str, str], ...] = (
    ("Name", "name"),
    ("Kind", "kind"),
    ("Status", "status"),
    ("Source", "source"),
    ("Phone", "phone"),
    ("Email", "email"),
    ("Country", "country"),
    ("Region", "region"),
    ("District", "district"),
    ("City", "city"),
    ("Address", "address_line"),
    ("Postal code", "postal_code"),
    ("Latitude", "latitude"),
    ("Longitude", "longitude"),
    ("Website", "website"),
    ("Tax id", "tax_id"),
    ("External ref", "external_ref"),
    ("Owner phone", "owner_phone"),
)

HEADERS: tuple[str, ...] = tuple(header for header, _ in COLUMNS)
FIELDS: tuple[str, ...] = tuple(field for _, field in COLUMNS)

#: Choice-valued columns and the enum that knows their accepted values.
CHOICES = {
    "kind": ClientKind,
    "status": ClientStatus,
    "source": ClientSource,
}

DECIMAL_FIELDS = frozenset({"latitude", "longitude"})

#: How far down the template paints its dropdowns. The file may hold more; this
#: only decides where the validation stops.
TEMPLATE_ROWS = 500

_HEADER_FILL = PatternFill("solid", fgColor="FFD9E1F2")
_HEADER_FONT = Font(bold=True)
_HEADER_ALIGNMENT = Alignment(vertical="center")


#: A bad file or row, turned into something a person can act on.
class SpreadsheetError(Exception):
    """The workbook, or a row in it, could not be read as clients."""


def export_clients(clients) -> bytes:
    """Write an iterable of clients to an ``.xlsx`` workbook, as bytes."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Clients"
    _write_header(sheet)
    for client in clients:
        sheet.append([_cell(client, field) for field in FIELDS])
    _autosize(sheet)
    return _to_bytes(workbook)


def client_template() -> bytes:
    """A blank workbook with the header row and the choices pre-set."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Clients"
    _write_header(sheet)
    _add_choice_validations(sheet)
    _autosize(sheet)
    return _to_bytes(workbook)


def import_clients(*, team, actor, content: bytes) -> dict:
    """Create and update clients from a workbook, row by row.

    Returns a summary rather than raising on the first bad row: an import of a
    hundred lines should not be refused because one of them has a typo. Every
    row still goes through the same service functions as the API.
    """
    sheet = _open_sheet(content)
    rows = sheet.iter_rows(values_only=True)

    try:
        header = next(rows)
    except StopIteration as exc:
        raise SpreadsheetError("That sheet is empty.") from exc

    index = _header_index(header)
    if "name" not in index:
        raise SpreadsheetError("The sheet needs a 'Name' column.")

    created = updated = 0
    errors: list[dict] = []

    for offset, row in enumerate(rows):
        excel_row = offset + 2  # the header is row 1
        if row is None or all(_blank(cell) for cell in row):
            continue

        try:
            fields, owner_given, owner = _row_fields(row, index, team)
        except SpreadsheetError as exc:
            errors.append({"row": excel_row, "message": str(exc)})
            continue

        kwargs = {"owner": owner} if owner_given else {}
        existing = _find_existing(team, fields)
        try:
            if existing is None:
                create_client(team=team, actor=actor, **kwargs, **fields)
                created += 1
            else:
                update_client(client=existing, actor=actor, **kwargs, **fields)
                updated += 1
        except CrmError as exc:
            errors.append({"row": excel_row, "message": str(exc)})

    return {
        "created": created,
        "updated": updated,
        "errors": errors,
    }


# --- reading ---------------------------------------------------------------


def _open_sheet(content: bytes):
    try:
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:  # openpyxl raises a handful of unrelated types
        raise SpreadsheetError("That file is not a readable .xlsx workbook.") from exc
    return workbook.active


def _header_index(header) -> dict[str, int]:
    """Map the sheet's columns to model fields, however they are ordered.

    Both the written header and the field name are accepted, so a file exported
    by this module and one assembled by hand from the API's field names both
    import.
    """
    aliases: dict[str, str] = {}
    for header_name, field in COLUMNS:
        aliases[header_name.lower()] = field
        aliases[field.lower()] = field

    index: dict[str, int] = {}
    for position, cell in enumerate(header):
        key = str(cell).strip().lower() if cell is not None else ""
        field = aliases.get(key)
        if field is not None and field not in index:
            index[field] = position
    return index


def _row_fields(row, index: dict[str, int], team) -> tuple[dict, bool, object]:
    fields: dict = {}
    owner_given = False
    owner = None

    for field, position in index.items():
        raw = row[position] if position < len(row) else None
        if _blank(raw):
            continue
        if field == "owner_phone":
            owner = _lookup_owner(team, raw)
            owner_given = True
            continue
        fields[field] = _coerce(field, raw)

    return fields, owner_given, owner


def _coerce(field: str, raw):
    if field in CHOICES:
        return _choice(field, raw)
    if field in DECIMAL_FIELDS:
        try:
            return Decimal(str(raw).strip())
        except InvalidOperation as exc:
            raise SpreadsheetError(f"'{raw}' is not a valid {field}.") from exc
    if field == "phone":
        try:
            return normalize_phone(raw)
        except ValidationError as exc:
            raise SpreadsheetError(f"'{raw}' is not a valid phone number.") from exc
    return str(raw).strip()


def _choice(field: str, raw) -> str:
    choice = CHOICES[field]
    text = str(raw).strip().lower()
    for value, label in choice.choices:
        if text in {value.lower(), str(label).lower()}:
            return value
    allowed = ", ".join(value for value, _ in choice.choices)
    raise SpreadsheetError(f"'{raw}' is not one of: {allowed}.")


def _lookup_owner(team, raw):
    try:
        phone = normalize_phone(raw)
    except ValidationError as exc:
        raise SpreadsheetError(f"'{raw}' is not a valid owner phone number.") from exc
    membership = team.memberships.select_related("user").filter(user__phone=phone).first()
    if membership is None:
        raise SpreadsheetError(f"No member of this team has the phone {phone}.")
    return membership.user


def _find_existing(team, fields: dict) -> Client | None:
    reference = fields.get("external_ref")
    if not reference:
        return None
    return Client.objects.filter(team=team, external_ref=reference).first()


def _blank(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


# --- writing ---------------------------------------------------------------


def _cell(client: Client, field: str):
    if field == "owner_phone":
        return client.owner.phone if client.owner else ""
    value = getattr(client, field)
    return "" if value is None else value


def _write_header(sheet) -> None:
    sheet.append(list(HEADERS))
    for cell in sheet[1]:
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.alignment = _HEADER_ALIGNMENT
    sheet.freeze_panes = "A2"


def _add_choice_validations(sheet) -> None:
    for field, choice in CHOICES.items():
        column = get_column_letter(FIELDS.index(field) + 1)
        values = ",".join(value for value, _ in choice.choices)
        validation = DataValidation(type="list", formula1=f'"{values}"', allow_blank=True)
        validation.errorTitle = "Not an allowed value"
        validation.error = "Pick one of the values offered by the dropdown."
        sheet.add_data_validation(validation)
        validation.add(f"{column}2:{column}{TEMPLATE_ROWS}")


def _autosize(sheet) -> None:
    for position, header in enumerate(HEADERS, start=1):
        sheet.column_dimensions[get_column_letter(position)].width = max(12, len(header) + 4)


def _to_bytes(workbook) -> bytes:
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()

"""Clients as a spreadsheet: export, import, and the blank template.

One sheet shape in all three directions, because an export that cannot be fed
back in is a report, not a backup. :data:`COLUMNS` is the single list of
``Column`` definitions that export writes, the template ships and import reads,
so a column cannot exist in one and be missing from another. Headers are also
matched loosely on import (case, spaces, underscores and punctuation ignored,
plus a few common aliases), so a sheet assembled by hand — or exported by
another system — still lands.

Two decisions keep this usable at size rather than only at demo size:

- **Export streams.** The workbook is built in openpyxl's *write-only* mode,
  which spills each row to a temporary file instead of holding every cell in
  memory, and the bytes are streamed to the client from a spooled buffer. The
  queryset is iterated in chunks. A team with a hundred thousand clients can
  download its list without the server carrying the whole workbook, or the
  whole table, in RAM.
- **Import reads in one pass.** The workbook is opened read-only, the team's
  member list and its taken phones and references are read once, and each row is
  then validated without a query per row beyond the write itself. A row's line
  number is reported with any refusal, and the rest of the file still lands.

The row rules themselves — a duplicate phone is refused, an owner must be a
member, a reference updates rather than duplicates — live in :mod:`.services`,
so the API and the spreadsheet cannot disagree about them.
"""

from __future__ import annotations

import io
import re
import tempfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction
from openpyxl import Workbook, load_workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from apps.core.phone import normalize_phone

from .models import Client, ClientKind, ClientSource, ClientStatus
from .services import CrmError, TeamClientIndex, create_client, update_client

XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
XLSX_EXTENSION = ".xlsx"

#: Refuse a workbook larger than this rather than hold it all in memory. Well
#: above any list a crew keeps by hand, and well under what would hurt a server.
MAX_IMPORT_ROWS = 20_000

#: How far into a sheet to look for the header row before giving up.
MAX_HEADER_SCAN = 20

#: How many rows a preview spells out. The counts cover the whole file; this
#: only decides how many of them the confirmation screen lists.
PREVIEW_ROWS = 50

#: How far down the template paints its dropdowns. The file may hold more; this
#: only decides where the validation stops.
TEMPLATE_ROWS = 5_000

_EXPORT_CHUNK = 64 * 1024
_SPOOL_LIMIT = 1 << 20  # spill the workbook to disk past 1 MiB


@dataclass(frozen=True, slots=True)
class Column:
    """One column: its header, the model field behind it, and how to draw it.

    ``required`` is not decoration: it is the one rule the importer enforces per
    row (a client needs a name), and the template marks it on the heading so a
    person filling the sheet in by hand can see it without reading the API.
    """

    header: str
    field: str
    width: int = 18
    number_format: str | None = None
    aliases: tuple[str, ...] = ()
    required: bool = False
    note: str = ""


#: The sheet, in order. Widths are chosen for the content each column holds;
#: ``number_format`` is set only where it changes the meaning of the cell.
COLUMNS: tuple[Column, ...] = (
    Column(
        "Name",
        "name",
        width=32,
        aliases=("client", "client name", "company"),
        required=True,
        note="The client's name. The only field a row cannot do without.",
    ),
    Column(
        "Kind",
        "kind",
        width=14,
        aliases=("type",),
        note="Company or Individual. Blank means Company.",
    ),
    Column(
        "Status",
        "status",
        width=14,
        aliases=("state",),
        note="Lead, Active, Inactive or Lost. Blank means Lead.",
    ),
    Column(
        "Source",
        "source",
        width=16,
        aliases=("how they found you", "found through"),
        note="How they found you. Blank means Other.",
    ),
    Column(
        "Phone",
        "phone",
        width=20,
        number_format="@",
        aliases=("phone number", "telephone", "mobile"),
        note="One phone per client per team. Normalised to +998… on import.",
    ),
    Column("Email", "email", width=28, aliases=("e-mail", "email address")),
    Column("Country", "country", width=10, number_format="@", aliases=("country code",)),
    Column("Region", "region", width=18, aliases=("province", "oblast")),
    Column("District", "district", width=18, aliases=("area", "tuman")),
    Column("City", "city", width=18, aliases=("town",)),
    Column("Address", "address_line", width=34, aliases=("address line", "street")),
    Column(
        "Postal code",
        "postal_code",
        width=14,
        number_format="@",
        aliases=("postcode", "zip", "zip code"),
    ),
    Column(
        "Latitude",
        "latitude",
        width=14,
        number_format="0.000000",
        aliases=("lat",),
        note="A decimal degree, for example 41.311081.",
    ),
    Column(
        "Longitude",
        "longitude",
        width=14,
        number_format="0.000000",
        aliases=("lng", "lon", "long"),
        note="A decimal degree, for example 69.240562.",
    ),
    Column("Website", "website", width=28, aliases=("url", "site")),
    Column("Tax id", "tax_id", width=18, number_format="@", aliases=("tax", "tin", "inn", "vat")),
    Column(
        "External ref",
        "external_ref",
        width=20,
        aliases=("external reference", "reference", "ref", "external id"),
        note="The update key. A reference already on the team updates that client.",
    ),
    Column(
        "Owner phone",
        "owner_phone",
        width=20,
        aliases=("owner", "assignee", "assigned to"),
        note="Must be the phone of somebody already on this team.",
    ),
)

HEADERS: tuple[str, ...] = tuple(column.header for column in COLUMNS)
FIELDS: tuple[str, ...] = tuple(column.field for column in COLUMNS)

#: Choice-valued columns and the enum that knows their accepted values.
CHOICES: dict[str, type] = {
    "kind": ClientKind,
    "status": ClientStatus,
    "source": ClientSource,
}

DECIMAL_FIELDS = frozenset({"latitude", "longitude"})

#: The blank template ships in English and Uzbek. The Uzbek headings and choice
#: labels are extra aliases on import, so a sheet filled in from either template
#: lands. Kept beside COLUMNS rather than on it, so the English sheet stays
#: exactly what export writes and import reads.
HEADERS_UZ: dict[str, str] = {
    "name": "Mijoz nomi",
    "kind": "Turi",
    "status": "Holati",
    "source": "Manba",
    "phone": "Telefon raqami",
    "email": "Email",
    "country": "Davlat",
    "region": "Viloyat",
    "district": "Tuman",
    "city": "Shahar",
    "address_line": "Manzil",
    "postal_code": "Pochta indeksi",
    "latitude": "Kenglik",
    "longitude": "Uzunlik",
    "website": "Veb-sayt",
    "tax_id": "STIR",
    "external_ref": "Tashqi havola",
    "owner_phone": "Mas'ul telefoni",
}

NOTES_UZ: dict[str, str] = {
    "name": "Mijozning nomi. Qator usiz bo'lmaydigan yagona maydon.",
    "kind": "Kompaniya yoki Jismoniy shaxs. Bo'sh bo'lsa — Kompaniya.",
    "status": "Lid, Faol, Nofaol yoki Yo'qotilgan. Bo'sh bo'lsa — Lid.",
    "source": "Sizni qanday topdi. Bo'sh bo'lsa — Boshqa.",
    "phone": "Jamoaga har bir mijozga bitta telefon. Importda +998… ko'rinishiga keltiriladi.",
    "latitude": "O'nlik daraja, masalan 41.311081.",
    "longitude": "O'nlik daraja, masalan 69.240562.",
    "external_ref": "Yangilash kaliti. Jamoada mavjud havola o'sha mijozni yangilaydi.",
    "owner_phone": "Shu jamoada allaqachon bo'lgan odamning telefon raqami.",
}

#: The dropdown values in Uzbek. English labels and the raw values still import.
CHOICE_LABELS_UZ: dict[str, dict[str, str]] = {
    "kind": {"company": "Kompaniya", "individual": "Jismoniy shaxs"},
    "status": {
        "lead": "Lid",
        "active": "Faol",
        "inactive": "Nofaol",
        "lost": "Yo'qotilgan",
    },
    "source": {
        "referral": "Tavsiya",
        "telegram": "Telegram",
        "website": "Veb-sayt",
        "call": "Kiruvchi qo'ng'iroq",
        "walk_in": "O'zi kelgan",
        "repeat": "Doimiy mijoz",
        "other": "Boshqa",
    },
}

_COLUMN_BY_FIELD: dict[str, Column] = {column.field: column for column in COLUMNS}


def _header_for(column: Column, lang: str) -> str:
    return HEADERS_UZ.get(column.field, column.header) if lang == "uz" else column.header


def _note_for(column: Column, lang: str) -> str:
    if lang == "uz":
        return NOTES_UZ.get(column.field, column.note)
    return column.note


def _choice_label(field: str, value: str, lang: str) -> str:
    english = dict(CHOICES[field].choices)[value]
    if lang == "uz":
        return CHOICE_LABELS_UZ.get(field, {}).get(value, str(english))
    return str(english)


_HEADER_FILL = PatternFill("solid", fgColor="FF132132")
#: Required headings are pink, matching the app's "this is the one that
#: matters" mark; optional ones stay ink. The legend on the Guide sheet says so.
_REQUIRED_FILL = PatternFill("solid", fgColor="FFF5326B")
_HEADER_FONT = Font(bold=True, color="FFFFFFFF")
_HEADER_ALIGNMENT = Alignment(vertical="center", horizontal="left", wrap_text=True)
_TITLE_FONT = Font(bold=True, size=12)

_HEADER_COMMENT_WIDTH = 280
_HEADER_COMMENT_HEIGHT = 90

_GUIDE_LINES: dict[str, tuple[str, ...]] = {
    "en": (
        "How to fill this in",
        "",
        "· One client per row. The required and optional columns are listed below.",
        "· Kind, Status and Source offer a dropdown; the lists live on the 'Lists' sheet.",
        "· A phone number belongs to one client per team. Two rows with the same phone are refused.",
        "· External ref is the update key. Re-importing a row with a reference that is already",
        "  on the team updates that client instead of adding a second one.",
        "· Owner phone must be the phone of somebody already on this team.",
        "· Leave a cell empty to leave that field alone (on an update) or blank (on a new client).",
        "",
        "Numbers are normalised to E.164 (for example +998901234567) on import, so a number",
        "written without a country code is read against the team's default region.",
    ),
    "uz": (
        "Qanday to'ldiriladi",
        "",
        "· Har bir qator — bitta mijoz. Majburiy va ixtiyoriy ustunlar quyida keltirilgan.",
        "· Kind, Status va Source uchun ochiladigan ro'yxat bor; qiymatlar 'Lists' varag'ida.",
        "· Telefon raqami jamoada bitta mijozga tegishli. Bir xil raqamli ikki qator qabul qilinmaydi.",
        "· External ref — yangilash kaliti. Jamoada mavjud havola bilan qayta import qilinsa, u",
        "  yangi qator qo'shish o'rniga o'sha mijozni yangilaydi.",
        "· Owner phone — allaqachon shu jamoada bo'lgan odamning raqami bo'lishi kerak.",
        "· Katakni bo'sh qoldirsangiz, o'sha maydon o'zgartirilmaydi (yangilashda) yoki bo'sh qoladi.",
        "",
        "Raqamlar import paytida E.164 ga (masalan +998901234567) keltiriladi, shuning uchun",
        "davlat kodi yozilmagan raqam jamoaning standart mintaqasi bo'yicha o'qiladi.",
    ),
}


def _required_optional_lines(lang: str = "en") -> list[str]:
    """The legend: which headings a row cannot do without, and which it can."""
    required = [_header_for(column, lang) for column in COLUMNS if column.required]
    optional = [_header_for(column, lang) for column in COLUMNS if not column.required]
    if lang == "uz":
        return [
            "Majburiy va ixtiyoriy ustunlar",
            "",
            f"Majburiy: {', '.join(required)}.",
            f"Ixtiyoriy: {', '.join(optional)}.",
            "",
            "Pushti sarlavha — majburiy. Har bir sarlavha ustiga sichqonchani olib borsangiz, izoh chiqadi.",
        ]
    return [
        "Required and optional columns",
        "",
        f"Required: {', '.join(required)}.",
        f"Optional: {', '.join(optional)}.",
        "",
        "A pink heading is required. Hover any heading for a note on what it holds.",
    ]


class SpreadsheetError(Exception):
    """The workbook, or a row in it, could not be read as clients."""


# --- export ----------------------------------------------------------------


def iter_client_export(clients: Iterable[Client]) -> Iterator[bytes]:
    """Stream an ``.xlsx`` of ``clients``, a chunk at a time.

    Write-only mode means rows are not retained as Python objects; the workbook
    is assembled in a temporary file that spills to disk rather than growing in
    memory. ``clients`` is expected to be a chunked iterator (a queryset's
    ``.iterator()``) so the rows are not all read from the database at once
    either.
    """
    workbook = _build_export(clients)
    with tempfile.SpooledTemporaryFile(max_size=_SPOOL_LIMIT) as buffer:
        workbook.save(buffer)
        buffer.seek(0)
        while chunk := buffer.read(_EXPORT_CHUNK):
            yield chunk


def export_clients(clients: Iterable[Client]) -> bytes:
    """The whole workbook as bytes; the non-streaming convenience wrapper."""
    return b"".join(iter_client_export(clients))


def _build_export(clients: Iterable[Client]) -> Workbook:
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet("Clients")
    _size_columns(sheet)
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(COLUMNS))}1"
    sheet.print_title_rows = "1:1"

    header = []
    for column in COLUMNS:
        cell = WriteOnlyCell(sheet, value=column.header)
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.alignment = _HEADER_ALIGNMENT
        header.append(cell)
    sheet.append(header)

    for client in clients:
        sheet.append([_write_cell(sheet, client, column) for column in COLUMNS])

    return workbook


def _write_cell(sheet, client: Client, column: Column) -> WriteOnlyCell:
    cell = WriteOnlyCell(sheet, value=_cell_value(client, column))
    if column.number_format:
        cell.number_format = column.number_format
    return cell


def _cell_value(client: Client, column: Column):
    if column.field == "owner_phone":
        return client.owner.phone if client.owner else ""
    value = getattr(client, column.field, None)
    if value is None:
        return ""
    # Excel has no decimal type; a coordinate is a float to it. Formatting keeps
    # the precision the model stores without Python's Decimal leaking in.
    if column.field in DECIMAL_FIELDS:
        return float(value)
    return value


def _size_columns(sheet) -> None:
    for position, column in enumerate(COLUMNS, start=1):
        sheet.column_dimensions[get_column_letter(position)].width = column.width


# --- template --------------------------------------------------------------


def client_template(lang: str = "en") -> bytes:
    """A blank workbook: the columns, the dropdowns, and the values behind them.

    ``lang`` is ``"en"`` or ``"uz"`` — the headings, notes, dropdown labels and
    guide are written in it. Import reads either language, because both headings
    and both sets of choice labels are aliases.

    Built in the normal (not write-only) mode because a template needs data
    validations, which write-only sheets cannot carry. It is one sheet of
    headers, so the memory this holds is a non-issue.
    """
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Clients"
    _size_columns(sheet)
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(COLUMNS))}1"

    for position, column in enumerate(COLUMNS, start=1):
        cell = sheet.cell(row=1, column=position, value=_header_for(column, lang))
        cell.font = _HEADER_FONT
        cell.fill = _REQUIRED_FILL if column.required else _HEADER_FILL
        cell.alignment = _HEADER_ALIGNMENT
        cell.comment = _header_comment(column, lang)

    ranges = _write_lists(workbook, lang)
    _write_guide(workbook, lang)
    _add_choice_validations(sheet, ranges, lang)
    return _to_bytes(workbook)


def _header_comment(column: Column, lang: str = "en") -> Comment:
    """The note on a heading: required or optional, and what the column holds."""
    if lang == "uz":
        lead = "Majburiy." if column.required else "Ixtiyoriy."
    else:
        lead = "Required." if column.required else "Optional."
    note = _note_for(column, lang)
    text = f"{lead} {note}" if note else lead
    return Comment(
        text,
        "constructuz",
        width=_HEADER_COMMENT_WIDTH,
        height=_HEADER_COMMENT_HEIGHT,
    )


def _write_lists(workbook: Workbook, lang: str = "en") -> dict[str, str]:
    """The allowed values on their own sheet, with the ranges that cite them."""
    sheet = workbook.create_sheet("Lists")
    ranges: dict[str, str] = {}
    for position, (field, enum) in enumerate(CHOICES.items(), start=1):
        letter = get_column_letter(position)
        head = sheet.cell(row=1, column=position, value=_header_for(_COLUMN_BY_FIELD[field], lang))
        head.font = _HEADER_FONT
        head.fill = _HEADER_FILL
        head.alignment = _HEADER_ALIGNMENT

        labels = [_choice_label(field, value, lang) for value, _ in enum.choices]
        for row, label in enumerate(labels, start=2):
            sheet.cell(row=row, column=position, value=label)
        ranges[field] = f"Lists!${letter}$2:${letter}${len(labels) + 1}"
    sheet.column_dimensions["A"].width = 18
    sheet.column_dimensions["B"].width = 18
    sheet.column_dimensions["C"].width = 22
    return ranges


def _write_guide(workbook: Workbook, lang: str = "en") -> None:
    sheet = workbook.create_sheet("Guide")
    for line in _GUIDE_LINES.get(lang, _GUIDE_LINES["en"]):
        sheet.append([line])
    sheet.append([""])
    legend_start = sheet.max_row + 1
    for line in _required_optional_lines(lang):
        sheet.append([line])
    sheet["A1"].font = _TITLE_FONT
    sheet.cell(row=legend_start, column=1).font = _TITLE_FONT
    sheet.column_dimensions["A"].width = 96


def _add_choice_validations(sheet, ranges: dict[str, str], lang: str = "en") -> None:
    for field, formula in ranges.items():
        letter = get_column_letter(FIELDS.index(field) + 1)
        validation = DataValidation(type="list", formula1=formula, allow_blank=True)
        if lang == "uz":
            validation.errorTitle = "Ruxsat etilmagan qiymat"
            validation.error = "Ro'yxatdagi qiymatlardan birini tanlang."
            validation.promptTitle = _header_for(_COLUMN_BY_FIELD[field], lang)
            validation.prompt = "Ro'yxatdan qiymat tanlang."
        else:
            validation.errorTitle = "Not an allowed value"
            validation.error = "Pick one of the values offered by the dropdown."
            validation.promptTitle = _COLUMN_BY_FIELD[field].header
            validation.prompt = "Choose a value from the dropdown."
        sheet.add_data_validation(validation)
        validation.add(f"{letter}2:{letter}{TEMPLATE_ROWS}")


# --- import ----------------------------------------------------------------


def import_clients(*, team, actor, content: bytes, dry_run: bool = False) -> dict:
    """Create and update clients from a workbook, row by row.

    Returns a summary rather than raising on the first bad row: an import of a
    hundred lines should not be refused because one of them has a typo. Every
    row still goes through the same service functions as the API, and the whole
    file is one transaction, so a file-level problem — too many rows, an
    unreadable header — leaves nothing half-written.

    ``dry_run`` is the preview: the file is walked exactly as a real import
    would walk it, against the same rules and the same snapshot of the team, and
    then the transaction is rolled back. The counts and the sampled rows are
    therefore what the commit will do, not an approximation of it — the only
    difference is that nothing is left behind.
    """
    sheet = _open_sheet(content)
    rows = sheet.iter_rows(values_only=True)
    header_row, index = _find_header(rows)
    if not index:
        raise SpreadsheetError("The sheet needs a 'Name' column.")

    members = _team_members(team)
    taken = TeamClientIndex(team)

    created = updated = skipped = 0
    errors: list[dict] = []
    sample: list[dict] = []

    with transaction.atomic():
        for offset, row in enumerate(rows):
            excel_row = header_row + offset + 1
            if row is None or all(_blank(cell) for cell in row):
                skipped += 1
                continue
            if created + updated + len(errors) >= MAX_IMPORT_ROWS:
                raise SpreadsheetError(
                    f"That file has more than {MAX_IMPORT_ROWS} rows; split it and import again."
                )

            try:
                fields, owner_given, owner = _row_fields(row, index, members)
            except SpreadsheetError as exc:
                errors.append({"row": excel_row, "message": str(exc)})
                continue

            kwargs = {"owner": owner} if owner_given else {}
            try:
                existing = _existing_client(fields, taken)
                if existing is None:
                    client = create_client(
                        team=team, actor=actor, unique_index=taken, **kwargs, **fields
                    )
                    created += 1
                    action = "create"
                else:
                    client = update_client(
                        client=existing, actor=actor, unique_index=taken, **kwargs, **fields
                    )
                    updated += 1
                    action = "update"
                if dry_run and len(sample) < PREVIEW_ROWS:
                    sample.append(
                        {
                            "row": excel_row,
                            "action": action,
                            "name": client.name,
                            "phone": client.phone,
                            "external_ref": client.external_ref,
                        }
                    )
            except CrmError as exc:
                errors.append({"row": excel_row, "message": str(exc)})

        if dry_run:
            transaction.set_rollback(True)

    summary = {"created": created, "updated": updated, "skipped": skipped, "errors": errors}
    if dry_run:
        summary["preview"] = sample
        summary["truncated"] = created + updated > len(sample)
    return summary


def _open_sheet(content: bytes):
    try:
        workbook = load_workbook(
            io.BytesIO(content), read_only=True, data_only=True, keep_links=False
        )
    except Exception as exc:  # openpyxl raises a handful of unrelated types
        raise SpreadsheetError("That file is not a readable .xlsx workbook.") from exc
    return workbook.active


def _find_header(rows) -> tuple[int, dict[str, int]]:
    """The first row that names a Name column, and the columns it maps.

    Scanning rather than assuming row 1 tolerates a title or an empty line above
    the headers, which is common in sheets exported from elsewhere. The
    generator is left positioned after the header, so the caller can carry on
    reading the data rows from it.
    """
    for position, row in enumerate(rows, start=1):
        index = _header_index(row or ())
        if "name" in index:
            return position, index
        if position >= MAX_HEADER_SCAN:
            break
    return 0, {}


def _header_index(header) -> dict[str, int]:
    """Map the sheet's columns to model fields, however they are arranged.

    Both the written header, the model field name and a small alias list are
    accepted, after punctuation and case are normalised away, so ``External
    ref``, ``external_ref`` and ``Reference`` all find the same column.
    """
    aliases: dict[str, str] = {}
    for column in COLUMNS:
        # The English heading, the Uzbek one, the field name and the aliases are
        # all accepted, so a sheet from either template lands.
        names = (column.header, HEADERS_UZ.get(column.field, ""), column.field, *column.aliases)
        for name in names:
            if name:
                aliases[_normalize(name)] = column.field

    index: dict[str, int] = {}
    for position, cell in enumerate(header):
        field = aliases.get(_normalize(cell))
        if field is not None and field not in index:
            index[field] = position
    return index


def _normalize(value) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value).strip().lower()) if value is not None else ""


def _team_members(team) -> dict[str, object]:
    """This team's people, by phone, in one query. Owner resolution reads it."""
    return {
        membership.user.phone: membership.user
        for membership in team.memberships.select_related("user")
    }


def _row_fields(row, index: dict[str, int], members: dict) -> tuple[dict, bool, object]:
    fields: dict = {}
    owner_given = False
    owner = None

    for field, position in index.items():
        raw = row[position] if position < len(row) else None
        if _blank(raw):
            continue
        if field == "owner_phone":
            owner = _lookup_owner(members, raw)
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
        candidates = {value.lower(), str(label).lower()}
        localized = CHOICE_LABELS_UZ.get(field, {}).get(value)
        if localized:
            candidates.add(localized.lower())
        if text in candidates:
            return value
    allowed = ", ".join(value for value, _ in choice.choices)
    raise SpreadsheetError(f"'{raw}' is not one of: {allowed}.")


def _lookup_owner(members: dict, raw):
    try:
        phone = normalize_phone(raw)
    except ValidationError as exc:
        raise SpreadsheetError(f"'{raw}' is not a valid owner phone number.") from exc
    owner = members.get(phone)
    if owner is None:
        raise SpreadsheetError(f"No member of this team has the phone {phone}.")
    return owner


def _existing_client(fields: dict, taken: TeamClientIndex) -> Client | None:
    """The client a reference points at, from the import's own snapshot.

    Going through ``taken`` rather than the table means a reference repeated
    within the file updates the row just created, and no extra query is spent
    finding it.
    """
    reference = fields.get("external_ref")
    if not reference:
        return None
    holder = taken.reference_holder(reference)
    if holder is None:
        return None
    return Client.objects.filter(pk=holder).first()


def _blank(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


# --- shared ----------------------------------------------------------------


def _to_bytes(workbook: Workbook) -> bytes:
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()

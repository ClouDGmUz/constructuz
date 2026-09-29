"""Reports as workbooks, for the accountant who will open them in Excel anyway.

One sheet per report, a bold header row, frozen under it, and every column
typed: dates are dates, areas and quantities are numbers, and money is a
number in *major* units with the currency in its own column. A workbook of
minor units would have every sum off by a factor of a hundred, and one of
formatted strings would not sum at all.
"""

from __future__ import annotations

import io
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal

from django.http import HttpResponse
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from apps.billing.money import exponent
from apps.crm.excel import XLSX_CONTENT_TYPE


@dataclass(frozen=True)
class Column:
    header: str
    value: Callable[[dict], object]
    #: "money" converts minor units to major using the row's ``currency``.
    kind: str = "text"
    width: int = 14


def money(key: str, header: str) -> Column:
    return Column(header, lambda row: row[key], kind="money", width=16)


def workbook(name: str, title: str, columns: list[Column], rows: Iterable[dict]) -> HttpResponse:
    book = Workbook()
    sheet = book.active
    sheet.title = title[:31]
    sheet.append([column.header for column in columns])
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    sheet.freeze_panes = "A2"

    for row in rows:
        values = []
        for column in columns:
            value = column.value(row)
            if column.kind == "money" and value is not None:
                value = Decimal(value) / (Decimal(10) ** exponent(row["currency"]))
            values.append(value)
        sheet.append(values)
        for index, column in enumerate(columns, start=1):
            if column.kind == "money":
                places = exponent(row["currency"])
                sheet.cell(sheet.max_row, index).number_format = (
                    "#,##0" if places == 0 else "#,##0." + "0" * places
                )

    for index, column in enumerate(columns, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = column.width

    buffer = io.BytesIO()
    book.save(buffer)
    response = HttpResponse(buffer.getvalue(), content_type=XLSX_CONTENT_TYPE)
    response["Content-Disposition"] = (
        f'attachment; filename="{name}-{timezone.localdate():%Y-%m-%d}.xlsx"'
    )
    return response

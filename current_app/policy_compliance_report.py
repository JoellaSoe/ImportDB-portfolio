"""Inventory merge and Excel reporting for Seller Central policy issues."""

from __future__ import annotations

import csv
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable

from openpyxl import Workbook
from openpyxl.formatting.rule import FormulaRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo


INVENTORY_ASIN_COLUMN = "pr_ASIN"
INVENTORY_STOCK_COLUMNS = (
    "invt_Importtoys",
    "invt_GlobalUSA",
    "invt_Amazon",
    "invt_Zapfilment",
)
INVENTORY_REQUIRED_COLUMNS = {
    INVENTORY_ASIN_COLUMN,
    "pr_Barcode",
    "pr_ProductTitle",
    *INVENTORY_STOCK_COLUMNS,
}

BLUE = "1F4E78"
TEAL = "0F6B68"
PALE_BLUE = "D9EAF7"
PALE_RED = "FCE4E4"
PALE_GREEN = "E2F0D9"
LIGHT_BORDER = Side(style="thin", color="D9E2F3")


class InventoryFileError(ValueError):
    """Raised when the selected inventory export cannot be used."""


@dataclass(frozen=True)
class InventoryAggregate:
    asin: str
    match_count: int
    barcodes: str
    titles: str
    importtoys: int
    global_usa: int
    amazon: int
    zapfilment: int

    @property
    def total_inventory(self) -> int:
        return self.importtoys + self.global_usa + self.amazon + self.zapfilment


def normalize_asin(value: object) -> str:
    return re.sub(r"\s+", "", str(value or "")).upper()


def _safe_text(value: object):
    """Keep imported text from being interpreted as an Excel formula."""
    if value is None:
        return ""
    if isinstance(value, (int, float, bool, datetime)):
        return value
    if isinstance(value, (dict, list, tuple)):
        value = json.dumps(value, ensure_ascii=False)
    text = str(value)
    return f"'{text}" if text.startswith(("=", "+", "-", "@")) else text


def _as_int(value: object) -> int:
    text = str(value or "").strip()
    if not text:
        return 0
    normalized = text.replace(" ", "")
    if normalized.count(",") == 1 and "." not in normalized:
        normalized = normalized.replace(",", ".")
    else:
        normalized = normalized.replace(",", "")
    try:
        return int(round(float(normalized)))
    except ValueError as exc:
        raise InventoryFileError(f"Inventory value {value!r} is not numeric") from exc


def _decode_csv(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise InventoryFileError("The inventory CSV encoding could not be read")


def read_inventory_csv(path: Path | str) -> tuple[list[dict[str, str]], list[str]]:
    csv_path = Path(path)
    if not csv_path.is_file():
        raise InventoryFileError("Select an existing inventory CSV file")

    text = _decode_csv(csv_path)
    sample = text[:8192]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = ","

    reader = csv.DictReader(text.splitlines(), delimiter=delimiter)
    headers = [str(header or "").strip() for header in (reader.fieldnames or [])]
    missing = sorted(INVENTORY_REQUIRED_COLUMNS - set(headers))
    if missing:
        raise InventoryFileError(
            "Inventory CSV is missing required columns: " + ", ".join(missing)
        )

    rows = []
    for source in reader:
        row = {str(key or "").strip(): str(value or "").strip() for key, value in source.items()}
        row[INVENTORY_ASIN_COLUMN] = normalize_asin(row.get(INVENTORY_ASIN_COLUMN))
        if row[INVENTORY_ASIN_COLUMN]:
            rows.append(row)
    if not rows:
        raise InventoryFileError("The inventory CSV contains no rows with an ASIN")
    return rows, headers


def aggregate_inventory(rows: Iterable[dict[str, str]]) -> dict[str, InventoryAggregate]:
    grouped: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in rows:
        asin = normalize_asin(row.get(INVENTORY_ASIN_COLUMN))
        if asin:
            grouped[asin].append(row)

    result = {}
    for asin, matches in grouped.items():
        barcodes = sorted({row.get("pr_Barcode", "").strip() for row in matches if row.get("pr_Barcode", "").strip()})
        titles = sorted({row.get("pr_ProductTitle", "").strip() for row in matches if row.get("pr_ProductTitle", "").strip()})
        totals = {
            column: sum(_as_int(row.get(column)) for row in matches)
            for column in INVENTORY_STOCK_COLUMNS
        }
        result[asin] = InventoryAggregate(
            asin=asin,
            match_count=len(matches),
            barcodes=" | ".join(barcodes),
            titles=" | ".join(titles),
            importtoys=totals["invt_Importtoys"],
            global_usa=totals["invt_GlobalUSA"],
            amazon=totals["invt_Amazon"],
            zapfilment=totals["invt_Zapfilment"],
        )
    return result


def _list_text(value: object, key: str | None = None) -> str:
    if not value:
        return ""
    parsed = value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return value
    if not isinstance(parsed, list):
        return str(parsed)
    if key:
        return "\n".join(str(item.get(key, "")) for item in parsed if isinstance(item, dict) and item.get(key))
    return "\n".join(str(item) for item in parsed if item)


def merge_issues_with_inventory(
    issue_rows: Iterable[dict],
    inventory: dict[str, InventoryAggregate],
) -> list[dict]:
    merged = []
    for source in issue_rows:
        asin = normalize_asin(source.get("asin"))
        stock = inventory.get(asin)
        merged.append({
            "Marketplace ID": source.get("marketplace_id", ""),
            "Country": source.get("country", ""),
            "Code": source.get("code", ""),
            "Page": source.get("page", ""),
            "ASIN": asin,
            "Scraped SKU": source.get("sku", ""),
            "Policy": source.get("policy", ""),
            "Reported Date": source.get("reported_date", ""),
            "Scraped Product Title": source.get("product_title", ""),
            "Enforcement": source.get("enforcement", ""),
            "Deadline": source.get("deadline", ""),
            "Impact": source.get("impact", ""),
            "Status": source.get("status", ""),
            "Messages": _list_text(source.get("messages")),
            "Inventory Matches": stock.match_count if stock else 0,
            "Inventory Barcode(s)": stock.barcodes if stock else "",
            "Inventory Product Title(s)": stock.titles if stock else "",
            "Importtoys": stock.importtoys if stock else 0,
            "Global USA": stock.global_usa if stock else 0,
            "Amazon": stock.amazon if stock else 0,
            "Zapfilment": stock.zapfilment if stock else 0,
            "Total Inventory": stock.total_inventory if stock else 0,
            "Raw Text": source.get("text", ""),
            "Raw Cells": _list_text(source.get("cells")),
            "Reference URLs": _list_text(source.get("links"), "url"),
        })
    return merged


def _unique_product_scope(merged_rows: Iterable[dict]) -> list[dict]:
    scope = {}
    for row in merged_rows:
        key = (row["Code"], row["ASIN"])
        if key not in scope:
            scope[key] = {
                "Country": row["Country"],
                "Code": row["Code"],
                "ASIN": row["ASIN"],
                "Inventory Product Title(s)": row["Inventory Product Title(s)"],
                "Importtoys": row["Importtoys"],
                "Global USA": row["Global USA"],
                "Amazon": row["Amazon"],
                "Zapfilment": row["Zapfilment"],
                "Total Inventory": row["Total Inventory"],
                "Issue Rows": 0,
            }
        scope[key]["Issue Rows"] += 1
    return sorted(scope.values(), key=lambda row: (row["Country"], row["ASIN"]))


def _pivot_source(merged_rows: Iterable[dict]) -> list[dict]:
    grouped = {}
    for row in merged_rows:
        key = (
            row["Country"],
            row["Code"],
            row["Policy"],
            row["Enforcement"],
            row["Status"],
            row["ASIN"],
        )
        if key not in grouped:
            grouped[key] = {
                "Country": row["Country"],
                "Code": row["Code"],
                "Policy": row["Policy"] or "Unparsed policy",
                "Enforcement": row["Enforcement"] or "Unspecified",
                "Status": row["Status"] or "Unspecified",
                "ASIN": row["ASIN"],
                "Issue Rows": 0,
                "Importtoys": row["Importtoys"],
                "Global USA": row["Global USA"],
                "Amazon": row["Amazon"],
                "Zapfilment": row["Zapfilment"],
                "Total Inventory": row["Total Inventory"],
            }
        grouped[key]["Issue Rows"] += 1
    return sorted(
        grouped.values(),
        key=lambda row: (row["Country"], row["Policy"], row["ASIN"]),
    )


def _write_table_sheet(
    workbook: Workbook,
    title: str,
    rows: list[dict],
    table_name: str,
    widths: dict[str, int] | None = None,
):
    sheet = workbook.create_sheet(title)
    headers = list(rows[0]) if rows else ["No data"]
    sheet.append(headers)
    for row in rows:
        sheet.append([_safe_text(row.get(header, "")) for header in headers])

    sheet.freeze_panes = "A2"
    sheet.sheet_view.showGridLines = False
    sheet.row_dimensions[1].height = 30
    for cell in sheet[1]:
        cell.fill = PatternFill("solid", fgColor=BLUE)
        cell.font = Font(color="FFFFFF", bold=True)
        cell.alignment = Alignment(vertical="center", wrap_text=True)

    if rows:
        table = Table(displayName=table_name, ref=sheet.dimensions)
        table.tableStyleInfo = TableStyleInfo(
            name="TableStyleMedium2",
            showFirstColumn=False,
            showLastColumn=False,
            showRowStripes=True,
            showColumnStripes=False,
        )
        sheet.add_table(table)

    widths = widths or {}
    for index, header in enumerate(headers, start=1):
        default_width = min(max(len(header) + 2, 12), 24)
        sheet.column_dimensions[get_column_letter(index)].width = widths.get(header, default_width)
        if header in {"Messages", "Raw Text", "Raw Cells", "Reference URLs", "Inventory Product Title(s)"}:
            for cell in sheet[get_column_letter(index)][1:]:
                cell.alignment = Alignment(vertical="top", wrap_text=True)
        elif header in {"Importtoys", "Global USA", "Amazon", "Zapfilment", "Total Inventory", "Issue Rows", "Inventory Matches"}:
            for cell in sheet[get_column_letter(index)][1:]:
                cell.number_format = "#,##0"
    return sheet


def _write_summary(
    workbook: Workbook,
    merged_rows: list[dict],
    product_scope: list[dict],
    inventory_path: Path,
):
    sheet = workbook["Summary"] if "Summary" in workbook.sheetnames else workbook.active
    sheet.title = "Summary"
    sheet.sheet_view.showGridLines = False
    sheet.merge_cells("A1:H1")
    sheet["A1"] = "Seller Central Policy Compliance"
    sheet["A1"].font = Font(name="Aptos Display", size=20, bold=True, color="FFFFFF")
    sheet["A1"].fill = PatternFill("solid", fgColor=BLUE)
    sheet["A1"].alignment = Alignment(vertical="center")
    sheet.row_dimensions[1].height = 38

    sheet["A3"] = "Generated"
    sheet["B3"] = datetime.now().replace(microsecond=0)
    sheet["B3"].number_format = "yyyy-mm-dd hh:mm"
    sheet["D3"] = "Inventory source"
    sheet["E3"] = inventory_path.name
    sheet.merge_cells("E3:H3")

    merged_end = max(len(merged_rows) + 1, 2)
    scope_end = max(len(product_scope) + 1, 2)
    sheet["A5"] = "Issue rows"
    sheet["B5"] = f"=COUNTA('Merged Issues'!E2:E{merged_end})"
    sheet["D5"] = "Unique country-ASINs"
    sheet["E5"] = f"=COUNTA('Product Scope'!C2:C{scope_end})"
    sheet["G5"] = "Inventory units affected"
    sheet["H5"] = f"=SUM('Product Scope'!I2:I{scope_end})"

    for cell_ref in ("A5", "D5", "G5"):
        sheet[cell_ref].fill = PatternFill("solid", fgColor=PALE_BLUE)
        sheet[cell_ref].font = Font(bold=True, color=BLUE)
    for cell_ref in ("B5", "E5", "H5"):
        sheet[cell_ref].font = Font(size=16, bold=True, color=TEAL)
        sheet[cell_ref].number_format = "#,##0"

    countries = sorted({row["Country"] for row in merged_rows if row.get("Country")})
    summary_headers = ["Country", "Issue rows", "Unique ASINs", "Affected inventory"]
    for column, header in enumerate(summary_headers, start=1):
        cell = sheet.cell(row=8, column=column, value=header)
        cell.fill = PatternFill("solid", fgColor=TEAL)
        cell.font = Font(color="FFFFFF", bold=True)
    for row_index, country in enumerate(countries, start=9):
        sheet.cell(row=row_index, column=1, value=country)
        sheet.cell(row=row_index, column=2, value=f'=COUNTIF(\'Merged Issues\'!B$2:B${merged_end},A{row_index})')
        sheet.cell(row=row_index, column=3, value=f'=COUNTIF(\'Product Scope\'!A$2:A${scope_end},A{row_index})')
        sheet.cell(row=row_index, column=4, value=f'=SUMIF(\'Product Scope\'!A$2:A${scope_end},A{row_index},\'Product Scope\'!I$2:I${scope_end})')
        for column in range(2, 5):
            sheet.cell(row=row_index, column=column).number_format = "#,##0"

    last_summary_row = max(8 + len(countries), 9)
    for row in sheet.iter_rows(min_row=8, max_row=last_summary_row, min_col=1, max_col=4):
        for cell in row:
            cell.border = Border(bottom=LIGHT_BORDER)

    note_row = last_summary_row + 3
    sheet.merge_cells(start_row=note_row, start_column=1, end_row=note_row, end_column=8)
    sheet.cell(
        note_row,
        1,
        "Pivot source data is available on the Pivot Data sheet. When desktop Microsoft Excel is available, the app also creates a native PivotTable on the Pivot sheet.",
    )
    sheet.cell(note_row, 1).fill = PatternFill("solid", fgColor=PALE_GREEN)
    sheet.cell(note_row, 1).alignment = Alignment(wrap_text=True, vertical="center")
    sheet.row_dimensions[note_row].height = 32

    for column, width in {"A": 25, "B": 17, "C": 18, "D": 23, "E": 22, "F": 4, "G": 26, "H": 18}.items():
        sheet.column_dimensions[column].width = width
    sheet.freeze_panes = "A8"


def create_compliance_workbook(
    issue_rows: Iterable[dict],
    inventory_path: Path | str,
    output_path: Path | str,
    *,
    create_native_pivot: bool = True,
) -> tuple[Path, str | None]:
    inventory_path = Path(inventory_path)
    output_path = Path(output_path)
    inventory_rows, inventory_headers = read_inventory_csv(inventory_path)
    inventory = aggregate_inventory(inventory_rows)
    merged_rows = merge_issues_with_inventory(list(issue_rows), inventory)
    if not merged_rows:
        raise ValueError("No scraped policy rows are available for the workbook")

    product_scope = _unique_product_scope(merged_rows)
    pivot_rows = _pivot_source(merged_rows)
    workbook = Workbook()
    workbook.calculation.fullCalcOnLoad = True
    workbook.calculation.forceFullCalc = True
    workbook.calculation.calcMode = "auto"

    _write_summary(workbook, merged_rows, product_scope, inventory_path)
    merged_sheet = _write_table_sheet(
        workbook,
        "Merged Issues",
        merged_rows,
        "MergedIssues",
        {
            "ASIN": 14,
            "Policy": 36,
            "Scraped Product Title": 38,
            "Inventory Product Title(s)": 42,
            "Messages": 55,
            "Raw Text": 75,
            "Reference URLs": 45,
        },
    )
    merged_sheet.conditional_formatting.add(
        f"V2:V{len(merged_rows) + 1}",
        FormulaRule(formula=["V2=0"], fill=PatternFill("solid", fgColor=PALE_RED)),
    )
    _write_table_sheet(workbook, "Product Scope", product_scope, "ProductScope")
    _write_table_sheet(workbook, "Pivot Data", pivot_rows, "PivotData")
    raw_inventory = [
        {header: (_as_int(row[header]) if header in INVENTORY_STOCK_COLUMNS else row.get(header, "")) for header in inventory_headers}
        for row in inventory_rows
    ]
    _write_table_sheet(
        workbook,
        "Inventory Source",
        raw_inventory,
        "InventorySource",
        {"pr_ASIN": 14, "pr_Barcode": 18, "pr_ProductTitle": 55},
    )
    pivot_sheet = workbook.create_sheet("Pivot", 1)
    pivot_sheet.sheet_view.showGridLines = False
    pivot_sheet["A1"] = "Policy Compliance PivotTable"
    pivot_sheet["A1"].font = Font(name="Aptos Display", size=18, bold=True, color=BLUE)
    pivot_sheet["A3"] = "The native PivotTable is generated here when desktop Microsoft Excel is available."
    pivot_sheet["A3"].font = Font(color="666666", italic=True)
    pivot_sheet.column_dimensions["A"].width = 42

    output_path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(output_path)

    pivot_warning = None
    pivot_created = False
    if create_native_pivot:
        try:
            add_native_pivot_table(output_path, len(pivot_rows) + 1, len(pivot_rows[0]))
            pivot_created = True
        except Exception as exc:  # Excel automation is optional and machine-dependent.
            pivot_warning = f"Native PivotTable was skipped: {exc}"

    return output_path, pivot_warning


def add_native_pivot_table(path: Path | str, source_rows: int, source_columns: int) -> None:
    """Create a true Excel PivotTable using locally installed desktop Excel."""
    import pythoncom
    import win32com.client

    path = Path(path).resolve()
    pythoncom.CoInitialize()
    excel = None
    workbook = None
    save_changes = False
    try:
        excel = win32com.client.DispatchEx("Excel.Application")
        excel.Visible = False
        excel.DisplayAlerts = False
        workbook = excel.Workbooks.Open(str(path))
        cache = workbook.PivotCaches().Create(SourceType=1, SourceData="PivotData")
        pivot = cache.CreatePivotTable(
            TableDestination="'Pivot'!R5C1",
            TableName="PolicyCompliancePivot",
        )
        pivot.PivotFields("Country").Orientation = 1
        pivot.PivotFields("Country").Position = 1
        pivot.PivotFields("Policy").Orientation = 1
        pivot.PivotFields("Policy").Position = 2
        pivot.PivotFields("Enforcement").Orientation = 1
        pivot.PivotFields("Enforcement").Position = 3
        pivot.PivotFields("Status").Orientation = 2
        pivot.PivotFields("Status").Position = 1
        pivot.AddDataField(pivot.PivotFields("Issue Rows"), "Total issue rows", -4157)
        pivot.AddDataField(
            pivot.PivotFields("Total Inventory"),
            "Affected inventory units",
            -4157,
        )
        pivot.TableStyle2 = "PivotStyleMedium9"
        pivot.RowAxisLayout(1)
        workbook.Save()
        save_changes = True
    finally:
        if workbook is not None:
            workbook.Close(SaveChanges=save_changes)
        if excel is not None:
            excel.Quit()
        pythoncom.CoUninitialize()

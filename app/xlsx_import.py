"""Excel data-collection workbooks → normalized CSV text for the CSV → CLI engine.

The File 1 / File 2 templates (built by app/excel_engine.py) are the contract:
a single-cell title/instruction band, a styled header row and data rows below
it (with a single-cell footer note at the bottom). This module reads a selected
sheet back into the documented CSV format (``object_type,name`` + the columns
of the matching sheet) that app/cli_generator.py parses to render vendor CLI
output.
"""
import csv
import io

from openpyxl import load_workbook

from .cli_generator import CSV_COLUMNS
from .errors import ValidationError
from .excel_engine import _object_type_specs
from .models import ALLOWED_OBJECT_TYPES

# Template sheet names -> object types (File 1 sheets). Hand-made sheets are
# detected by matching the header row against each object type's columns.
SHEET_OBJECT_TYPES = {
    "addresses": "address",
    "address groups": "address_group",
    "services": "service",
    "service groups": "service_group",
    "rules": "rule",
    "routes": "route",
    "zones": "zone",
    "interfaces": "interface",
    "ipsec tunnels": "ipsec_tunnel",
}

# Title/instruction bands live at the very top of a sheet; scan a small slice.
MAX_SCAN_ROWS = 50

# Footer/legend markers below the header row (single merged cells).
FOOTER_MARKERS = ("NXO Swiss Knife", "Legend:")


def load_workbook_from(stream):
    """Load an .xlsx workbook object from a file stream.

    Raises ValidationError with a clear message when the stream is not a
    readable xlsx workbook.
    """
    try:
        return load_workbook(stream, data_only=True)
    except Exception as exc:
        raise ValidationError(
            "Could not read the file — it must be a valid .xlsx workbook."
        ) from exc


def _spec_columns(object_type):
    spec = _object_type_specs("generic").get(object_type)
    return spec["columns"] if spec else []


def _header_map(object_type):
    """Map a lowercase header (or normalized column key) -> normalized key."""
    mapping = {}
    for key, header, _hint, _width in _spec_columns(object_type):
        mapping[str(header).strip().lower()] = key
        mapping[str(key).strip().lower()] = key
    return mapping


def _find_header_row(ws):
    """First row with at least two non-empty cells (title/instruction bands are single-cell)."""
    max_row = ws.max_row or 0
    for row_idx in range(1, min(max_row, MAX_SCAN_ROWS) + 1):
        values = [cell.value for cell in ws[row_idx]]
        non_empty = [v for v in values if v is not None and str(v).strip()]
        if len(non_empty) >= 2:
            return row_idx, values
    return None, None


def _data_rows(ws, header_row):
    """Yield (row_number, cells) for every data row below the header row."""
    max_row = ws.max_row or 0
    for row_idx in range(header_row + 1, max_row + 1):
        cells = [cell.value for cell in ws[row_idx]]
        non_empty = [v for v in cells if v is not None and str(v).strip()]
        if not non_empty:
            continue
        first_text = str(cells[0]).strip() if cells and cells[0] is not None else ""
        if any(first_text.startswith(marker) for marker in FOOTER_MARKERS):
            continue  # footer note / legend — not a data row
        yield row_idx, cells


def _detect_object_type(sheet_name, non_empty_values):
    """Map the sheet to an object type — template name first, else header-set match."""
    direct = SHEET_OBJECT_TYPES.get((sheet_name or "").strip().lower())
    if direct:
        return direct

    headers_lower = {str(v).strip().lower() for v in non_empty_values if str(v).strip()}
    best = None
    best_score = 0
    for object_type in ALLOWED_OBJECT_TYPES:
        mapping = _header_map(object_type)
        score = sum(1 for h in headers_lower if h in mapping)
        if score > best_score:
            best = object_type
            best_score = score
    if best and best_score >= 2:
        return best
    return None


def convert_sheet(wb, sheet_name):
    """Convert one workbook sheet into the documented CSV format.

    Returns ``(object_type, csv_text, warnings, data_rows)``.
    Raises ValidationError with a clear message when the sheet cannot be used.
    """
    if sheet_name not in wb.sheetnames:
        raise ValidationError(f"Sheet '{sheet_name}' is not in the workbook.")

    ws = wb[sheet_name]
    header_row, headers = _find_header_row(ws)
    if header_row is None:
        raise ValidationError(
            f"Sheet '{ws.title}' has no header row — it needs a row with at least two non-empty cells."
        )

    non_empty_positions = [
        (i, v) for i, v in enumerate(headers, start=1)
        if v is not None and str(v).strip()
    ]

    object_type = _detect_object_type(
        ws.title, [v for _i, v in non_empty_positions]
    )
    if object_type is None:
        raise ValidationError(
            f"Sheet '{ws.title}' is not recognized as an object sheet "
            "(expected one of: Addresses, Address Groups, Services, Service Groups, "
            "Rules, Routes, Zones, Interfaces, IPsec Tunnels)."
        )

    mapping = _header_map(object_type)
    csv_spec = CSV_COLUMNS[object_type]

    keys = []
    unknown_headers = []
    for _pos, header in non_empty_positions:
        key = mapping.get(str(header).strip().lower())
        if key is None:
            unknown_headers.append(str(header).strip())
            continue
        if key != "name" and key not in csv_spec:
            raise ValidationError(
                f"Sheet '{ws.title}' uses column '{header}' (key '{key}'), "
                f"which is not a column of the {object_type} sheet."
            )
        if key not in keys:
            keys.append(key)

    if "name" not in keys:
        raise ValidationError(
            f"Sheet '{ws.title}' has no name column — the template's first column is 'Name'."
        )

    data_keys = [k for k in keys if k != "name"]

    csv_buffer = io.StringIO()
    writer = csv.writer(csv_buffer)
    writer.writerow(["object_type", "name"] + data_keys)

    warnings = []
    data_rows = 0
    for _row_idx, cells in _data_rows(ws, header_row):
        cellmap = {}
        for pos, header in non_empty_positions:
            key = mapping.get(str(header).strip().lower())
            if key is None:
                continue
            value = cells[pos - 1] if pos - 1 < len(cells) else None
            cellmap[key] = "" if value is None else str(value).strip()
        if not any(cellmap.values()):
            continue
        writer.writerow(
            [object_type, cellmap.get("name", "")]
            + [cellmap.get(k, "") for k in data_keys]
        )
        data_rows += 1

    if unknown_headers:
        warnings.append(f"Ignored unknown columns: {', '.join(unknown_headers)}")

    return object_type, csv_buffer.getvalue(), warnings, data_rows


def list_sheets(wb):
    """Summarise the workbook's sheets for the picker.

    Returns a list of ``{name, object_type, rows}`` dicts. ``object_type`` is
    ``None`` when the sheet is not recognized as an object sheet.
    """
    result = []
    for ws in wb.worksheets:
        header_row, headers = _find_header_row(ws)
        if header_row is None:
            result.append({"name": ws.title, "object_type": None, "rows": 0})
            continue
        non_empty = [v for v in headers if v is not None and str(v).strip()]
        object_type = _detect_object_type(ws.title, non_empty)
        rows = sum(1 for _row_idx, _cells in _data_rows(ws, header_row))
        result.append(
            {"name": ws.title, "object_type": object_type, "rows": rows}
        )
    return result

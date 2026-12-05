"""Beautiful, vendor-specific Excel data-collection templates.

One sheet per object type (File 1) and an Interfaces / Zone Matrix
file (File 2 — the Zones sheet was removed). Each workbook is designed for *manual* population: a title
banner, an instruction band, a styled header row, frozen panes, a print
setup and alternating data rows. The contents are vendor specific — the
column set follows the normalized payload keys used by the export engine,
with labels adapted for Palo Alto Networks (PAN-OS) and Fortinet (FortiOS).

The engine uses openpyxl and returns in-memory bytes; callers send the bytes
with ``send_file`` so nothing is written to disk.
"""
from datetime import datetime, timezone
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Border, Side, Alignment
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.page import PageMargins
from openpyxl.worksheet.properties import PageSetupProperties
from openpyxl.formatting.rule import CellIsRule
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.header_footer import _HeaderFooterPart

# --- Palette (matches the NXO Swiss Knife design system) ---------------------
INK = "1a1f2e"
MUTED = "5a6578"
FAINT = "8b95a5"
ACCENT = "1d4ed8"
ACCENT_DARK = "1741a8"
SURFACE = "f5f7fa"
BORDER = "e0e4ea"
HEADER_FILL = "0f172a"
ROW_ALT = "f5f7fa"
AMBER_BG = "fef9e6"
AMBER_EDGE = "d97706"
AMBER_TEXT = "8b5a0d"
GREEN_FILL = "d1fae5"
GREEN_TEXT = "065f46"
RED_FILL = "fee2e2"
RED_TEXT = "b91c1c"

VENDOR_LABELS = {
    "paloalto": "Palo Alto Networks",
    "fortinet": "Fortinet",
}

DATA_ROWS = 30

# Sheet order of File 1 — one sheet per object type, in this order.
SHEET_ORDER = [
    "interface",
    "zone",
    "address",
    "address_group",
    "service",
    "service_group",
    "rule",
    "route",
    "ipsec_tunnel",
]

thin_side = Side(style="thin", color=BORDER)
thin_border = Border(left=thin_side, right=thin_side, bottom=thin_side, top=thin_side)
header_border = Border(bottom=Side(style="medium", color=ACCENT))

# ---------------------------------------------------------------------------
# Specs — one entry per object type. Each column is (key, header, hint, fixed_width).
# ``key`` mirrors the normalized payload key so the collected data can feed
# the CSV → CLI generator (app/cli_generator.py) directly.
# ---------------------------------------------------------------------------
def _spec(vendor, sheet_name, tab_color, title, description, instructions, columns):
    return {
        "sheet_name": sheet_name,
        "tab_color": tab_color,
        "title": title,
        "description": description,
        "instructions": instructions,
        "columns": columns,
    }


def template_object_types(vendor):
    """Public: the object types File 1 (Generate Template) covers for a
    vendor, in sheet order — used by the dashboard's Quick Actions stats."""
    return list(_object_type_specs(vendor))


def _object_type_specs(vendor):
    columns = {
        "address": [
            ("name", "Name", "Object name (must be unique)", 32),
            ("address", "IP / Mask / FQDN", "e.g. 10.0.0.4 or 10.0.0.0/24", 34),
            ("address_type", "Type", "ip | cidr | iprange | fqdn | interface", 20),
            ("description", "Description", "Free text", 38),
        ],
        "address_group": [
            ("name", "Name", "Group name", 32),
            ("members", "Members (comma separated)", "Addresses / ranges / FQDN names", 46),
            ("description", "Description", "Free text", 38),
        ],
        "service": [
            ("name", "Name", "Service name", 32),
            ("protocol", "Protocol", "tcp | udp | icmp | ip | any", 18),
            ("port", "Port / Range", "e.g. 80 or 8000-9000", 24),
            ("source_port", "Source Port", "Optional source range", 22),
            ("description", "Description", "Free text", 38),
        ],
        "service_group": [
            ("name", "Name", "Group name", 32),
            ("members", "Members (comma separated)", "Service names", 46),
            ("description", "Description", "Free text", 38),
        ],
        "rule": [
            ("name", "Name", "Rule name", 32),
            ("action", "Action", "allow | deny (Palo Alto) · accept | deny (Fortinet)", 20),
            ("source_zones", "Source zones", "Comma separated zones", 30),
            ("destination_zones", "Destination zones", "Comma separated zones", 30),
            ("sources", "Source addresses", "Comma separated address objects", 30),
            ("destinations", "Destination addresses", "Comma separated address objects", 30),
            ("services", "Services", "Comma separated service objects", 30),
            ("enabled", "Enabled", "yes | no", 14),
            ("description", "Description", "Free text", 38),
        ],
        "route": [
            ("name", "Name", "Route name", 32),
            ("network", "Destination network / prefix", "e.g. 10.0.0.0/24", 34),
            ("gateway", "Next hop / gateway", "e.g. 203.0.113.1", 34),
            ("description", "Description", "Free text", 38),
        ],
        "zone": [
            ("name", "Name", "Zone name", 32),
            ("members", "Member interfaces", "Comma separated interface names", 46),
            ("description", "Description", "Free text", 38),
        ],
        "interface": [
            ("name", "Name", "Interface name", 32),
            ("ip", "IP / Subnet", "e.g. 10.0.0.1/24", 34),
            ("type", "Type", "ethernet | management | vlan (Palo Alto) · physical | vlan | port1 (Fortinet)", 30),
            ("role", "Role", "e.g. mgmt | untrust | tunnel", 22),
            ("zone", "Zone", "Comma separated zone names", 28),
            ("alias", "Alias", "Optional friendly alias", 28),
            ("description", "Description", "Free text", 38),
        ],
        "ipsec_tunnel": [
            ("name", "Name", "Tunnel name", 32),
            ("tunnel_interface", "Tunnel interface", "e.g. tunnel.1", 28),
            ("peer_ip", "Peer IP", "e.g. 203.0.113.9", 28),
            ("description", "Description", "Free text", 38),
        ],
    }

    return {
        "interface": _spec(vendor, "Interfaces", "4f46e5", "Interfaces",
                          "Physical and virtual interfaces with addresses, role and zone.",
                          "One row per interface.",
                          columns["interface"]),
        "zone": _spec(vendor, "Zones", "0f766e", "Zones",
                      "Network zones — logical groups of interfaces.",
                      "One row per zone. The zone names here are the row/column headers of the Zone Matrix sheet.",
                      columns["zone"]),
        "address": _spec(vendor, "Addresses", "2563eb", "Addresses",
                         "Host addresses, ranges, FQDNs and groups used in policies.",
                         "One row per address. The name must be unique across the file. Use one of: ip, cidr, iprange, fqdn, interface.",
                         columns["address"]),
        "address_group": _spec(vendor, "Address Groups", "7c3aed", "Address Groups",
                              "Groups of named addresses, ranges or FQDNs used in policies.",
                              "One row per group. List the member object names comma separated.",
                              columns["address_group"]),
        "service": _spec(vendor, "Services", "059669", "Services",
                        "Protocol / port services used in security policies.",
                        "One row per service. Leave port empty for 'any' services.",
                        columns["service"]),
        "service_group": _spec(vendor, "Service Groups", "0891b2", "Service Groups",
                              "Named groups of services used in security policies.",
                              "One row per group. List the member service names comma separated.",
                              columns["service_group"]),
        "rule": _spec(vendor, "Rules", "dc2626", "Rules",
                      "Security / firewall rules with zones, addresses and services.",
                      "One row per rule. Zones and addresses are matched by name; leave a column empty to omit it.",
                      columns["rule"]),
        "route": _spec(vendor, "Routes", "d97706", "Routes",
                      "Static routes and next hops.",
                      "One row per route.",
                      columns["route"]),
        "ipsec_tunnel": _spec(vendor, "IPsec Tunnels", "be123c", "IPsec Tunnels",
                              "IPsec tunnel interfaces and peers.",
                              "One row per tunnel.",
                              columns["ipsec_tunnel"]),
    }


def _interfaces_spec():
    return _spec(
        "generic", "Interfaces", "4f46e5", "Interfaces",
        "Physical and virtual interfaces with addresses, role and zone.",
        "One row per interface. This should match the Interfaces sheet used for the zone matrix.",
        [
            ("name", "Name", "Interface name", 32),
            ("ip", "IP / Subnet", "e.g. 10.0.0.1/24", 34),
            ("type", "Type", "e.g. ethernet | vlan | management | port1", 30),
            ("zone", "Zone", "Zone this interface belongs to", 28),
            ("role", "Role", "e.g. mgmt | untrust | tunnel", 22),
            ("alias", "Alias", "Optional friendly alias", 28),
            ("description", "Description", "Free text", 38),
        ],
    )


# ---------------------------------------------------------------------------
# Sheet rendering
# ---------------------------------------------------------------------------
def _col_width_map(columns):
    """Column widths: the spec-driven minimum, never below the header, clamped."""
    widths = []
    for key, header, hint, fixed in columns:
        widths.append(min(max(len(header) + 4, fixed, 14), 52))
    return widths


def _setup_page(sheet, col_count, row_count):
    sheet.page_margins = PageMargins(left=0.35, right=0.35, top=0.4, bottom=0.4, header=0.15, footer=0.15)
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    sheet.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    sheet.print_options.horizontalCentered = True
    sheet.print_options.gridLines = False
    sheet.page_margins.footer = 0.15
    sheet.oddFooter.center = _HeaderFooterPart(text="NXO Swiss Knife — Data Collection Template")
    sheet.oddFooter.right = _HeaderFooterPart(text="Page &P of &N")


def _title_block(sheet, last_col, big_title, subtitle, instructions):
    """Title banner, big title, and an instruction band (all merged)."""
    letter = get_column_letter(last_col)
    sheet.merge_cells(f"A2:{letter}2")
    title = sheet["A2"]
    title.value = "NXO SWISS KNIFE  ·  DATA COLLECTION TEMPLATE"
    title.font = Font(name="Inter", size=8, bold=True, color="ffffff")
    title.fill = PatternFill("solid", fgColor=HEADER_FILL)
    title.alignment = Alignment(horizontal="center", vertical="center")
    sheet.row_dimensions[2].height = 26

    sheet.merge_cells(f"A3:{letter}3")
    big = sheet["A3"]
    big.value = big_title
    big.font = Font(name="Inter", size=24, bold=True, color=ACCENT_DARK)
    big.fill = PatternFill("solid", fgColor="ffffff")
    big.alignment = Alignment(horizontal="center", vertical="center")
    sheet.row_dimensions[3].height = 40

    sheet.merge_cells(f"A4:{letter}4")
    sub = sheet["A4"]
    sub.value = subtitle
    sub.font = Font(name="Inter", size=10, bold=False, color=MUTED)
    sub.fill = PatternFill("solid", fgColor="ffffff")
    sub.alignment = Alignment(horizontal="center", vertical="center")
    sheet.row_dimensions[4].height = 24

    # Instruction band
    sheet.merge_cells(f"A5:{letter}5")
    band = sheet["A5"]
    band.value = f"⚠  {instructions}"
    band.font = Font(name="Inter", size=9, bold=False, color=AMBER_TEXT, italic=True)
    band.fill = PatternFill("solid", fgColor=AMBER_BG)
    band.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    band.border = Border(bottom=Side(style="thin", color="e5e7eb"))
    sheet.row_dimensions[5].height = 34

    # Thin accent underline below the instruction band
    sheet.merge_cells(f"A6:{letter}6")
    underline = sheet["A6"]
    underline.fill = PatternFill("solid", fgColor=ACCENT)
    sheet.row_dimensions[6].height = 6


def _header_row(sheet, header_row, columns, last_col):
    for col_index, (key, header, hint, _w) in enumerate(columns, start=1):
        cell = sheet.cell(row=header_row, column=col_index, value=header)
        cell.font = Font(name="Inter", size=10, bold=True, color="ffffff")
        cell.fill = PatternFill("solid", fgColor=ACCENT)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = Border(
            right=Side(style="thin", color=ACCENT_DARK),
            bottom=Side(style="medium", color=ACCENT_DARK),
        )
    sheet.row_dimensions[header_row].height = 38


def _data_rows(sheet, header_row, columns, data_rows, last_col):
    first_data = header_row + 1
    last_data = first_data + data_rows - 1
    for row in range(first_data, last_data + 1):
        for col_index in range(1, last_col + 1):
            cell = sheet.cell(row=row, column=col_index, value=None)
            cell.font = Font(name="Inter", size=10, color=INK)
            cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=False)
            cell.border = Border(bottom=Side(style="thin", color=BORDER))
            if (row - first_data) % 2 == 1:
                cell.fill = PatternFill("solid", fgColor=ROW_ALT)
        sheet.row_dimensions[row].height = 24


def _footer_note(sheet, row, last_col, text):
    letter = get_column_letter(last_col)
    sheet.merge_cells(f"A{row}:{letter}{row}")
    cell = sheet[f"A{row}"]
    cell.value = text
    cell.font = Font(name="Inter", size=8, italic=True, color=FAINT)
    cell.alignment = Alignment(horizontal="center", vertical="center")


def _build_object_sheet(wb, vendor, spec, data_rows=DATA_ROWS):
    cols = spec["columns"]
    widths = _col_width_map(cols)

    sheet = wb.create_sheet(spec["sheet_name"])
    sheet.sheet_properties.tabColor = spec["tab_color"]
    sheet.sheet_view.showGridLines = False
    sheet.sheet_view.view = "normal"
    sheet.freeze_panes = f"A8"

    header_row = 7
    first_data = header_row + 1
    last_data = first_data + data_rows - 1

    _title_block(sheet, len(cols), spec["title"], spec["description"], spec["instructions"])
    _header_row(sheet, header_row, cols, len(cols))
    _data_rows(sheet, header_row, cols, data_rows, len(cols))
    _footer_note(
        sheet,
        last_data + 2,
        len(cols),
        f"NXO Swiss Knife — {VENDOR_LABELS.get(vendor, vendor)} — {spec['title']} · serial number as of {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')} UTC · one row per object — manual population",
    )

    # Columns
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width

    # Print setup / autofilter
    sheet.auto_filter.ref = f"A{header_row}:{get_column_letter(len(cols))}{last_data}"
    _setup_page(sheet, len(cols), 8 + data_rows)

    return sheet


def _build_zone_matrix_sheet(wb, vendor, zones=None):
    """Zone Matrix sheet — rows/columns are the zones created in the database.

    Zones are deduplicated (case-insensitive, first spelling kept) so each
    zone appears exactly once as a source row and a destination column. With
    no zones known, the grid starts blank for manual population. Each grid
    cell offers allow/deny from a dropdown; the diagonal cells (a zone reaching
    itself) are grey by default.
    """
    sheet = wb.create_sheet("Zone Matrix")
    sheet.sheet_properties.tabColor = "0f766e"
    sheet.sheet_view.showGridLines = False
    sheet.sheet_view.view = "normal"

    # Deduplicate + trim the created zones (case-insensitive).
    unique_zones = []
    seen = set()
    for name in (zones or []):
        label = (str(name) or "").strip()
        if not label:
            continue
        key = label.lower()
        if key in seen:
            continue
        seen.add(key)
        unique_zones.append(label)

    n = len(unique_zones)
    data_rows = n if n > 0 else 8
    data_cols = n if n > 0 else 10
    header_row = 7
    first_data = header_row + 1
    last_row = first_data + data_rows - 1
    last_col = 1 + data_cols
    letter_last = get_column_letter(last_col)

    if n > 0:
        instructions = (
            f"The matrix is pre-populated with the {n} zone{'s' if n != 1 else ''} created in the database, deduplicated. "
            "Click a cell and pick allow or deny from the dropdown — allow cells turn green, deny cells turn red. "
            "Grey cells are the zone reaching itself — not applicable. Blank = default deny."
        )
    else:
        instructions = (
            "No zones created in the database yet — the grid starts blank. Type or rename the column headers "
            "(destination zones) and the row headers (source zones), then click each cell and pick allow or deny "
            "from the dropdown."
        )

    _title_block(
        sheet, last_col,
        "Zone Matrix",
        f"{VENDOR_LABELS.get(vendor, vendor)} — which zones may reach which zones.",
        instructions,
    )

    # Corner cell
    corner = sheet[f"A{header_row}"]
    corner.value = "FROM ↓  ·  TO →"
    corner.font = Font(name="Inter", size=10, bold=True, color="ffffff")
    corner.fill = PatternFill("solid", fgColor=HEADER_FILL)
    corner.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    corner.border = Border(
        right=Side(style="thin", color=HEADER_FILL),
        bottom=Side(style="medium", color=HEADER_FILL),
    )

    # Column headers (destination zones)
    for col_index in range(2, last_col + 1):
        zone = unique_zones[col_index - 2] if col_index - 2 < n else ""
        cell = sheet.cell(row=header_row, column=col_index, value=zone or None)
        cell.font = Font(name="Inter", size=10, bold=True, color="ffffff")
        cell.fill = PatternFill("solid", fgColor=ACCENT)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = Border(
            right=Side(style="thin", color=ACCENT_DARK),
            bottom=Side(style="medium", color=ACCENT_DARK),
        )
    sheet.row_dimensions[header_row].height = 44

    # Row headers (source zones) + grid
    for row in range(first_data, last_row + 1):
        zone = unique_zones[row - first_data] if row - first_data < n else ""
        header = sheet.cell(row=row, column=1, value=zone or None)
        header.font = Font(name="Inter", size=10, bold=True, color=ACCENT_DARK)
        header.fill = PatternFill("solid", fgColor="e8effc")
        header.alignment = Alignment(horizontal="left", vertical="center", indent=1)
        header.border = Border(
            bottom=Side(style="thin", color=BORDER),
            right=Side(style="medium", color=ACCENT),
        )
        for col_index in range(2, last_col + 1):
            is_diagonal = n > 0 and (row - first_data) == (col_index - 2)
            cell = sheet.cell(row=row, column=col_index, value=None)
            cell.font = Font(name="Inter", size=10, color=INK)
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = Border(
                bottom=Side(style="thin", color=BORDER),
                right=Side(style="thin", color=BORDER),
            )
            # Grey diagonal by default: a zone reaching itself is not applicable.
            cell.fill = PatternFill("solid", fgColor="e5e7eb" if is_diagonal else "ffffff")
        sheet.row_dimensions[row].height = 30

    # Thin accent column for a total row? Skip — keep the grid clean.

    # Conditional formatting
    grid_first = f"B{first_data}"
    grid_last = f"{letter_last}{last_row}"
    grid_ref = f"{grid_first}:{grid_last}"
    for rule_value, fill, text_color in (
        ("allow", GREEN_FILL, GREEN_TEXT),
        ("ALLOW", GREEN_FILL, GREEN_TEXT),
        ("A", GREEN_FILL, GREEN_TEXT),
        ("deny", RED_FILL, RED_TEXT),
        ("DENY", RED_FILL, RED_TEXT),
        ("D", RED_FILL, RED_TEXT),
        ("BLOCK", RED_FILL, RED_TEXT),
        ("*", "fef3c7", "b45309"),
    ):
        sheet.conditional_formatting.add(
            grid_ref,
            CellIsRule(
                operator="equal",
                formula=[f'"{rule_value}"'],
                fill=PatternFill("solid", fgColor=fill),
                font=Font(size=10, bold=True, color=text_color),
            ),
        )

    # Dropdown: each grid cell offers allow / deny.
    dv = DataValidation(type="list", formula1='"allow,deny"', allow_blank=True)
    dv.error = "Pick allow or deny from the dropdown."
    dv.errorTitle = "Invalid value"
    dv.showErrorMessage = True
    dv.promptTitle = "Action"
    dv.prompt = "allow = the zone may reach it  ·  deny = blocked"
    dv.showInputMessage = True
    dv.add(grid_ref)
    sheet.add_data_validation(dv)

    # Freeze panes: rows 1..7 + column A
    sheet.freeze_panes = f"B{first_data}"

    # Legend below the grid
    legend_row = last_row + 2
    sheet.merge_cells(f"A{legend_row}:{letter_last}{legend_row}")
    legend = sheet[f"A{legend_row}"]
    legend.value = "Legend:  allow = green  ·  deny = red  ·  blank = default deny  ·  grey = same zone (n/a)"
    legend.font = Font(name="Inter", size=9, italic=True, color=MUTED)
    legend.alignment = Alignment(horizontal="center", vertical="center")

    # Widths
    sheet.column_dimensions["A"].width = 38
    for col_index in range(2, last_col + 1):
        sheet.column_dimensions[get_column_letter(col_index)].width = 22

    _setup_page(sheet, last_col, 8 + data_rows)
    sheet.sheet_view.zoomScale = 90
    return sheet


def _workbook_meta(wb, title, subtitle):
    wb.properties.title = title
    wb.properties.subject = "NXO Swiss Knife data collection template"
    wb.properties.creator = "NXO Swiss Knife"
    wb.properties.description = subtitle


def generate_objects_template(vendor, types=None):
    """File 1 — one sheet per selected object type, ready for manual population.

    ``types`` is the list of selected object types (``None`` = all types).
    Sheets are built in SHEET_ORDER, and only the selected types are included.
    Raises ValueError when no object type is selected.
    """
    vendor = (vendor or "").strip().lower()
    label = VENDOR_LABELS.get(vendor, "Generic")
    specs = _object_type_specs(vendor)

    if types is None:
        selected = list(SHEET_ORDER)
    else:
        requested = {str(t).strip().lower() for t in types if str(t).strip()}
        if not requested:
            raise ValueError("At least one object type is required.")
        unknown = sorted(requested - set(specs))
        if unknown:
            raise ValueError(f"Unknown object type: {', '.join(unknown)}.")
        selected = [t for t in SHEET_ORDER if t in requested]

    wb = Workbook()
    wb.remove(wb.active)
    _workbook_meta(
        wb,
        f"{label} — Object Templates",
        "One sheet per object type — for manual data collection.",
    )
    for object_type in selected:
        _build_object_sheet(wb, vendor, specs[object_type])
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def generate_interfaces_zones_template(vendor, zones=None):
    """File 2 — Interfaces sheet + a Zone Matrix sheet.

    The zone matrix is pre-populated with the zones created in the database
    (deduplicated, case-insensitive). The Zones sheet was removed.
    """
    vendor = (vendor or "").strip().lower()
    label = VENDOR_LABELS.get(vendor, "Generic")
    wb = Workbook()
    wb.remove(wb.active)
    _workbook_meta(
        wb,
        f"{label} — Interfaces & Zones",
        "Interfaces sheet and zone-based matrix — for manual data collection.",
    )

    # Interfaces sheet (same builder as object sheets)
    interfaces = _interfaces_spec()
    interfaces["description"] = f"{label} — Interfaces"
    interfaces["instructions"] = (
        "One row per interface. Set the zone this interface belongs to — the same "
        "names are used by the Zone Matrix sheet."
    )
    _build_object_sheet(wb, vendor, interfaces)

    # Zone Matrix sheet (pre-populated with the zones created in the database)
    _build_zone_matrix_sheet(wb, vendor, zones=zones)

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def build_template_bytes(vendor, kind, types=None, zones=None):
    """Return the in-memory bytes for a template kind.

    ``kind`` is either ``"objects"`` (File 1) or ``"interfaces_zones"`` (File 2).
    ``types`` selects the sheets of File 1 (``None`` = all types); ``zones``
    feeds the zone matrix of File 2.
    """
    kind = (kind or "").strip().lower()
    if kind == "objects":
        return generate_objects_template(vendor, types=types)
    if kind == "interfaces_zones":
        return generate_interfaces_zones_template(vendor, zones=zones)
    raise ValueError("kind must be 'objects' or 'interfaces_zones'.")


TEMPLATE_FILE_NAMES = {
    "objects": "{vendor}_object_templates.xlsx",
    "interfaces_zones": "{vendor}_interfaces_zones_template.xlsx",
}


def template_filename(vendor, kind):
    template = TEMPLATE_FILE_NAMES.get((kind or "").strip().lower())
    if template is None:
        raise ValueError("kind must be 'objects' or 'interfaces_zones'.")
    return template.format(vendor=vendor or "unknown")

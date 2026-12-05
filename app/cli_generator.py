"""CSV → CLI — convert a CSV of collected objects into vendor CLI output.

The CSV format is deliberately simple and mirrors the Excel data-collection
template — a leading ``object_type`` column followed by the ``name`` and
the columns of the matching sheet:

    object_type,name,address,address_type,description
    address,Web Server 1,10.0.0.4,ip,Cluster front end
    service,HTTPS,tcp,443,,Internal HTTPS
    service,SSH,tcp,22,,Admin SSH
    rule,Web to DB,allow,Web Tier,App Tier,HTTPS,Web? zones...

List-valued fields are comma separated (members, sources, destinations,
services, source zones, destination zones). ``enabled`` accepts yes/no.

The rows are normalised into the same object shape used by the export engine
(``object_type`` + ``name`` + ``payload``), then rendered with the vendor
parser's ``generate_config()`` — the same code path the project's export
function uses, so the CLI output round-trips through the same parsers.

Object types without a generation path in the vendor parsers (route,
ipsec_tunnel — see the known issues in PROJECT.md) are reported as skipped
rather than dropped silently.
"""
import csv
import io

from .models import ALLOWED_OBJECT_TYPES
from .vendors.factory import get_parser

# Documented CSV format: object_type, name, plus the columns of the
# matching Excel sheet (see app/excel_engine.py).
CSV_COLUMNS = {
    "address": ["address", "address_type", "description"],
    "address_group": ["members", "description"],
    "service": ["protocol", "port", "source_port", "description"],
    "service_group": ["members", "description"],
    "rule": ["action", "sources", "destinations", "services", "source_zones", "destination_zones", "enabled", "description"],
    "route": ["network", "gateway", "description"],
    "zone": ["members", "description"],
    "interface": ["ip", "type", "zone", "role", "alias", "description"],
    "ipsec_tunnel": ["tunnel_interface", "peer_ip", "description"],
}

LIST_COLUMNS = {"members", "sources", "destinations", "services", "source_zones", "destination_zones"}

TRUE_VALUES = {"yes", "y", "true", "1", "on"}
FALSE_VALUES = {"no", "n", "false", "0", "off"}

GENERATABLE_TYPES = {
    "address", "address_group", "service", "service_group", "rule", "zone", "interface",
}


def _split_list(value):
    if value is None:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _parse_enabled(value):
    if value is None:
        return None
    raw = str(value).strip().lower()
    if raw in TRUE_VALUES:
        return True
    if raw in FALSE_VALUES:
        return False
    return None


def _normalize_row(row, row_number, warnings):
    object_type = (row.get("object_type") or "").strip().lower()
    name = (row.get("name") or "").strip()

    if not object_type:
        warnings.append(f"Row {row_number}: missing object_type")
        return None
    if object_type not in ALLOWED_OBJECT_TYPES:
        warnings.append(f"Row {row_number}: unknown object_type '{object_type}' — skipped")
        return None
    if not name:
        warnings.append(f"Row {row_number} ({object_type}): missing name — skipped")
        return None

    payload = {}
    for column in CSV_COLUMNS[object_type]:
        value = (row.get(column) or "").strip()
        if not value:
            continue
        if column in LIST_COLUMNS:
            payload[column] = _split_list(value)
        elif column == "enabled":
            enabled = _parse_enabled(value)
            if enabled is None:
                warnings.append(f"Row {row_number} ({name}): enabled '{value}' is not yes/no — skipped")
                continue
            # The CLI generators read payload["disabled"]; store both.
            payload["disabled"] = not enabled
            payload["enabled"] = enabled
        elif column == "action":
            payload["action"] = value.lower()
        else:
            payload[column] = value

    description = (row.get("description") or "").strip()
    if description:
        payload["description"] = description

    return {
        "object_type": object_type,
        "name": name,
        "description": description or None,
        "payload": payload,
    }


def parse_csv_text(csv_text):
    """Parse the CSV text into normalised object dicts (+ warnings).

    Returns ``(objects, warnings)``.
    """
    warnings = []
    if csv_text is None:
        return [], ["No CSV content provided."]

    text = csv_text if isinstance(csv_text, str) else csv_text.decode("utf-8", errors="replace")
    if not text.strip():
        return [], ["No CSV content provided."]

    reader = csv.DictReader(io.StringIO(text))
    header = reader.fieldnames or []
    header_norm = {name.strip().lower() for name in header}

    if "object_type" not in header_norm or "name" not in header_norm:
        return [], [
            "CSV must start with an object_type and a name column "
            "(e.g. 'object_type,name,address,address_type,description').",
        ]

    objects = []
    for index, row in enumerate(reader, start=2):  # row 1 is the header
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items() if k}
        if not any(row.values()):
            continue
        normalized = _normalize_row(row, index, warnings)
        if normalized:
            objects.append(normalized)

    return objects, warnings


def generate_cli(vendor, objects):
    """Render the vendor CLI text for the given normalised objects.

    Returns ``(cli_text, warnings, object_count)``.
    """
    vendor = (vendor or "").strip().lower()
    warnings = []

    supported = [o for o in objects if o.get("object_type") in GENERATABLE_TYPES]
    skipped = [o for o in objects if o.get("object_type") not in GENERATABLE_TYPES]
    for obj in skipped:
        warnings.append(
            f"Skipped '{obj['name']}' ({obj['object_type']}): this type is captured for "
            "data collection but is not yet supported by the CLI generator."
        )

    if not supported:
        return "", warnings, 0

    parser = get_parser(vendor)

    serialized = []
    for obj in supported:
        item = dict(obj)
        item["firewall_name"] = None
        serialized.append(item)

    try:
        # Palo Alto renders its CLI in the set (show) format; other vendors
        # render their native CLI config text.
        format = "set" if vendor == "paloalto" else None
        text = parser.generate_config(serialized, context={}, format=format)
    except Exception as exc:  # parser failures surface as warnings, not crashes
        raise ValueError(f"Failed to generate CLI for vendor '{vendor}': {exc}") from exc

    return text, warnings, len(serialized)

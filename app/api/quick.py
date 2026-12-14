"""Quick Actions API — CSV → CLI, Excel templates, firewall audit.

Endpoints, mirroring the export function's generate-and-download pattern:

- ``POST /api/quick/cli``      JSON body ``{vendor, csv}`` → generated CLI text
- ``POST /api/quick/xlsx/sheets``  multipart ``file`` (.xlsx) → sheet summary list
- ``POST /api/quick/cli-xlsx`` multipart ``file`` + optional ``sheet`` → generated CLI text
- ``POST /api/quick/templates`` JSON body ``{vendor, kind, types, zones}`` → .xlsx download
- ``GET  /api/quick/feeds``     query ``refresh=1`` (optional forced refresh) → per-feed
  status of the audit's security feeds (consulted periodically: 1 h TTL on
  page load, 15 min TTL when auditing, cache in ``instance/feeds_cache.json``)
- ``POST /api/quick/audit``     JSON body ``{firewall_id? | vendor?, firmware_version?,
  cves?, severities?, critical_only?, hide_patched?}`` → the known vulnerabilities
  for the selected firewall (vendor + firmware version), matched against the
  periodically consulted feeds (vendor advisories, CERT-FR / ANSSI French
  sources, CISA KEV, NVD). ``severities`` (a list, or a single string) narrows
  the result to the given severity levels; a firewall-less CVE/severity filter
  needs no vendor (the filter finds the items across all vendors). A written
  ``firmware_version`` is checked against the vendor's hardcoded supported
  lines (app/vendors/fortinet.py / paloalto.py — 400 when the line is not
  supported).
- ``POST /api/quick/reports/generate`` JSON body ``{vendor, firmware_version?,
  sections[], item{...}}`` → the one-page A4 PDF of one audited vulnerability
  (stored in ``instance/reports/`` + one generated-reports record, returned
  with its ``/reports/<id>`` open URL).
- ``DELETE /api/quick/reports/<id>`` → removes one generated report from the
  history list (the database record + its PDF file in ``instance/reports/``).

``kind`` is ``objects`` (File 1: one sheet per selected object type) or
``interfaces_zones`` (File 2: Interfaces + Zone Matrix).

``types`` — File 1 only; a list of selected object type names (missing = all
types). It must not be empty.

``zones`` — File 2 only; the list of zone names created in the database
(used to pre-populate the zone matrix, deduplicated case-insensitively).
"""
import logging
import os
from datetime import datetime, timezone

from flask import Blueprint, current_app, jsonify, request, send_file

from ..cli_generator import parse_csv_text, generate_cli
from ..errors import ValidationError
from ..excel_engine import VENDOR_LABELS, build_template_bytes, template_filename
from ..feeds import FEEDS_TTL, refresh_feeds, run_audit
from ..extensions import db
from ..models import ALLOWED_OBJECT_TYPES, Firewall, GeneratedReport
from ..xlsx_import import convert_sheet, list_sheets, load_workbook_from
from ..vendors.factory import (
    firmware_line,
    registered_vendors,
    supported_firmware_lines,
)

quick_bp = Blueprint("quick", __name__)

logger = logging.getLogger(__name__)

# MIME type for an xlsx workbook (Excel 2007+).
XLSX_MIMETYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@quick_bp.errorhandler(ValidationError)
def handle_validation_error(error):
    return jsonify(error=str(error)), getattr(error, "status", 400)


def _get_vendor():
    data = request.get_json(force=True, silent=True) or {}
    vendor = (data.get("vendor") or "").strip().lower()

    if not vendor:
        raise ValidationError("vendor is required.")
    if vendor not in registered_vendors():
        raise ValidationError(f"Unsupported vendor '{vendor}'.")

    return vendor, data


def _get_vendor_form():
    vendor = (request.form.get("vendor") or "").strip().lower()

    if not vendor:
        raise ValidationError("vendor is required.")
    if vendor not in registered_vendors():
        raise ValidationError(f"Unsupported vendor '{vendor}'.")

    return vendor


def _xlsx_workbook_from_request():
    """Extract and load the .xlsx file from the multipart request."""
    file = request.files.get("file")

    if file is None or not file.filename:
        raise ValidationError("file is required (.xlsx workbook).")
    if not file.filename.lower().endswith(".xlsx"):
        raise ValidationError("Only .xlsx files are supported.")

    return file, load_workbook_from(file.stream)


def _cli_filename(vendor):
    return f"{vendor}_cli_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}.txt"


@quick_bp.route("/api/quick/cli", methods=["POST"])
def csv_to_cli():
    """Generate a vendor CLI file from a CSV of collected objects.

    Returns the generated text as JSON so the page can show it as a preview
    and the download button can use it directly.
    """
    vendor, data = _get_vendor()
    csv_text = data.get("csv")

    if not csv_text or not str(csv_text).strip():
        raise ValidationError("csv is required (the CSV text of collected objects).")

    objects, parse_warnings = parse_csv_text(csv_text)
    cli_text, gen_warnings, object_count = generate_cli(vendor, objects)

    if object_count == 0 and not parse_warnings and not gen_warnings:
        raise ValidationError("No valid objects found in the CSV.")

    filename = _cli_filename(vendor)
    return jsonify(
        status="ok",
        filename=filename,
        text=cli_text,
        object_count=object_count,
        warnings=parse_warnings + gen_warnings,
    ), 200


def _selected_types(data, kind):
    """Validate the File 1 sheet selection.

    Returns ``None`` when the ``types`` key is absent (back-compat: all sheets),
    a deduplicated list of selected object types otherwise. Raises ValidationError
    when the selection is empty or contains an unsupported type.
    """
    if kind != "objects":
        return None

    raw = data.get("types")
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValidationError("types must be a list of object type names.")

    selected = []
    for item in raw:
        object_type = str(item or "").strip().lower()
        if not object_type:
            continue
        if object_type not in ALLOWED_OBJECT_TYPES:
            raise ValidationError(f"Unsupported object type '{object_type}'.")
        if object_type not in selected:
            selected.append(object_type)

    if not selected:
        raise ValidationError("At least one object type is required to generate File 1.")
    return selected


def _zone_names(data, kind):
    """Validate the File 2 zone matrix input (zone names, deduplicated)."""
    if kind != "interfaces_zones":
        return None

    raw = data.get("zones")
    if not isinstance(raw, list):
        return []

    zones = []
    seen = set()
    for item in raw:
        name = str(item or "").strip()
        if not name:
            continue
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        zones.append(name)
    return zones


@quick_bp.route("/api/quick/xlsx/sheets", methods=["POST"])
def list_workbook_sheets():
    """Return a summary of the workbook's sheets (name, object type, rows)."""
    file = request.files.get("file")
    if file is None or not file.filename:
        raise ValidationError("file is required (.xlsx workbook).")
    if not file.filename.lower().endswith(".xlsx"):
        raise ValidationError("Only .xlsx files are supported.")

    wb = load_workbook_from(file.stream)

    return jsonify(filename=file.filename, sheets=list_sheets(wb))


@quick_bp.route("/api/quick/cli-xlsx", methods=["POST"])
def cli_xlsx_generate():
    """Generate a vendor CLI file from one sheet of an .xlsx data workbook.

    When the workbook has more than one sheet, the ``sheet`` form field must
    name the sheet to generate the CLI from — otherwise the response carries
    the ``needs_sheet`` status and the sheet summary list.
    """
    vendor = _get_vendor_form()
    file, wb = _xlsx_workbook_from_request()
    sheet_name = (request.form.get("sheet") or "").strip()

    if len(wb.sheetnames) > 1 and not sheet_name:
        return jsonify(
            status="needs_sheet",
            message="The workbook has multiple sheets — pick the sheet to generate the CLI from.",
            sheets=list_sheets(wb),
        ), 400

    if not sheet_name:
        sheet_name = wb.sheetnames[0]

    object_type, csv_text, warnings, data_rows = convert_sheet(wb, sheet_name)

    objects, parse_warnings = parse_csv_text(csv_text)
    cli_text, gen_warnings, object_count = generate_cli(vendor, objects)

    if object_count == 0 and not parse_warnings and not gen_warnings:
        raise ValidationError(f"No valid objects found in sheet '{sheet_name}'.")

    logger.info("Generated CLI from sheet '%s' (%s) for vendor %s.", sheet_name, object_type, vendor)

    return jsonify(
        status="ok",
        filename=_cli_filename(vendor),
        text=cli_text,
        object_count=object_count,
        warnings=parse_warnings + gen_warnings + warnings,
        sheet=sheet_name,
        data_rows=data_rows,
    ), 200


@quick_bp.route("/api/quick/templates", methods=["POST"])
def generate_template():
    """Generate a vendor-specific Excel data-collection template (.xlsx)."""
    vendor, data = _get_vendor()
    kind = (data.get("kind") or "").strip().lower()

    if kind not in ("objects", "interfaces_zones"):
        raise ValidationError("kind must be 'objects' or 'interfaces_zones'.")

    try:
        buf = build_template_bytes(
            vendor,
            kind,
            types=_selected_types(data, kind),
            zones=_zone_names(data, kind),
        )
        filename = template_filename(vendor, kind)
    except (ValueError, TypeError) as exc:
        raise ValidationError(str(exc)) from exc

    logger.info("Generated %s template for vendor %s.", kind, vendor)

    return send_file(
        buf,
        mimetype=XLSX_MIMETYPE,
        as_attachment=True,
        download_name=filename,
    )


# ---------------------------------------------------------------------------
# Firewall audit (RSS / JSON security feed aggregator — see app/feeds.py)
# ---------------------------------------------------------------------------


@quick_bp.route("/api/quick/feeds", methods=["GET"])
def feeds_status():
    """Consult the audit security feeds (periodically — cached on disk).

    Called at page load; with ``refresh=1`` it forces a fresh network pass.
    Returns the catalog joined with the per-feed status (ok / error / never,
    item counts, last consultation time) and the cache age / TTLs.
    """
    force = request.args.get("refresh") in ("1", "true", "yes")
    return jsonify(refresh_feeds(ttl=FEEDS_TTL if not force else 0, force=force)), 200


@quick_bp.route("/api/quick/audit", methods=["POST"])
def audit():
    """Audit one firewall (or a vendor + firmware version) against the feeds.

    The feeds are consulted first (re-fetched when the cache is older than
    the 15-min audit TTL, or always when ``refresh`` is true). The result is
    the list of known critical vulnerabilities for the firewall's vendor and
    firmware version, each with a verdict (vulnerable / may-be-affected /
    patched / review / info), its severity, the CVEs and the source feed.
    """
    data = request.get_json(force=True, silent=True) or {}
    firewall_id = data.get("firewall_id")
    vendor = (data.get("vendor") or "").strip().lower()
    firmware_version = (data.get("firmware_version") or "").strip() or None
    cves_raw = data.get("cves") or []
    cves = [str(c).strip().upper() for c in cves_raw if str(c).strip()] if isinstance(cves_raw, list) else []
    severities_raw = data.get("severities") if data.get("severities") is not None else data.get("severity")
    if isinstance(severities_raw, list):
        severities = [str(s).strip().lower() for s in severities_raw]
    elif severities_raw:
        severities = [str(severities_raw).strip().lower()]
    else:
        severities = []
    severities = [s for s in severities if s in ("critical", "high", "medium", "low", "info")]
    # No "Critical only" toggle anymore: the audit lists every known
    # vulnerability of the vendor (the severity select narrows the result).
    critical_only = bool(data.get("critical_only", False))
    hide_patched = bool(data.get("hide_patched", True))
    force_refresh = data.get("refresh") in (True, "1", "true", "yes")

    firewall = None
    if firewall_id:
        firewall = Firewall.query.get_or_404(firewall_id)
        vendor = firewall.vendor
        if not firmware_version:
            firmware_version = firewall.firmware_version
    else:
        if not vendor and not cves and not severities:
            raise ValidationError("firewall_id or vendor or a CVE/severity filter is required.")
        if vendor and vendor not in registered_vendors():
            raise ValidationError(f"Unsupported vendor '{vendor}'. " f"Supported: {', '.join(registered_vendors())}")

    # The firmware field's written value must be in the vendor's hardcoded
    # supported list (app/vendors/<vendor>.py — SUPPORTED_FIRMWARE_VERSIONS);
    # the line is derived from the value ("7.4.14" -> "7.4.x"). An empty
    # version stays allowed (the audit falls back to the no-version verdicts).
    if firmware_version:
        line = firmware_line(firmware_version)
        supported = supported_firmware_lines(vendor)
        if not line or line not in supported:
            label = VENDOR_LABELS.get(vendor, vendor or "?")
            raise ValidationError(
                f"Firmware version '{firmware_version}' is not in the supported {label} list — "
                f"supported lines: {', '.join(supported)}."
            )

    logger.info(
        "Audit requested: %s / %s (refresh=%s).",
        (firewall.name if firewall else vendor),
        firmware_version or "(no version)",
        force_refresh,
    )

    result = run_audit(
        vendor,
        firmware_version=firmware_version,
        cves=cves or None,
        severities=severities or None,
        critical_only=critical_only,
        hide_patched=hide_patched,
        refresh=force_refresh,
    )
    result["firewall"] = (
        {"id": firewall.id, "name": firewall.name, "vendor": vendor, "firmware_version": firewall.firmware_version}
        if firewall
        else {"vendor": vendor, "firmware_version": firmware_version}
    )
    return jsonify(result), 200


# ---------------------------------------------------------------------------
# Generated report history (the Audit "Generate report" wizard)
# ---------------------------------------------------------------------------

REPORT_HISTORY_LIMIT = 50  # the history list keeps the 50 most recent reports
REPORT_HISTORY_TAIL = 100  # safety cap on the API response


@quick_bp.route("/api/quick/reports", methods=["GET"])
def report_history():
    """The history list of the generated A4 reports (newest first).

    Feeds the "Report history" section of the Audit page and the
    strip on the /report page. Cap: the 100 most recent records.
    """
    reports = (
        GeneratedReport.query.order_by(GeneratedReport.created_at.desc(), GeneratedReport.id.desc())
        .limit(REPORT_HISTORY_TAIL)
        .all()
    )
    return jsonify(total=len(reports), reports=[r.to_dict() for r in reports]), 200


@quick_bp.route("/api/quick/reports/<int:report_id>", methods=["DELETE"])
def delete_report(report_id):
    """Delete one record from the generated-reports history list.

    Removes the database record and — when the record carries one — its PDF
    file on disk (``instance/reports/``). Legacy records (the old wizard's
    bookmarkable /report HTML URL) carry no file: only the row goes away.
    """
    record = GeneratedReport.query.get(report_id)
    if record is None:
        error = ValidationError(f"No generated report with id {report_id}.")
        error.status = 404
        raise error

    file_path = record.file_path
    db.session.delete(record)
    db.session.commit()

    if file_path:
        try:
            os.remove(file_path)
        except OSError:
            logger.warning(
                "Report %s deleted, but its PDF file could not be removed: %s",
                report_id,
                file_path,
            )

    logger.info("Report %s deleted from the history list.", report_id)
    return jsonify(deleted=report_id), 200


@quick_bp.route("/api/quick/reports", methods=["POST"])
def record_report():
    """Store one generated report in the history list.

    Called by the wizard right before it opens the generated /report URL:
    body ``{mode, vendor?, firmware?, severities?, cves?, sections?, items?,
    url}``. ``mode`` is ``vendor`` (vendor + firmware line + severity) or
    ``cve`` (a CVE, optionally one vendor). ``items`` is the list of the
    filtered item ids the report renders. The record carries the
    bookmarkable report ``url`` — opening the same URL again does NOT create
    a new history entry (only an explicit generation does).
    """
    from ..api.routes import current_user

    data = request.get_json(force=True, silent=True) or {}
    mode = (data.get("mode") or "").strip().lower()
    if mode not in ("vendor", "cve"):
        raise ValidationError("mode must be 'vendor' or 'cve'.")

    vendor = (data.get("vendor") or "").strip().lower() or None
    if vendor and vendor not in registered_vendors():
        raise ValidationError(f"Unsupported vendor '{vendor}'.")
    firmware = (data.get("firmware") or "").strip() or None
    if mode == "vendor" and not vendor:
        raise ValidationError("vendor is required in vendor mode.")

    def _string_list(value, field, limit=None):
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValidationError(f"{field} must be a list.")
        seen, out = set(), []
        for entry in value:
            text = str(entry or "").strip()
            if text and text not in seen:
                seen.add(text)
                out.append(text)
            if limit and len(out) >= limit:
                break
        return out

    severities = [s for s in _string_list(data.get("severities"), "severities") if s in ("critical", "high", "medium", "low", "info")]
    cves = [c.upper() for c in _string_list(data.get("cves"), "cves", limit=20)]
    sections = [s for s in _string_list(data.get("sections"), "sections") if s in ("facts", "description", "releases", "remediation", "details")]
    items = _string_list(data.get("items"), "items", limit=200)

    if mode == "cve" and not cves:
        raise ValidationError("cves is required in cve mode.")
    if not sections:
        raise ValidationError("At least one report section is required.")

    url = (data.get("url") or "").strip()
    if not (url.startswith("/report") or url.startswith("/reports/")):
        raise ValidationError("url must be the generated report URL (/report… or /reports/<id>).")

    record = GeneratedReport(
        mode=mode,
        vendor=vendor,
        firmware=firmware,
        severities=severities,
        cves=cves,
        sections=sections,
        item_count=len(items),
        item_ids=items,
        url=url,
        user=current_user() or "system",
    )
    db.session.add(record)
    db.session.commit()

    logger.info("Report %s stored in the history list (%s).", record.id, url)
    return jsonify(record.to_dict()), 201


@quick_bp.route("/api/quick/reports/generate", methods=["POST"])
def generate_report():
    """Generate the one-page A4 PDF of one audited vulnerability.

    The per-item "Generate report" action of the Audit results list
    (the form carries the report content — the sections to include — only).
    Body: ``{vendor, firmware_version?, sections[], item{...}}`` where
    ``item`` is the clicked audit row (title, CVEs, severity, verdict,
    version ranges, source, …). The PDF is stored in ``instance/reports/``,
    one generated-reports record is written (``url`` → ``/reports/<id>`` —
    open, plus ``/reports/<id>/download``) and the record is returned.
    """
    from ..api.routes import current_user
    from ..pdf_report import build_vulnerability_pdf
    from ..views import REPORT_PRODUCT_LABELS

    data = request.get_json(force=True, silent=True) or {}
    vendor = (data.get("vendor") or "").strip().lower()
    if vendor not in registered_vendors():
        raise ValidationError(f"Unsupported vendor '{vendor}'.")

    firmware = (data.get("firmware_version") or "").strip() or None
    if firmware:
        line = firmware_line(firmware)
        if not line or line not in supported_firmware_lines(vendor):
            raise ValidationError(
                f"Firmware version '{firmware}' is not in the supported "
                f"{VENDOR_LABELS.get(vendor, vendor)} list — "
                f"supported lines: {', '.join(supported_firmware_lines(vendor))}."
            )

    sections_raw = data.get("sections") or []
    if not isinstance(sections_raw, list):
        raise ValidationError("sections must be a list (the report content selection).")
    sections = [s for s in sections_raw if s in ("facts", "description", "releases", "remediation", "details")]
    if not sections:
        raise ValidationError("At least one report section is required.")

    item = data.get("item") or {}
    if not isinstance(item, dict) or not (item.get("title") or item.get("cves")):
        raise ValidationError("item (the audited vulnerability) is required.")

    cves = [str(c).strip().upper() for c in (item.get("cves") or []) if str(c).strip()]
    item_id = str(item.get("id") or (cves[0] if cves else "") or item.get("title") or "").strip()

    # The one-page A4 PDF of the clicked vulnerability (the adequate CVE(s),
    # only the selected sections).
    pdf_bytes = build_vulnerability_pdf(
        vendor,
        VENDOR_LABELS.get(vendor, vendor),
        REPORT_PRODUCT_LABELS.get(vendor, "Firewall"),
        firmware,
        item,
        sections,
    )

    # Store the file in the instance folder (gitignored, like the exports).
    reports_dir = os.path.join(current_app.instance_path, "reports")
    os.makedirs(reports_dir, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    cve_part = cves[0].lower().replace("-", "_") if cves else "advisory"
    filename = f"audit_report_{stamp}_{cve_part}.pdf"
    file_path = os.path.join(reports_dir, filename)
    with open(file_path, "wb") as handle:
        handle.write(pdf_bytes)

    record = GeneratedReport(
        mode="cve",
        vendor=vendor,
        firmware=firmware,
        severities=[item["severity"]] if item.get("severity") else [],
        cves=cves,
        sections=sections,
        item_count=1,
        item_ids=[item_id],
        filename=filename,
        file_path=file_path,
        url="/",  # the open URL needs the record id — set after the flush below
        user=current_user() or "system",
    )
    db.session.add(record)
    db.session.flush()  # the record needs its id for the open URL
    record.url = f"/reports/{record.id}"
    db.session.commit()

    logger.info("Report %s generated (%s).", record.id, filename)
    return jsonify(record.to_dict()), 201

import json
import os

from flask import (
    Blueprint,
    abort,
    current_app,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    send_file,
)
from sqlalchemy.exc import IntegrityError

from .models import (
    ALLOWED_OBJECT_TYPES,
    ConfigObject,
    ExportRecord,
    Firewall,
    ModificationHistory,
    Project,
    db,
)
from .api.routes import current_user
from .vendors.factory import registered_vendors
from . import forms  # Import forms module


views_bp = Blueprint("views", __name__)

# Product line label per vendor (the "FortiOS" / "PAN-OS" in the report).
REPORT_PRODUCT_LABELS = {
    "fortinet": "FortiOS",
    "paloalto": "PAN-OS",
}
REPORT_SEVERITIES = ["critical", "high", "medium", "low", "info"]
# Report sections the wizard can request ("what to include").
REPORT_SECTIONS = ["facts", "description", "releases", "remediation", "details"]
# How many generated reports the history lists keep / render.
REPORT_HISTORY_LIMIT = 50
REPORT_HISTORY_STRIP = 10  # the compact strip on the /report page


def _report_history(limit=REPORT_HISTORY_LIMIT):
    """The generated-reports history list (newest first) as template dicts."""
    from .models import GeneratedReport

    reports = (
        GeneratedReport.query.order_by(GeneratedReport.created_at.desc(), GeneratedReport.id.desc())
        .limit(limit)
        .all()
    )
    return [r.to_dict() for r in reports]


def _all_firewalls():
    """All active (non-deleted) firewalls, ordered by name."""
    return (
        Firewall.query.filter(Firewall.is_deleted == False)  # noqa: E712
        .order_by(Firewall.name)
        .all()
    )


def _project_name_conflict(name):
    """Friendly error message for a project name collision on create/rename.

    A project in the trash keeps its (unique) name reserved until it is
    restored — there is no permanent-delete in the UI yet.
    """
    shadow = Project.query.filter_by(name=name, is_deleted=True).first()

    if shadow is not None:
        return f"Project '{name}' is in the trash — restore it from the Trash page first."

    return "A project with this name already exists."


# Reference lists of the models each vendor supports (markdown snapshots of
# the vendors' compatibility matrices, kept in app/vendors/sources/). The
# firewall forms turn the "Model" field into a searchable select over these
# lists.
SUPPORTED_MODEL_FILES = {
    "paloalto": "paloalto_models.md",
    "fortinet": "fortinet_models.md",
}


def _supported_models():
    """Supported firewall models per vendor, as flat lists of model lines.

    Each markdown file lists its models as plain lines below ``## `` section
    headers (the metadata above the first header is ignored); duplicate
    lines are collapsed, order is preserved. A missing or unreadable file
    yields an empty list, so the form field simply degrades to plain free
    text.
    """
    sources_dir = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "vendors", "sources"
    )

    models = {}

    for vendor, filename in SUPPORTED_MODEL_FILES.items():
        entries = []

        try:
            with open(os.path.join(sources_dir, filename), encoding="utf-8") as handle:
                in_section = False

                for line in handle:
                    stripped = line.strip()

                    if stripped.startswith("## "):
                        in_section = True
                    elif in_section and stripped and not stripped.startswith("#"):
                        if stripped not in entries:
                            entries.append(stripped)
        except OSError:
            pass

        models[vendor] = entries

    return models


def _project_form(formdata=None):
    form = forms.ProjectForm(formdata)
    form.set_firewall_choices(_all_firewalls())
    return form


# Columns rendered by the object list page, per object type.
# Each entry is [header, key-path]; "payload.*" resolves into the normalized
# JSON payload, "_summary" / "_enabled" are computed client-side.
TYPE_COLUMNS = {
    "address": [
        ["Name", "name"],
        ["Address", "payload.address"],
        ["Type", "payload.address_type"],
        ["Description", "description"],
        ["Updated by", "updated_by"],
    ],
    "address_group": [
        ["Name", "name"],
        ["Members", "payload.members"],
        ["Description", "description"],
        ["Updated by", "updated_by"],
    ],
    "service": [
        ["Name", "name"],
        ["Protocol", "payload.protocol"],
        ["Port", "payload.port"],
        ["Source port", "payload.source_port"],
        ["Description", "description"],
        ["Updated by", "updated_by"],
    ],
    "service_group": [
        ["Name", "name"],
        ["Members", "payload.members"],
        ["Updated by", "updated_by"],
    ],
    "rule": [
        ["Name", "name"],
        ["Action", "payload.action"],
        ["Sources", "payload.sources"],
        ["Destinations", "payload.destinations"],
        ["Services", "payload.services"],
        ["Source zones", "payload.source_zones"],
        ["Dest. zones", "payload.destination_zones"],
        ["Enabled", "_enabled"],
        ["Description", "description"],
    ],
    "interface": [
        ["Name", "name"],
        ["IP", "payload.ip"],
        ["Type", "payload.type"],
        ["Role", "payload.role"],
        ["Alias", "payload.alias"],
    ],
    "zone": [
        ["Name", "name"],
        ["Members", "payload.members"],
    ],
}

GENERIC_COLUMNS = [
    ["ID", "id"],
    ["Type", "object_type"],
    ["Name", "name"],
    ["Firewall", "firewall_name"],
    ["Key values", "_summary"],
    ["Updated by", "updated_by"],
]


def _human_size(num_bytes):
    """Human-readable size for the project page export list."""
    size = float(num_bytes or 0)

    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


def _project_stats(project):
    """Per-firewall, per-type object statistics for a project.

    Returns a dict with:
      firewalls: [{id, name, total, types: {type: n}, modified: {type: n},
                  deleted: {type: n}, last_sync_at}]
      types: canonical list of the types present in the project (or all 9 when empty)
      totals: {objects, modified, types}
      last_import: iso timestamp of the most recent firewall import (or None)
    """
    firewalls = (
        Firewall.query.filter_by(project_id=project.id)
        .filter(Firewall.is_deleted == False)  # noqa: E712
        .order_by(Firewall.name)
        .all()
    )
    firewall_ids = [fw.id for fw in firewalls]

    type_counts = {}

    if firewall_ids:
        rows = (
            db.session.query(
                ConfigObject.firewall_id,
                ConfigObject.object_type,
                db.func.count(ConfigObject.id),
            )
            .filter(
                ConfigObject.firewall_id.in_(firewall_ids),
                ConfigObject.is_deleted == False,  # noqa: E712
            )
            .group_by(ConfigObject.firewall_id, ConfigObject.object_type)
            .all()
        )

        for fw_id, object_type, count in rows:
            type_counts[(fw_id, object_type)] = count

    modified_counts = {}

    if firewall_ids:
        rows = (
            db.session.query(
                ConfigObject.firewall_id,
                ConfigObject.object_type,
                db.func.count(db.distinct(ModificationHistory.config_object_id)),
            )
            .join(ModificationHistory, ModificationHistory.config_object_id == ConfigObject.id)
            .filter(
                ConfigObject.firewall_id.in_(firewall_ids),
                ConfigObject.is_deleted == False,  # noqa: E712
                ModificationHistory.action == "update",
            )
            .group_by(ConfigObject.firewall_id, ConfigObject.object_type)
            .all()
        )

        for fw_id, object_type, count in rows:
            modified_counts[(fw_id, object_type)] = count

    included_counts = {}

    if firewall_ids:
        rows = (
            db.session.query(
                ConfigObject.firewall_id,
                ConfigObject.object_type,
                db.func.count(ConfigObject.id),
            )
            .filter(
                ConfigObject.firewall_id.in_(firewall_ids),
                ConfigObject.is_deleted == False,  # noqa: E712
                ConfigObject.export_included == True,  # noqa: E712
            )
            .group_by(ConfigObject.firewall_id, ConfigObject.object_type)
            .all()
        )

        for fw_id, object_type, count in rows:
            included_counts[(fw_id, object_type)] = count

    # Deleted (soft-deleted) objects per firewall / per type — the same
    # pattern as the modified counts, for the "Manage firewalls" table.
    deleted_counts = {}

    if firewall_ids:
        rows = (
            db.session.query(
                ConfigObject.firewall_id,
                ConfigObject.object_type,
                db.func.count(ConfigObject.id),
            )
            .filter(
                ConfigObject.firewall_id.in_(firewall_ids),
                ConfigObject.is_deleted == True,  # noqa: E712
            )
            .group_by(ConfigObject.firewall_id, ConfigObject.object_type)
            .all()
        )

        for fw_id, object_type, count in rows:
            deleted_counts[(fw_id, object_type)] = count

    present_types = {t for (_fw, t) in type_counts}

    fw_stats = []

    for fw in firewalls:
        types = {t: type_counts.get((fw.id, t), 0) for t in ALLOWED_OBJECT_TYPES}
        modified = {t: modified_counts.get((fw.id, t), 0) for t in ALLOWED_OBJECT_TYPES}
        included = {t: included_counts.get((fw.id, t), 0) for t in ALLOWED_OBJECT_TYPES}
        deleted = {t: deleted_counts.get((fw.id, t), 0) for t in ALLOWED_OBJECT_TYPES}
        fw_stats.append(
            {
                "id": fw.id,
                "name": fw.name,
                "vendor": fw.vendor,
                "model": fw.model,
                "management_ip": fw.management_ip,
                "auth_mode": fw.auth_mode or "password",
                "total": sum(types.values()),
                "modified_total": sum(modified.values()),
                "included_total": sum(included.values()),
                "deleted_total": sum(deleted.values()),
                "types": types,
                "modified": modified,
                "included": included,
                "deleted": deleted,
                "last_sync_at": fw.last_sync_at.isoformat() if fw.last_sync_at else None,
            }
        )

    types = [t for t in ALLOWED_OBJECT_TYPES if t in present_types]
    total_objects = sum(type_counts.values())
    total_modified = sum(modified_counts.values())
    last_import = max((fw.last_sync_at for fw in firewalls if fw.last_sync_at), default=None)

    col_totals = {
        t: sum(type_counts.get((fw.id, t), 0) for fw in firewalls)
        for t in ALLOWED_OBJECT_TYPES
    }

    return {
        "firewalls": fw_stats,
        "types": types or list(ALLOWED_OBJECT_TYPES),
        "col_totals": col_totals,
        "totals": {
            "objects": total_objects,
            "modified": total_modified,
            "types": len(present_types),
        },
        "last_import": last_import.isoformat() if last_import else None,
    }


def _export_database_stats():
    """Per-type object statistics over every firewall in the database.

    An export delivers the whole database configuration to the destination
    firewall (not only its own objects), so the "Object types to export"
    step of the export wizard counts objects across all firewalls.

    Returns a dict with:
      types: {type: n}        active objects per type
      included: {type: n}     objects tagged "Include in the export" per type
      modified: {type: n}     objects with an update in the history per type
    """
    types = {t: 0 for t in ALLOWED_OBJECT_TYPES}
    included = {t: 0 for t in ALLOWED_OBJECT_TYPES}
    modified = {t: 0 for t in ALLOWED_OBJECT_TYPES}

    for object_type, count in (
        db.session.query(ConfigObject.object_type, db.func.count(ConfigObject.id))
        .filter(ConfigObject.is_deleted == False)  # noqa: E712
        .group_by(ConfigObject.object_type)
        .all()
    ):
        types[object_type] = count

    for object_type, count in (
        db.session.query(ConfigObject.object_type, db.func.count(ConfigObject.id))
        .filter(
            ConfigObject.is_deleted == False,  # noqa: E712
            ConfigObject.export_included == True,  # noqa: E712
        )
        .group_by(ConfigObject.object_type)
        .all()
    ):
        included[object_type] = count

    for object_type, count in (
        db.session.query(
            ConfigObject.object_type,
            db.func.count(db.distinct(ModificationHistory.config_object_id)),
        )
        .join(
            ModificationHistory,
            ModificationHistory.config_object_id == ConfigObject.id,
        )
        .filter(
            ConfigObject.is_deleted == False,  # noqa: E712
            ModificationHistory.action == "update",
        )
        .group_by(ConfigObject.object_type)
        .all()
    ):
        modified[object_type] = count

    return {"types": types, "included": included, "modified": modified}


@views_bp.route("/")
def dashboard():
    """Dashboard: overview of the whole environment (server-rendered stats).

    Stats about the other tools of the app — the Converter (projects,
    firewalls, objects, modified objects, exports, import records, trashed
    entries, objects-by-type and firewalls-per-vendor breakdowns), Quick
    Actions (available tools, supported vendors, zones in the database,
    template object types per vendor) and the Audit Firewall (security
    feeds, French sources, generated reports, last report) — plus one
    quick link per tool. The Audit section also renders the live
    security-feed list with its status (quickFeeds() → GET /api/quick/feeds).
    """
    from .feeds import RSS_FEEDS
    from .models import GeneratedReport, ImportRecord, Trash
    from .excel_engine import template_object_types

    # ── Converter: the workspace (projects, firewalls, objects, exports) ──
    projects_count = Project.query.filter(Project.is_deleted == False).count()  # noqa: E712
    firewalls_count = Firewall.query.filter(Firewall.is_deleted == False).count()  # noqa: E712
    objects_count = ConfigObject.query.filter(ConfigObject.is_deleted == False).count()  # noqa: E712
    modified_count = (
        db.session.query(ConfigObject.id)
        .join(ModificationHistory, ModificationHistory.config_object_id == ConfigObject.id)
        .filter(
            ConfigObject.is_deleted == False,  # noqa: E712
            ModificationHistory.action == "update",
        )
        .distinct()
        .count()
    )
    exports_count = ExportRecord.query.count()
    import_records_count = ImportRecord.query.count()
    last_import = (
        ImportRecord.query.order_by(ImportRecord.created_at.desc(), ImportRecord.id.desc())
        .first()
    )
    # Breakdowns: objects per type, firewalls per vendor, soft-deleted entries.
    type_counts = dict(
        db.session.query(ConfigObject.object_type, db.func.count(ConfigObject.id))
        .filter(ConfigObject.is_deleted == False)  # noqa: E712
        .group_by(ConfigObject.object_type)
        .all()
    )
    vendor_counts = dict(
        db.session.query(Firewall.vendor, db.func.count(Firewall.id))
        .filter(Firewall.is_deleted == False)  # noqa: E712
        .group_by(Firewall.vendor)
        .all()
    )
    trashed_count = Trash.query.filter(Trash.restored_at.is_(None)).count()

    # ── Quick Actions: reusable tools (Generate Template, CSV → CLI) ──
    zones = set()

    for obj in ConfigObject.query.filter_by(object_type="zone", is_deleted=False).all():
        name = (obj.name or "").strip()

        if name:
            zones.add(name.lower())

    # Object types each vendor's Generate Template File 1 covers (sheet count).
    types_per_vendor = [
        {"vendor": vendor, "label": vendor, "count": len(template_object_types(vendor))}
        for vendor in registered_vendors()
    ]

    # ── Audit Firewall: security feeds + generated reports ──
    french_sources = sum(1 for feed in RSS_FEEDS if feed.get("country") == "FR")
    latest_report = (
        GeneratedReport.query.order_by(
            GeneratedReport.created_at.desc(), GeneratedReport.id.desc()
        ).first()
    )

    stats = {
        "converter": {
            "projects": projects_count,
            "firewalls": firewalls_count,
            "objects": objects_count,
            "modified": modified_count,
            "exports": exports_count,
            "imports": import_records_count,
            "trashed": trashed_count,
            "object_types": [
                {"type": t, "label": t.replace("_", " ").title(), "count": type_counts.get(t, 0)}
                for t in ALLOWED_OBJECT_TYPES
            ],
            "by_vendor": [
                {"vendor": v, "count": vendor_counts.get(v, 0)} for v in sorted(vendor_counts)
            ],
            "last_import": (
                last_import.created_at.strftime("%Y-%m-%d %H:%M")
                if last_import and last_import.created_at
                else None
            ),
        },
        "quick_actions": {
            "tools": 2,
            "vendors": len(registered_vendors()),
            "zones": len(zones),
            "types_per_vendor": types_per_vendor,
        },
        "audit": {
            "feeds": len(RSS_FEEDS),
            "french_sources": french_sources,
            "reports": GeneratedReport.query.count(),
            "latest_report": (
                latest_report.created_at.strftime("%Y-%m-%d %H:%M")
                if latest_report and latest_report.created_at
                else None
            ),
        },
    }

    return render_template("dashboard.html", stats=stats)


@views_bp.route("/users")
def users_page():
    """User management — a dedicated page (opened from the navbar's user
    dropdown). The full CRUD table lives here: the same ``userManagement()``
    Alpine component (app.js) wraps the page — add user, reset password,
    enable/disable, delete — backed by /api/users (separate users.db).
    """
    return render_template("users.html")


@views_bp.route("/converter")
def converter():
    """Converter: exhaustive lists of all projects and all firewalls.

    Project creation (3-step wizard) and firewall creation (3-step wizard)
    run client-side against the API and are hosted in this page's modals.
    """
    return render_template(
        "converter.html",
        vendor_choices=registered_vendors(),
        vendor_models=_supported_models(),
        object_types=ALLOWED_OBJECT_TYPES,
    )


@views_bp.route("/quick-actions")
def quick_actions_page():
    """Quick Actions page — reusable tools for configuration work.

    Generate Template (Excel data-collection files) and CSV → CLI (the same
    vendor parsers as the export function). The firewall audit lives on its
    own page (``/audit-firewall``).
    """
    from .excel_engine import VENDOR_LABELS

    # Zones created in the database (active, any firewall) — the zone matrix
    # of File 2 is pre-populated with these, deduplicated case-insensitively.
    zone_names = []
    seen_zones = set()
    for obj in (
        ConfigObject.query.filter_by(object_type="zone", is_deleted=False)
        .order_by(ConfigObject.name)
        .all()
    ):
        name = (obj.name or "").strip()
        key = name.lower()
        if not name or key in seen_zones:
            continue
        seen_zones.add(key)
        zone_names.append(name)

    zones_json = json.dumps(zone_names).replace("<", "\\u003c")

    sample_csv = "\n".join([
        "object_type,name,address,address_type,protocol,port,source_port,action,sources,destinations,services,source_zones,destination_zones,enabled,members,network,gateway,tunnel_interface,peer_ip,ip,type,zone,role,alias,description",
        "address,Web Server 1,10.0.0.4,ip,,,,,,,,,,,,,,,,,,,,,Web front end",
        "service,HTTPS,,,tcp,443,,,,,,,,,,,,,,,,,,,Internal HTTPS",
        "zone,Trust,,,,,,,,,,,,,\"interface.1, interface.2\",,,,,,,,,,Trust zone",
        "rule,Web to DB,,,,,,allow,Web Tier,App Tier,HTTPS,Trust,Untrust,yes,,,,,,,,,,,Web traffic",
    ])
    vendor_choices = [
        {"id": vendor, "label": VENDOR_LABELS.get(vendor, vendor)}
        for vendor in registered_vendors()
    ]
    vendor_choices_json = json.dumps(vendor_choices).replace("<", "\\u003c")
    sample_csv_json = json.dumps(sample_csv).replace("<", "\\u003c")

    return render_template(
        "quickactions.html",
        vendor_choices=vendor_choices,
        vendor_choices_json=vendor_choices_json,
        sample_csv=sample_csv,
        sample_csv_json=sample_csv_json,
        object_types=ALLOWED_OBJECT_TYPES,
        object_types_json=json.dumps(ALLOWED_OBJECT_TYPES).replace("<", "\\u003c"),
        zones_json=zones_json,
    )


@views_bp.route("/audit-firewall")
def audit_firewall_page():
    """Audit Firewall page — audit a firewall (or a manual vendor + firmware
    version check) against the security feeds.

    The RSS-feed aggregator backend is live: the feeds are consulted at page
    load (``GET /api/quick/feeds``, 1 h TTL) and again when the audit is
    run (``POST /api/quick/audit``, 15-min TTL), and the known critical
    vulnerabilities are matched against the firewall's vendor and firmware.
    """
    from .feeds import RSS_FEEDS
    from .excel_engine import VENDOR_LABELS

    firewalls = _all_firewalls()

    # French sources among the feeds — shown as a stat card on the page.
    french_sources = sum(1 for feed in RSS_FEEDS if feed.get("country") == "FR")

    # JSON-safe firewall list for the client-side audit section.
    firewalls_json = json.dumps(
        [
            {
                "id": fw.id,
                "name": fw.name,
                "vendor": fw.vendor,
                "model": fw.model,
                "firmware_version": fw.firmware_version,
            }
            for fw in firewalls
        ]
    ).replace("<", "\\u003c")

    vendor_choices = [
        {"id": vendor, "label": VENDOR_LABELS.get(vendor, vendor)}
        for vendor in registered_vendors()
    ]
    vendor_choices_json = json.dumps(vendor_choices).replace("<", "\\u003c")

    # Supported firmware lines per vendor — hardcoded in the vendor-specific
    # py files (app/vendors/fortinet.py / paloalto.py): the audit form's
    # firmware field checks every written value against them. JSON-safe: '<'
    # escaped like the other JSON payloads.
    from .vendors.factory import all_supported_firmware_lines

    report_firmware_json = json.dumps(all_supported_firmware_lines()).replace("<", "\\u003c")
    report_severities_json = json.dumps(REPORT_SEVERITIES).replace("<", "\\u003c")

    # The generated-reports history list (newest first) + total count.
    report_history = _report_history()
    from .models import GeneratedReport

    reports_total = GeneratedReport.query.count()

    return render_template(
        "audit.html",
        firewalls=firewalls,
        firewalls_json=firewalls_json,
        vendor_choices=vendor_choices,
        vendor_choices_json=vendor_choices_json,
        report_firmware_json=report_firmware_json,
        report_severities_json=report_severities_json,
        report_history=report_history,
        reports_total=reports_total,
        feeds=RSS_FEEDS,
        french_sources=french_sources,
    )


@views_bp.route("/report")
def report_page():
    """Critical vulnerability report — A4 printable page.

    Built from the /audit-firewall sources: the feed aggregator (app/feeds.py)
    is consulted and the featured vulnerability is featured with its
    description, the affected releases and the remediation / correction.

    The report is **adapted to the filtered elements**: every item of the
    audit result for the filter is rendered (each in an A4 page of its own),
    and only the selected sections are included. The default report (no query
    parameters) stays the Fortinet 7.4.2 one.
    A report generated by the "Generate report" wizard in /audit-firewall is
    addressed with query parameters:

      vendor     — a vendor id (paloalto | fortinet) or empty (all vendors);
      firmware   — the version base version to check (e.g. 7.4);
      cves       — comma separated CVE ids (narrows the result to those items);
      severities — comma separated severity levels (narrows the result);
      feature    — index of the filtered item to feature (placed first,
                   marked "Featured" — default: the first);
      include    — comma separated sections to include (facts, description,
                   releases, remediation, details — default: all).

    The top navbar carries no Report link — the wizard navigates straight to
    the generated report URL (it stays bookmarkable) and stores the file in
    the generated-reports history list (GET /api/quick/reports).
    """
    from .feeds import run_audit
    from .excel_engine import VENDOR_LABELS

    raw_vendor = (request.args.get("vendor") or "").strip().lower()
    raw_firmware = (request.args.get("firmware") or "").strip()
    raw_cves = (request.args.get("cves") or "").strip()
    raw_severities = (request.args.get("severities") or "").strip()
    raw_include = (request.args.get("include") or "").strip()
    raw_feature = (request.args.get("feature") or "").strip()

    has_filter = bool(raw_vendor or raw_firmware or raw_cves or raw_severities or raw_include or raw_feature)

    sections = set(raw_include.split(",")) if raw_include else set(REPORT_SECTIONS)
    sections = {s for s in sections if s in REPORT_SECTIONS}
    if raw_include and not sections:
        sections = set(REPORT_SECTIONS)

    cves = [c.strip().upper() for c in raw_cves.split(",") if c.strip()]
    severities = [s.strip().lower() for s in raw_severities.split(",") if s.strip().lower() in REPORT_SEVERITIES]

    feature_idx = None
    if raw_feature:
        try:
            feature_idx = int(raw_feature)
        except ValueError:
            feature_idx = None

    if has_filter:
        vendor = raw_vendor  # empty = all vendors
        firmware = raw_firmware or None
        critical_only = False
        hide_patched = False
    else:
        # Default report — unchanged behavior (Fortinet 7.4.2, critical only).
        vendor = "fortinet"
        firmware = "7.4.2"
        cves = []
        severities = []
        feature_idx = None
        critical_only = True
        hide_patched = True

    error = None
    if vendor and vendor not in registered_vendors():
        error = f"Unsupported vendor '{raw_vendor}'. Supported: {', '.join(registered_vendors())}"

    result = None
    if not error:
        try:
            result = run_audit(
                vendor,
                firmware_version=firmware,
                cves=cves or None,
                severities=severities or None,
                critical_only=critical_only,
                hide_patched=hide_patched,
            )
        except Exception as exc:  # the feeds must not take down the report page
            error = str(exc)

    items = (result or {}).get("items") or []

    # The report is adapted to the filtered elements: every item of the
    # filter result is rendered. The featured item (``feature`` index, default
    # the first) is placed first and marked "Featured".
    featured_pos = feature_idx if (feature_idx is not None and 0 <= feature_idx < len(items)) else (0 if items else None)
    ordered = [items[featured_pos]] + [row for i, row in enumerate(items) if i != featured_pos] if featured_pos is not None else []

    # Presentation values derived once, so the template stays dumb.
    verdict_labels = {
        "vulnerable": ("VULNERABLE", "verdict-vulnerable"),
        "may_be_affected": ("MAY BE AFFECTED", "verdict-may-be-affected"),
        "review": ("REVIEW", "verdict-review"),
        "patched": ("PATCHED", "verdict-patched"),
        "info": ("INFO", "verdict-info"),
    }
    severity_labels = {
        "critical": ("CRITICAL", "sev-critical"),
        "high": ("HIGH", "sev-high"),
        "medium": ("MEDIUM", "sev-medium"),
        "low": ("LOW", "sev-low"),
        "info": ("INFO", "sev-info"),
    }
    presented = []
    for position, row in enumerate(ordered):
        sever_label, sev_cls = severity_labels.get(row.get("severity"), ("—", "sev-info"))
        verdict_label, verdict_cls = verdict_labels.get(row.get("verdict"), ("—", "verdict-info"))
        first_fixed = row.get("fixed_versions") or []
        presented.append(
            dict(
                row,
                position=position + 1,
                is_featured=position == 0 and featured_pos is not None,
                severity_label=sever_label,
                severity_class=sev_cls,
                verdict_label=verdict_label,
                verdict_class=verdict_cls,
                remediation_version=first_fixed[0] if first_fixed else None,
            )
        )

    item = presented[0] if presented else None  # the featured item (empty-state check + title)
    vendor_label = VENDOR_LABELS.get(vendor, vendor) if vendor else "All vendors"
    product_label = REPORT_PRODUCT_LABELS.get(vendor, "Firewall")

    return render_template(
        "report.html",
        vendor=vendor,
        vendor_label=vendor_label,
        product_label=product_label,
        firmware=firmware or "—",
        item=item,
        items=presented,
        item_count=len(presented),
        result=result,
        error=error,
        include_facts="facts" in sections,
        include_description="description" in sections,
        include_releases="releases" in sections,
        include_remediation="remediation" in sections,
        include_details="details" in sections,
        sections_included=[s for s in REPORT_SECTIONS if s in sections],
        has_filter=has_filter,
        cves=cves,
        severities=severities,
        report_history=_report_history(REPORT_HISTORY_STRIP),
    )


@views_bp.route("/reports/<int:report_id>")
def report_file(report_id):
    """Open a generated one-page A4 PDF report (inline — the browser's PDF viewer).

    The records are written by the Audit Firewall per-item "Generate report"
    action (POST /api/quick/reports/generate) and listed in the page's
    "Generated reports" section — this route is their Open target.
    """
    from .models import GeneratedReport

    record = GeneratedReport.query.get_or_404(report_id)

    if not record.file_path or not os.path.isfile(record.file_path):
        abort(404)

    return send_file(
        record.file_path,
        mimetype="application/pdf",
        as_attachment=False,
        download_name=record.filename or f"report_{report_id}.pdf",
    )


@views_bp.route("/reports/<int:report_id>/download")
def report_download(report_id):
    """Download a generated one-page A4 PDF report (attachment)."""
    from .models import GeneratedReport

    record = GeneratedReport.query.get_or_404(report_id)

    if not record.file_path or not os.path.isfile(record.file_path):
        abort(404)

    return send_file(
        record.file_path,
        mimetype="application/pdf",
        as_attachment=True,
        download_name=record.filename or f"report_{report_id}.pdf",
    )


@views_bp.route("/projects/<int:project_id>")
def project_detail(project_id):
    project = Project.query.get_or_404(project_id)

    # A project in the trash is not openable — restore it from the Trash page.
    if project.is_deleted:
        abort(404)

    stats = _project_stats(project)

    # Any firewall not attached to this project can be attached — also
    # without an imported configuration (it can be imported later).
    # Firewalls in the trash are not attachable (restore them first).
    attachable_firewalls = []

    for fw in Firewall.query.order_by(Firewall.name).all():
        if fw.project_id == project.id or fw.is_deleted:
            continue
        attachable_firewalls.append((fw, fw.objects_count))

    # Previous generated / pushed configuration files of the project
    # (newest first) — listed in the "Export configuration" section.
    exports = []

    for record in ExportRecord.query.filter_by(project_id=project.id).order_by(
        ExportRecord.created_at.desc(), ExportRecord.id.desc()
    ).all():
        counts = record.counts or {}
        exports.append(
            {
                "id": record.id,
                "filename": record.filename,
                "method": record.method,
                "destination": record.destination_name or "—",
                "object_count": record.object_count,
                "types_summary": ", ".join(
                    f"{t} {n}" for t, n in sorted(counts.items())
                ),
                "size_human": _human_size(record.size_bytes),
                "created": (
                    record.created_at.strftime("%Y-%m-%d %H:%M")
                    if record.created_at
                    else "—"
                ),
                "available": os.path.isfile(
                    os.path.join(
                        current_app.instance_path,
                        "exports",
                        os.path.basename(record.file_path),
                    )
                ),
                "download_url": url_for(
                    "views.download_project_export",
                    project_id=project.id,
                    export_id=record.id,
                ),
            }
        )

    return render_template(
        "project.html",
        project=project,
        stats=stats,
        attachable_firewalls=attachable_firewalls,
        exports=exports,
        object_types=ALLOWED_OBJECT_TYPES,
    )


@views_bp.route("/projects/<int:project_id>/firewalls/attach", methods=["POST"])
def attach_project_firewall(project_id):
    """Attach an existing firewall (currently attached to another project, or unassigned).

    Firewalls without an imported configuration can be attached too; the
    configuration can be imported later from the project or firewall pages.
    """
    project = Project.query.get_or_404(project_id)

    raw_id = request.form.get("firewall_id") or ""
    try:
        firewall_id = int(raw_id)
    except ValueError:
        firewall_id = None

    if firewall_id is None or firewall_id <= 0:
        flash("Select a firewall to attach.", "error")
        return redirect(url_for("views.project_detail", project_id=project.id))

    firewall = Firewall.query.get(firewall_id)

    if firewall is None:
        flash("The selected firewall no longer exists.", "error")
    elif firewall.is_deleted:
        flash(f"Firewall '{firewall.name}' is in the trash — restore it from the Trash page first.", "error")
    elif firewall.project_id == project.id:
        flash(f"Firewall '{firewall.name}' is already attached to this project.", "error")
    else:
        firewall.set_project(project.id)
        db.session.commit()
        flash(f"Firewall '{firewall.name}' attached to project '{project.name}'.", "success")

    return redirect(url_for("views.project_detail", project_id=project.id))


@views_bp.route(
    "/projects/<int:project_id>/firewalls/<int:firewall_id>/remove", methods=["POST"]
)
def remove_project_firewall(project_id, firewall_id):
    """Remove a firewall from this project without deleting it (it becomes unassigned)."""
    project = Project.query.get_or_404(project_id)
    firewall = Firewall.query.get_or_404(firewall_id)

    if firewall.project_id != project.id:
        flash("That firewall does not belong to this project.", "error")
        return redirect(url_for("views.project_detail", project_id=project.id))

    name = firewall.name
    firewall.set_project(None)
    db.session.commit()
    flash(f"Firewall '{name}' was removed from project '{project.name}'.", "success")

    return redirect(url_for("views.project_detail", project_id=project.id))


@views_bp.route("/projects/<int:project_id>/exports/<int:export_id>/download")
def download_project_export(project_id, export_id):
    """Serve a previously generated or pushed configuration file of the project."""
    project = Project.query.get_or_404(project_id)
    record = ExportRecord.query.filter_by(id=export_id, project_id=project.id).first_or_404()
    path = os.path.join(
        current_app.instance_path, "exports", os.path.basename(record.file_path)
    )

    if not os.path.isfile(path):
        flash("The file is no longer on disk — generate it again.", "error")
        return redirect(url_for("views.project_detail", project_id=project.id))

    mimetype = (
        "application/xml" if record.filename.lower().endswith(".xml") else "text/plain"
    )
    return send_file(
        path,
        mimetype=mimetype,
        as_attachment=True,
        download_name=record.filename,
    )


@views_bp.route("/firewalls/<int:firewall_id>/delete", methods=["POST"])
def delete_firewall(firewall_id):
    """Move a firewall to the trash (its objects follow — restorable from the Trash page).

    The UI asks for confirmation first.
    """
    firewall = Firewall.query.get_or_404(firewall_id)

    if firewall.is_deleted:
        flash("That firewall is already in the trash.", "error")
        return redirect(url_for("views.firewalls_page"))

    name = firewall.name
    firewall.soft_delete(user=current_user(), reason="Deleted from UI")
    db.session.commit()
    flash(f"Firewall '{name}' was moved to the trash — restore it from the Trash page.", "success")

    return redirect(url_for("views.firewalls_page"))


@views_bp.route("/projects/<int:project_id>/edit", methods=["GET", "POST"])
def edit_project(project_id):
    project = Project.query.get_or_404(project_id)

    if request.method == "POST":
        form = _project_form(request.form)

        if form.validate_on_submit():
            project.name = form.name.data
            project.description = form.description.data

            try:
                db.session.commit()
                flash("Project updated successfully!", "success")
                return redirect(url_for("views.project_detail", project_id=project.id))
            except IntegrityError:
                db.session.rollback()
                flash(_project_name_conflict(form.name.data), "error")
                return redirect(url_for("views.project_detail", project_id=project.id))

        return render_template("project_edit.html", project=project, form=form)

    form = _project_form()
    form.name.data = project.name
    form.description.data = project.description
    return render_template("project_edit.html", project=project, form=form)


@views_bp.route("/projects/<int:project_id>/delete", methods=["POST"])
def delete_project(project_id):
    """Move a project to the trash (its firewalls + objects follow — restorable).

    The UI asks for confirmation first.
    """
    project = Project.query.get_or_404(project_id)

    if project.is_deleted:
        flash("That project is already in the trash.", "error")
        return redirect(url_for("views.dashboard"))

    name = project.name
    project.soft_delete(user=current_user(), reason="Deleted from UI")
    db.session.commit()

    flash(f"Project '{name}' was moved to the trash — restore it from the Trash page.", "success")
    return redirect(url_for("views.dashboard"))


@views_bp.route("/projects/<int:project_id>/export")
def export_page(project_id):
    project = Project.query.get_or_404(project_id)
    stats = _project_stats(project)

    # JSON-safe copy for the Alpine export wizard (no "><" sequences).
    # "database" carries the per-type counts over ALL firewalls: an export
    # delivers the whole database configuration, not only the destination's
    # own objects.
    stats_json = json.dumps(
        {
            "types": ALLOWED_OBJECT_TYPES,
            "firewalls": stats["firewalls"],
            "database": _export_database_stats(),
        }
    ).replace("<", "\\u003c")

    preselected = request.args.get("firewall_id", "")

    return render_template(
        "export.html",
        project=project,
        stats=stats,
        stats_json=stats_json,
        preselected_firewall=preselected,
        object_types=ALLOWED_OBJECT_TYPES,
    )


@views_bp.route("/import")
def import_page():
    """Standalone import wizard (firewall → source/types → review).

    The wizard is client-side (the Alpine ``importWizard()`` component in
    app.js) and POSTs to ``/api/import`` — this page is GET-only and only
    renders the wizard. ``?project_id=`` (the per-row Import action on the
    project page) makes the wizard's back link and Back button return to
    that project page instead of the Converter page.
    """
    firewalls = _all_firewalls()

    project = None
    raw_project_id = (request.args.get("project_id") or "").strip()

    if raw_project_id.isdigit():
        candidate = Project.query.get(int(raw_project_id))

        if candidate is not None and not candidate.is_deleted:
            project = candidate

    # JSON-safe firewall list for the Alpine wizard (embedded in a
    # single-quoted x-data attribute; '<' escaped like export_page does).
    firewalls_json = json.dumps(
        [
            {
                "id": fw.id,
                "name": fw.name,
                "vendor": fw.vendor,
                "model": fw.model,
            }
            for fw in firewalls
        ]
    ).replace("<", "\\u003c")

    return render_template(
        "import.html",
        project=project,
        firewalls=firewalls,
        firewalls_json=firewalls_json,
        object_types=ALLOWED_OBJECT_TYPES,
    )


@views_bp.route("/objects")
def objects_page():
    """Object list, scoped by the navigation context (project / firewall / type).

    The scope is fixed by where the user came from (dashboard, project count
    click, firewall card) — there are no project/firewall filter controls on
    the page itself. Columns are specific to the scoped object type.
    """
    project_id = (request.args.get("project_id") or "").strip()
    firewall_id = (request.args.get("firewall_id") or "").strip()
    object_type = (request.args.get("object_type") or "").strip()

    project = None
    firewall = None

    # Entries in the trash are out of scope (restore them from the Trash page
    # first) — treat them as if the scope was not given.
    if project_id.isdigit():
        project = Project.query.get(int(project_id))
        if project is not None and project.is_deleted:
            project = None
        project_id = str(project.id) if project else ""
    else:
        project_id = ""

    if firewall_id.isdigit():
        firewall = Firewall.query.get(int(firewall_id))
        if firewall is not None and firewall.is_deleted:
            firewall = None
        firewall_id = str(firewall.id) if firewall else ""
    else:
        firewall_id = ""

    if object_type and object_type not in ALLOWED_OBJECT_TYPES:
        object_type = ""

    columns = TYPE_COLUMNS.get(object_type, GENERIC_COLUMNS)
    columns_json = json.dumps(columns).replace("<", "\\u003c")

    # Search fields offered by the object list page (besides name/description):
    # one bare payload key per column displayed for the current object type
    # (the API filters them as ?address=, ?action=, etc.).
    payload_search_keys = []
    for _header, key in columns:
        if key.startswith("payload."):
            bare = key[len("payload."):]
            if bare not in payload_search_keys:
                payload_search_keys.append(bare)

    return render_template(
        "objects.html",
        project=project,
        firewall=firewall,
        project_id=project_id,
        firewall_id=firewall_id,
        object_type=object_type,
        columns=columns,
        columns_json=columns_json,
        payload_search_keys=payload_search_keys,
    )


@views_bp.route("/trash")
def trash_page():
    """Trash page — two separate trashes (restorable).

    Without a scope (the dashboard trash) the page lists deleted projects and
    firewalls only. With ``?project_id=`` (the trash can on the project page)
    it is scoped to that project's deleted objects only.
    """
    project = None
    project_id = ""

    raw_id = (request.args.get("project_id") or "").strip()

    if raw_id.isdigit():
        project = Project.query.get(int(raw_id))
        project_id = str(project.id) if project else ""

    return render_template("trash.html", project=project, project_id=project_id)


@views_bp.route("/projects", methods=["GET", "POST"])
def projects_page():
    from .forms import ProjectForm
    
    if request.method == "POST":
        form = ProjectForm(request.form)
        if form.validate_on_submit():
            try:
                project = Project(name=form.name.data, description=form.description.data)
                db.session.add(project)
                db.session.commit()
                flash("Project created successfully!", "success")
                return redirect(url_for("views.projects_page"))
            except IntegrityError:
                db.session.rollback()
                flash(_project_name_conflict(form.name.data), "error")
                return redirect(url_for("views.projects_page"))
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    flash(f"{field}: {error}", "error")
            return redirect(url_for("views.projects_page"))
    
    projects = (
        Project.query.filter(Project.is_deleted == False)  # noqa: E712
        .order_by(Project.name)
        .all()
    )
    return render_template("projects.html", projects=projects, form=ProjectForm())


@views_bp.route("/firewalls", methods=["GET", "POST"])
def firewalls_page():
    """Firewall dashboard: all firewalls as cards (same style as the project dashboard)."""
    if request.method == "POST":
        project_id = (request.form.get("project_id") or "").strip() or None
        name = (request.form.get("name") or "").strip()
        vendor = (request.form.get("vendor") or "").strip().lower()
        management_ip = (request.form.get("management_ip") or "").strip() or None
        description = request.form.get("description") or None

        project = None
        if project_id:
            try:
                project = Project.query.get(int(project_id))
            except ValueError:
                project = None
            if project is None:
                flash("Select a valid project, or leave the firewall unassigned.", "error")
                return redirect(url_for("views.firewalls_page"))
            if project.is_deleted:
                flash(f"Project '{project.name}' is in the trash — restore it first.", "error")
                return redirect(url_for("views.firewalls_page"))

        if not name or not vendor:
            flash("Name and vendor are required.", "error")
            return redirect(url_for("views.firewalls_page"))

        try:
            firewall = Firewall(
                project_id=project.id if project else None,
                name=name,
                vendor=vendor,
                management_ip=management_ip,
                description=description,
            )
            db.session.add(firewall)
            db.session.commit()
            if project:
                flash(f"Firewall '{name}' created in project '{project.name}'.", "success")
            else:
                flash(f"Firewall '{name}' created (not attached to a project).", "success")
            return redirect(url_for("views.firewalls_page"))
        except IntegrityError:
            db.session.rollback()
            flash("A firewall with this name already exists in this project.", "error")
            return redirect(url_for("views.firewalls_page"))

    return render_template(
        "firewalls.html",
        vendor_choices=registered_vendors(),
        vendor_models=_supported_models(),
        object_types=ALLOWED_OBJECT_TYPES,
    )
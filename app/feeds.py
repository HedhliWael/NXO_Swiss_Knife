"""Firewall audit — security feed catalog + RSS aggregator (backend).

The audit engine (Quick Actions → **Audit firewall**) consults these feeds
**periodically**:

- at Quick Actions **page load** — ``GET /api/quick/feeds`` feeds the live
  feed table (status, item counts, last consultation);
- when **Audit firewall** is clicked — ``POST /api/quick/audit`` re-consults
  the feeds (shorter TTL than the page-load one, forced refresh optional).

Each feed is fetched in parallel with a per-feed timeout, normalized to the
same item shape, and cached on disk (``instance/feeds_cache.json``) so that:

- a page load never waits on the network while the cache is fresh;
- a temporarily-down feed does not erase previously collected items (stale
  items are kept and the feed is flagged ``error``);
- the audit matches CVEs / advisories against the selected firewall's vendor
  and firmware version and lists the known critical vulnerabilities (verdicts:
  vulnerable / may-be-affected / patched / review / info).

Feed catalog
------------
Vendor feeds (Palo Alto, Fortinet advisories + FortiOS firmware updates) plus
the **reliable French sources** (CERT-FR — the ANSSI national CSIRT — alerts
and security advisories, and the *cyberveille* .gouv.fr relay of ANSSI
alerts/vulnerabilities), plus the global CISA KEV (known exploited) and NVD
recent-CVE sources (plain JSON, normalized to the RSS item shape).
"""
import json
import logging
import os
import re
import tempfile
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests
from flask import current_app

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Periodic-consultation settings
# ---------------------------------------------------------------------------

FEEDS_TTL = 3600  # seconds — page load: reuse the cache when younger than this
AUDIT_REFRESH_TTL = 900  # seconds — audit click: re-consult when older
REQUEST_TIMEOUT = 20  # seconds, per feed
CACHE_MAX_ITEMS_PER_FEED = 600  # safety cap per feed in the on-disk cache
FEEDS_CACHE_FILENAME = "feeds_cache.json"

USER_AGENT = "NXO-Swiss-Knife firewall-audit/1.0 (local security feed aggregation)"

# ---------------------------------------------------------------------------
# Feed catalog
# ---------------------------------------------------------------------------
# Each feed: name, vendor (paloalto | fortinet | any), source, url, kind
# (RSS / JSON), coverage, cadence, plus ``country`` for the French sources.

RSS_FEEDS = [
    {
        "name": "Palo Alto Networks — Security Advisories",
        "vendor": "paloalto",
        "source": "Palo Alto Security Advisories",
        "url": "https://security.paloaltonetworks.com/rss.xml",
        "kind": "RSS",
        "coverage": "PAN-OS, GlobalProtect, Prisma and other PAN products",
        "cadence": "As needed",
    },
    {
        "name": "Fortinet — Firmware Updates",
        "vendor": "fortinet",
        "source": "Fortinet Support",
        "url": "https://support.fortinet.com/rss/firmware.xml",
        "kind": "RSS",
        "coverage": "FortiOS / FortiGate firmware releases (features + fixed CVEs)",
        "cadence": "Weekly",
    },
    {
        "name": "FortiGuard Labs — IR Advisories (PSIRT)",
        "vendor": "fortinet",
        "source": "Fortinet PSIRT",
        "url": "https://filestore.fortinet.com/fortiguard/rss/ir.xml",
        "kind": "RSS",
        "coverage": "Security advisories (FG-IR-…) for FortiOS and Fortinet products",
        "cadence": "As needed",
    },
    {
        "name": "CERT-FR — Alertes de sécurité (CIASC)",
        "vendor": "any",
        "source": "CERT-FR (ANSSI) — France",
        "url": "https://www.cert.cyber.gouv.fr/alerte/feed/",
        "kind": "RSS",
        "coverage": "Government alerts: vulnerabilities and in-the-wild incidents (FR)",
        "cadence": "As needed",
        "country": "FR",
    },
    {
        "name": "CERT-FR — Avis de sécurité",
        "vendor": "any",
        "source": "CERT-FR (ANSSI) — France",
        "url": "https://www.cert.cyber.gouv.fr/avis/feed/",
        "kind": "RSS",
        "coverage": "Security advisories: vulnerabilities + hardening (FR)",
        "cadence": "As needed",
        "country": "FR",
    },
    {
        "name": "Santé — Cyberveille (.gouv.fr) — Alertes & vulnérabilités ANSSI",
        "vendor": "any",
        "source": "Ministère de la Santé — Aggregates ANSSI alerts — France",
        "url": "https://cyberveille.esante.gouv.fr/alertes-et-vulnerabilites/rss.xml",
        "kind": "RSS",
        "coverage": "ANSSI alerts and vulnerability bulletins relayed on a .gouv.fr site (FR)",
        "cadence": "As needed",
        "country": "FR",
    },
    {
        "name": "CISA — Known Exploited Vulnerabilities (KEV)",
        "vendor": "any",
        "source": "CISA",
        "url": "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json",
        "kind": "JSON",
        "coverage": "Vulnerabilities known to be exploited in the wild",
        "cadence": "Daily",
    },
    {
        "name": "NVD — recent CVEs (API 2.0)",
        "vendor": "any",
        "source": "NIST NVD",
        "url": "https://services.nvd.nist.gov/rest/json/cves/2.0?resultsPerPage=100",
        "kind": "API",
        "coverage": "Most recent CVE records, with CVSS scores when analyzed",
        "cadence": "Hourly",
    },
]

# ---------------------------------------------------------------------------
# Version handling (firmware numbers such as 7.4.3 / 10.2.4-hf2 / 11.2.4)
# ---------------------------------------------------------------------------

_VERSION_NUM = r"(?:v)?(\d{1,2}(?:\.\d{1,4}){1,3})"

# "fixed / safe from" style patterns → the current version is safe when it is
# greater than or equal to the extracted version.
_FIXED_PATTERNS = [
    re.compile(r"fixed in " + _VERSION_NUM, re.I),
    re.compile(r"(?:safe|patched|fixed) (?:from|since|as of) " + _VERSION_NUM, re.I),
    re.compile(_VERSION_NUM + r" and (?:later|above|newer)", re.I),
    re.compile(r"à partir de " + _VERSION_NUM, re.I),
    re.compile(r"corrig\w{0,4} :? " + _VERSION_NUM, re.I),
    re.compile(r"versions? " + _VERSION_NUM + r"(?:\.\d+)? et suivantes", re.I),
]

# "affected below" style patterns → the current version is affected when it is
# lower than the extracted version.
_BEFORE_PATTERNS = [
    re.compile(
        r"(?:prior to|earlier than|older than|below|versions below|affected below) "
        + _VERSION_NUM,
        re.I,
    ),
    re.compile(r"versions? ant\w{0,2}rieur\w{0,3} (?:à|de) " + _VERSION_NUM, re.I),
    re.compile(r"versions? inf\w{0,3}rieur\w{0,3} (?:à|de) " + _VERSION_NUM, re.I),
]

# Affected ranges quoted as "versions X à Y sont …" (CERT-FR alerts) → the upper
# bound Y of the range is the "affected below" boundary.
_RANGE_BEFORE_PATTERNS = [
    re.compile(r"versions? .{0,40}?(\d{1,2}(?:\.\d{1,4}){1,3}) (?:à|-) (\d{1,2}(?:\.\d{1,4}){1,3}) sont", re.I),
]

# Declared CVSS scores in the feed text (e.g. FortiGuard IR: "CVSSv3 Score: 8.1").
_CVSS_SCORE_RE = re.compile(r"CVSS\s*V?\d?\s*Score\s*[:\-]\s*(\d{1,2}(?:\.\d)?)", re.I)

# Product lines of Fortinet firmware release-announcement titles ("FortiOS 7.6.9").
# Only the FortiOS line is the FortiGate firmware itself and may be used as a
# version boundary for a firewall audit.
_FW_RELEASE_WORDS = {
    "fortios", "fortigate", "fortimanager", "fortiproxy", "fortianalyzer",
    "fortiauth", "fortimail", "fortidlp", "fortiweb", "fortivoice",
    "forticlient", "forticlientems", "forticlientmac", "forticlientlinux",
    "fortiguest", "fortisase",
}
_FW_FIREWALL_LINES = ("fortios", "fortigate")


def _severity_from_score(score):
    if score >= 9.0:
        return "critical"
    if score >= 7.0:
        return "high"
    if score >= 4.0:
        return "medium"
    return "low"


def parse_version(text):
    """Extract the first dotted version number → tuple of ints, or None."""
    if not text:
        return None
    match = re.search(r"(\d{1,2}(?:\.\d{1,4}){1,3})", str(text))
    if not match:
        return None
    parts = [int(p) for p in match.group(1).split(".") if p != ""]
    return tuple(parts[:4])


def _pad_version(version):
    return version + (0,) * (4 - len(version))


def _vcmp(a, b):
    """-1/0/1 comparison of two version tuples (different lengths padded)."""
    a, b = _pad_version(a), _pad_version(b)
    return (a > b) - (a < b)


def format_version(version):
    return ".".join(str(p) for p in version)


def _extract_versions(text):
    """Return (fixed_versions, affected_below): deduplicated sorted lists of
    version tuples extracted from the feed text."""
    fixed, before = set(), set()
    for pattern in _FIXED_PATTERNS:
        for match in pattern.finditer(text):
            version = parse_version(match.group(1))
            if version:
                fixed.add(version)
    for pattern in _BEFORE_PATTERNS:
        for match in pattern.finditer(text):
            version = parse_version(match.group(1))
            if version:
                before.add(version)
    for pattern in _RANGE_BEFORE_PATTERNS:
        for match in pattern.finditer(text):
            # group(2) is the upper bound of the "X à Y" range → affected below
            version = parse_version(match.group(2))
            if version:
                before.add(version)
    return sorted(fixed, key=_pad_version), sorted(before, key=_pad_version)


# ---------------------------------------------------------------------------
# Vendor / severity heuristics
# ---------------------------------------------------------------------------

VENDOR_TERMS = {
    "fortinet": ("fortinet", "fortios", "forti"),  # "forti" also matches FortiGate, FortiManager…
    "paloalto": ("palo alto", "pan-os", "panw", "globalprotect"),
}

_CVE_RE = re.compile(r"CVE-\d{4}-\d{4,7}")
_ID_PATTERNS = [
    re.compile(r"(CERTFR-\d{4}-[A-Z]{3}-\d{3})"),  # e.g. CERTFR-2025-ALE-002
    re.compile(r"(FG-IR-\d{4}-\d+)"),  # FortiGuard advisory
    re.compile(r"(PAN-SA-\d{4}-\d+)"),  # Palo Alto advisory
]


def _vendor_hits(text):
    lowered = text.lower()
    return {
        vendor: any(term in lowered for term in terms)
        for vendor, terms in VENDOR_TERMS.items()
    }


def _severity_from_text(text):
    lowered = text.lower()
    if "critical" in lowered or "critique" in lowered:
        return "critical"
    if re.search(r"\bhigh\b", lowered) or "élevé" in lowered or "sévère" in lowered:
        return "high"
    if "medium" in lowered or "moyen" in lowered or "modéré" in lowered:
        return "medium"
    if re.search(r"\blow\b", lowered) or "faible" in lowered:
        return "low"
    return None


_SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
_VERDICT_RANK = {
    "vulnerable": 0,
    "may_be_affected": 1,
    "review": 2,
    "info": 3,
    "patched": 4,
}


def _strip_markup(text):
    """Drop HTML tags / markdown bold from feed text."""
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = text.replace("**", "").replace("\\[", "[").replace("\\]", "]")
    return re.sub(r"\s+", " ", text).strip()


def _truncate(text, limit=420):
    text = text or ""
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def _parse_date(value):
    if not value:
        return None
    value = value.strip()
    for parser in (parsedate_to_datetime, datetime.fromisoformat):
        try:
            parsed = parser(value)
            if parsed is not None and parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        except (TypeError, ValueError, OverflowError):
            continue
    return None


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def _item_id(title, link, cves):
    haystack = f"{title or ''} {link or ''}"
    for pattern in _ID_PATTERNS:
        match = pattern.search(haystack)
        if match:
            return match.group(1)
    if cves:
        return cves[0]
    slug = re.sub(r"^https?://(www\.)?", "", re.sub(r"/$", "", link or ""))
    parts = [p for p in slug.split("/") if p]
    return parts[-1] if parts else (title or "item")[:40]


def _make_item(feed, source_label, title, link, date_value, description, release_as_fixed=False):
    title = _strip_markup(title)
    description = _strip_markup(description)
    text = f"{title}. {description}"
    cves = sorted(set(_CVE_RE.findall(text)))
    date = _parse_date(date_value)
    fixed, before = _extract_versions(text)  # two sorted lists of tuples

    # Product line of a firmware release announcement ("FortiOS 7.6.9",…).
    first_word = (title.split() or [""])[0].lower().strip("[]")
    product_line = first_word if first_word in _FW_RELEASE_WORDS else None

    if release_as_fixed and product_line in _FW_FIREWALL_LINES:
        # The firmware release announcement IS the version boundary for that
        # product line (FortiOS releases are cumulative: a newer release on the
        # same major line contains every earlier fix). Cross-major comparison is
        # guarded later in _compute_verdict.
        announced = parse_version(title)
        if announced:
            fixed = sorted(set(fixed) | {announced}, key=_pad_version)
            before = sorted(set(before) | {announced}, key=_pad_version)

    # Declared CVSS score in the feed text (FortiGuard IR items carry one).
    cvss = None
    cvss_match = _CVSS_SCORE_RE.search(text)
    if cvss_match:
        cvss = float(cvss_match.group(1))

    item = {
        "id": _item_id(title, link, cves),
        "title": title or "(untitled)",
        "link": link or "",
        "date": _iso(date),
        "date_ts": date.timestamp() if date else 0.0,
        "source": source_label,
        "vendor": feed.get("vendor", "any"),
        "cves": cves,
        "exploited": bool(
            re.search(r"exploited (?:in the wild|actively)|activement exploitée|exploitée (?:activement|dans la nature)", text, re.I)
        ),
        "kev": False,
        "severity": _severity_from_text(text),
        "severity_basis": "text",
        "cvss": cvss,
        "product_line": product_line,
        "fixed_versions": [format_version(v) for v in fixed],
        "affected_below": [format_version(v) for v in before],
        "short_desc": _truncate(description or title),
    }
    item["vendor_hits"] = _vendor_hits(text)
    if cvss is not None:
        # A declared CVSS score outranks a weaker keyword-based severity.
        score_severity = _severity_from_score(cvss)
        if item["severity"] is None or _SEVERITY_RANK[score_severity] < _SEVERITY_RANK[item["severity"]]:
            item["severity"] = score_severity
            item["severity_basis"] = "cvss"
    return item


# ---------------------------------------------------------------------------
# Feed parsers (RSS / Atom / KEV JSON / NVD API)
# ---------------------------------------------------------------------------

def _parse_rss_raw(feed, raw_bytes):
    source_label = feed["source"]
    items = []
    try:
        root = ET.fromstring(raw_bytes)
    except ET.ParseError:
        return items

    # RSS 2.0
    for node in root.iter("item"):
        def text(tag):
            value = node.findtext(tag)
            return (value or "").strip()

        items.append(
            _make_item(
                feed,
                source_label,
                text("title"),
                text("link") or text("guid"),
                text("pubDate") or text("{http://purl.org/dc/elements/1.1/}date"),
                text("description") or text("{http://purl.org/rss/1.0/modules/content/}encoded"),
                release_as_fixed=("Firmware Updates" in feed.get("name", "")),
            )
        )

    # Atom
    atom = "{http://www.w3.org/2005/Atom}"
    for node in root.iter(atom + "entry"):
        link = ""
        for el in node.findall(atom + "link"):
            if el.get("rel") in (None, "alternate"):
                link = el.get("href") or ""
                break
        items.append(
            _make_item(
                feed,
                source_label,
                (node.findtext(atom + "title") or "").strip(),
                link,
                (node.findtext(atom + "updated") or node.findtext(atom + "published") or "").strip(),
                (node.findtext(atom + "summary") or node.findtext(atom + "content") or "").strip(),
                release_as_fixed=("Firmware Updates" in feed.get("name", "")),
            )
        )

    return items


def _parse_kev(feed, payload):
    entries = (
        payload.get("vulnerabilities")
        or payload.get("entries")
        or payload.get("knownExploited")
        or []
    )
    items = []
    for entry in entries:
        cve = (entry.get("cveID") or entry.get("vulnerabilityName") or "").strip().upper()
        vendor = (entry.get("vendorProject") or "").strip()
        product = (entry.get("product") or "").strip()
        title = f"{cve} — {vendor}" + (f" {product}" if product and product != "Unknown" else "")
        description = _strip_markup(entry.get("shortDescription") or "")
        link = f"https://nvd.nist.gov/vuln/detail/{cve}" if cve else ""
        item = _make_item(feed, feed["source"], title, link, entry.get("dateAdded"), description)
        item["exploited"] = True
        item["kev"] = True
        cvss = entry.get("cvssScore")
        if isinstance(cvss, (int, float)):
            item["cvss"] = float(cvss)
            item["severity"] = "critical" if cvss >= 9.0 else "high"
            item["severity_basis"] = "kev"
        items.append(item)
    return items


def _parse_nvd(feed, payload):
    items = []
    for vulnerability in payload.get("vulnerabilities", []):
        cve_data = vulnerability.get("cve", {})
        cve_id = cve_data.get("id", "")
        descriptions = cve_data.get("descriptions", [])
        description = ""
        for candidate in descriptions:
            if candidate.get("lang") == "en":
                description = candidate.get("value", "")
                break
        if not description and descriptions:
            description = descriptions[0].get("value", "")
        severity, cvss = None, None
        for metric_key in ("cvssMetricV40", "cvssMetricV31", "cvssMetricV30"):
            metrics = cve_data.get("metrics", {}).get(metric_key)
            if metrics:
                cvss_data = metrics[0].get("cvssData", {})
                cvss = cvss_data.get("baseScore")
                severity = (cvss_data.get("baseSeverity") or "").lower() or None
                break
        item = _make_item(
            feed,
            feed["source"],
            cve_id,
            f"https://nvd.nist.gov/vuln/detail/{cve_id}" if cve_id else "",
            cve_data.get("published"),
            description,
        )
        item["cves"] = [cve_id] if cve_id else []
        if severity or cvss is not None:
            if severity in _SEVERITY_RANK:
                item["severity"] = severity
                item["severity_basis"] = "cvss"
            elif item["severity"] is None:
                item["severity"] = _severity_from_text(description)
            item["cvss"] = float(cvss) if isinstance(cvss, (int, float)) else None
        items.append(item)
    return items


def _fetch_feed(feed, old_items):
    """Fetch + parse one feed. On failure: keep the previously cached items."""
    try:
        response = requests.get(
            feed["url"], timeout=REQUEST_TIMEOUT, headers={"User-Agent": USER_AGENT}
        )
        if response.status_code != 200:
            raise RuntimeError(f"HTTP {response.status_code}")

        if feed["kind"] in ("JSON", "API"):
            items = _parse_kev(feed, response.json()) if "known_exploited" in feed["url"] else _parse_nvd(feed, response.json())
        else:
            items = _parse_rss_raw(feed, response.content)

        return items[:CACHE_MAX_ITEMS_PER_FEED], "ok", None
    except (requests.RequestException, ValueError, RuntimeError) as exc:
        logger.warning("Feed '%s' failed: %s", feed["name"], exc)
        return (old_items or [])[:CACHE_MAX_ITEMS_PER_FEED], "error", str(exc)


# ---------------------------------------------------------------------------
# On-disk cache (instance/feeds_cache.json)
# ---------------------------------------------------------------------------

def _cache_path():
    path = os.path.join(current_app.instance_path, FEEDS_CACHE_FILENAME)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return path


def _read_cache():
    try:
        with open(_cache_path(), "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def _write_cache(cache):
    path = _cache_path()
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".feeds_cache_", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(cache, handle, ensure_ascii=False)
        os.replace(tmp_path, path)
    except OSError:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _status_payload(cache, now, consulted_now):
    fetched_at = _parse_date(cache.get("fetched_at"))
    by_name = {row["name"]: row for row in cache.get("feeds", [])}
    feeds = []
    for feed in RSS_FEEDS:
        row = dict(feed)
        status_row = by_name.get(feed["name"], {})
        row["status"] = status_row.get("status", "never")
        row["error"] = status_row.get("error")
        row["items_count"] = status_row.get("items_count", 0)
        row["fetched_at"] = status_row.get("fetched_at")
        feeds.append(row)
    return {
        "fetched_at": cache.get("fetched_at"),
        "age_seconds": int((now - fetched_at).total_seconds()) if fetched_at else None,
        "ttl_feeds": FEEDS_TTL,
        "ttl_audit": AUDIT_REFRESH_TTL,
        "consulted_now": consulted_now,
        "feeds": feeds,
        "items_total": len(cache.get("items", [])),
    }


def refresh_feeds(ttl=FEEDS_TTL, force=False):
    """Consult all feeds (in parallel) and cache the normalized items.

    Returns the UI status payload. While the cache is younger than ``ttl``
    (and the refresh is not forced) the network is not contacted.
    """
    cache = _read_cache()
    now = datetime.now(timezone.utc)

    if cache is not None and not force:
        fetched_at = _parse_date(cache.get("fetched_at"))
        if fetched_at is not None and (now - fetched_at).total_seconds() < ttl:
            return _status_payload(cache, now, consulted_now=False)

    old_by_source = {}
    if cache:
        for item in cache.get("items", []):
            old_by_source.setdefault(item["source"], []).append(item)

    with ThreadPoolExecutor(max_workers=max(2, len(RSS_FEEDS))) as pool:
        results = list(pool.map(lambda feed: _fetch_feed(feed, old_by_source.get(feed["source"], [])), RSS_FEEDS))

    feed_rows = []
    all_items = []
    for feed, (items, status, error) in zip(RSS_FEEDS, results):
        feed_rows.append(
            {
                "name": feed["name"],
                "url": feed["url"],
                "kind": feed["kind"],
                "status": status,
                "error": error,
                "items_count": len(items),
                "fetched_at": _iso(now) if status == "ok" else None,
            }
        )
        all_items.extend(items)

    cache = {"fetched_at": _iso(now), "feeds": feed_rows, "items": all_items}
    _write_cache(cache)
    return _status_payload(cache, now, consulted_now=True)


# ---------------------------------------------------------------------------
# Audit: match the cached items against a firewall / firmware version
# ---------------------------------------------------------------------------

def _applies_to_vendor(item, vendor):
    if not vendor:
        return True
    if item.get("vendor") in ("paloalto", "fortinet"):
        return item["vendor"] == vendor
    return bool(item.get("vendor_hits", {}).get(vendor, False))


def _compute_verdict(current, item):
    """verdict + human detail, comparing the current firmware version with
    the fixed/affected-below version ranges extracted from the feed text."""
    fixed = [v for v in (parse_version(s) for s in item.get("fixed_versions", [])) if v]
    before = [v for v in (parse_version(s) for s in item.get("affected_below", [])) if v]

    if current is not None and item.get("product_line"):
        # A firmware release announcement is only comparable on its own major
        # line (a FortiOS 8.x release does not "fix" a 7.x firewall).
        fixed = [v for v in fixed if v[0] == current[0]]
        before = [v for v in before if v[0] == current[0]]

    if current is None:
        if item.get("exploited"):
            return "may_be_affected", "Exploited in the wild — enter a firmware version to get a definitive verdict."
        if fixed or before:
            return "review", "The feed mentions versions — enter this firewall's firmware version for a definitive verdict."
        return "info", "No version-specific information in the source."

    if fixed:
        safe_from = max(fixed, key=_pad_version)
        if _vcmp(current, safe_from) >= 0:
            return "patched", f"Safe from {format_version(safe_from)} (fixed / safe-from version reported by the feed)."
    if before:
        affected_below = min(before, key=_pad_version)
        if _vcmp(current, affected_below) < 0:
            return "vulnerable", f"The feed reports affected versions below {format_version(affected_below)}."

    if item.get("exploited"):
        return "may_be_affected", "Exploited in the wild; no version range could be extracted from the feed — verify manually."
    if fixed or before:
        return "review", "Version information could not be resolved against the current version — verify manually."
    return "info", "Applies to the vendor/product; no version-specific impact reported by the source."


def run_audit(vendor, firmware_version=None, cves=None, severities=None, critical_only=True, hide_patched=True, refresh=False):
    """List the known (critical) vulnerabilities for a vendor and, optionally,
    a firmware version — from the periodically consulted feeds.

    ``cves`` — optional list of CVE ids to narrow the result to those items
    (an item without any CVE is dropped when the filter is active).
    ``severities`` — optional list of severity levels (critical / high /
    medium / low / info) to narrow the result to those items; an item is
    dropped when its (resolved) severity is not in the list.
    """
    status = refresh_feeds(ttl=AUDIT_REFRESH_TTL, force=refresh)
    cache = _read_cache() or {}
    items = cache.get("items", [])
    current = parse_version(firmware_version)

    # CVE → best known severity (from NVD / KEV items in the same cache).
    cve_severity = {}
    for item in items:
        if item.get("severity") in _SEVERITY_RANK:
            for cve in item.get("cves", []):
                existing = cve_severity.get(cve)
                if existing is None or _SEVERITY_RANK[item["severity"]] < _SEVERITY_RANK[existing]:
                    cve_severity[cve] = item["severity"]

    wanted_cves = {c.upper() for c in (cves or [])}
    wanted_severities = {s.lower() for s in (severities or []) if s.lower() in _SEVERITY_RANK}
    results = []
    for item in items:
        if not _applies_to_vendor(item, vendor):
            continue
        if wanted_cves:
            item_cves = {c.upper() for c in item.get("cves", [])}
            if not item_cves or not (item_cves & wanted_cves):
                continue

        verdict, detail = _compute_verdict(current, item)
        if hide_patched and verdict == "patched":
            continue

        severity = item.get("severity")
        if severity not in _SEVERITY_RANK:
            for cve in item.get("cves", []):
                candidate = cve_severity.get(cve)
                if candidate and (severity is None or _SEVERITY_RANK[candidate] < _SEVERITY_RANK[severity]):
                    severity = candidate
            if severity is None and item.get("exploited"):
                severity = "high"
            if severity is None:
                severity = "info"
                item = dict(item, severity=severity)
        elif item.get("exploited") and severity == "info":
            severity = "high"

        if wanted_severities and severity not in wanted_severities:
            continue
        if critical_only and not (severity == "critical" or item.get("exploited") or item.get("kev")):
            continue

        row = {
            "id": item.get("id"),
            "title": item.get("title"),
            "link": item.get("link"),
            "date": item.get("date"),
            "source": item.get("source"),
            "severity": severity,
            "exploited": bool(item.get("exploited")),
            "kev": bool(item.get("kev")),
            "cves": item.get("cves", []),
            "cvss": item.get("cvss"),
            "fixed_versions": item.get("fixed_versions", []),
            "affected_below": item.get("affected_below", []),
            "verdict": verdict,
            "verdict_detail": detail,
            "short_desc": item.get("short_desc"),
        }
        results.append(( _SEVERITY_RANK[severity], _VERDICT_RANK[verdict], 0 if item.get("exploited") else 1, -item.get("date_ts", 0.0), row))

    results.sort(key=lambda entry: entry[:4])

    counts = {
        "total": len(results),
        "critical": sum(1 for r in results if r[4]["severity"] == "critical"),
        "vulnerable": sum(1 for r in results if r[4]["verdict"] == "vulnerable"),
        "may_be_affected": sum(1 for r in results if r[4]["verdict"] == "may_be_affected"),
        "exploited_in_wild": sum(1 for r in results if r[4]["exploited"]),
        "kev": sum(1 for r in results if r[4]["kev"]),
    }

    return {
        "generated_at": _iso(datetime.now(timezone.utc)),
        "vendor": vendor,
        "firmware_version": firmware_version or None,
        "critical_only": bool(critical_only),
        "hide_patched": bool(hide_patched),
        "feeds_ok": [f["name"] for f in status["feeds"] if f["status"] == "ok"],
        "feeds_error": [f["name"] for f in status["feeds"] if f["status"] != "ok"],
        "cache": {
            "fetched_at": status.get("fetched_at"),
            "age_seconds": status.get("age_seconds"),
            "consulted_now": status.get("consulted_now"),
        },
        "counts": counts,
        "items": [row for *_, row in results],
    }

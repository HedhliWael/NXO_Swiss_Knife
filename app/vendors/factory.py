import re
from typing import Dict, List, Type

from .base import BaseVendorParser
from .fortinet import FortinetParser
from .paloalto import PaloAltoParser


_REGISTRY: Dict[str, Type[BaseVendorParser]] = {
    "fortinet": FortinetParser,
    "paloalto": PaloAltoParser,
}


def register_vendor(vendor_name: str, parser_class: Type[BaseVendorParser]):
    """
    Manual registration helper.

    For a larger plugin system, this can be replaced by entry points or automatic discovery.
    """
    _REGISTRY[vendor_name.lower()] = parser_class


def get_parser(vendor: str) -> BaseVendorParser:
    key = (vendor or "").strip().lower()

    parser_class = _REGISTRY.get(key)

    if parser_class is None:
        raise ValueError(f"No parser registered for vendor '{vendor}'.")

    return parser_class()


def registered_vendors():
    return sorted(_REGISTRY.keys())


# "7.4.14" / "7.4.x" / "7.4" -> "7.4.x" (major.minor line of a firmware version).
_FIRMWARE_LINE_RE = re.compile(r"^(\d{1,2})[.-](\d{1,2})")


def firmware_line(version):
    """Derive the supported-list line of a firmware version.

    ``"7.4.14"`` / ``"7.4.x"`` / ``"7.4"`` -> ``"7.4.x"``; ``None`` when the
    value does not start with a ``major.minor`` pair (e.g. ``"6.x.x"``).
    """
    match = _FIRMWARE_LINE_RE.match((version or "").strip())
    if not match:
        return None
    return f"{match.group(1)}.{match.group(2)}.x"


def supported_firmware_lines(vendor: str) -> List[str]:
    """The vendor's hardcoded supported firmware lines (empty when unknown).

    The lists live in the vendor-specific parser files (``fortinet.py`` /
    ``paloalto.py`` — ``SUPPORTED_FIRMWARE_VERSIONS``); the Audit Firewall
    firmware field checks the written value against them.
    """
    key = (vendor or "").strip().lower()
    parser_class = _REGISTRY.get(key)

    if parser_class is None:
        return []

    return list(getattr(parser_class, "supported_firmware_lines", ()))


def all_supported_firmware_lines() -> Dict[str, List[str]]:
    """``{vendor: [supported lines]}`` for every registered vendor."""
    return {vendor: supported_firmware_lines(vendor) for vendor in registered_vendors()}

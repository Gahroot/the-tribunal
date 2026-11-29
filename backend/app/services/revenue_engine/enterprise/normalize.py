"""Name / domain / identifier normalisation used for account dedupe.

Fund vehicles of one manager ("PineBridge Private Credit III Parallel RFF,
L.P.", "... Series Feeder, L.P.") collapse to one *family* key
("pinebridge private credit") so subsidiaries and parallel vehicles dedupe to
a single account instead of one account per legal entity.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

_CIK_SUFFIX_RE = re.compile(r"\(CIK\s*\d+\)", re.IGNORECASE)
_RELYING_RE = re.compile(r"\((relying adviser|.*?adviser.*?)\)", re.IGNORECASE)
_PUNCT_RE = re.compile(r"[^a-z0-9 ]+")
_WS_RE = re.compile(r"\s+")
_ROMAN = {"i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x", "xi", "xii", "xiii", "xiv"}
_LEGAL = {
    "llc", "lp", "llp", "ltd", "limited", "inc", "incorporated", "corp", "corporation",
    "co", "company", "plc", "sa", "ag", "gmbh", "lllp", "pllc", "the",
}  # fmt: skip
_VEHICLE = {
    "fund", "funds", "parallel", "feeder", "offshore", "onshore", "master", "series",
    "rff", "aiv", "coinvest", "co-invest", "holdings", "spv", "blocker", "intermediate",
    "levered", "unlevered", "evergreen", "trust", "gp",
}  # fmt: skip


def clean_display_name(name: str) -> str:
    """Strip EDGAR ``(CIK ...)`` suffixes and IAPD relying-adviser markers."""
    name = _CIK_SUFFIX_RE.sub("", name or "")
    name = _RELYING_RE.sub("", name)
    return _WS_RE.sub(" ", name).strip(" ,")


def normalize_name(name: str) -> str:
    """Lowercase, punctuation-free, legal-suffix-free name."""
    text = clean_display_name(name).lower().replace("&", " and ").replace(".", "")
    tokens = [t for t in _PUNCT_RE.sub(" ", text).split() if t not in _LEGAL]
    return " ".join(tokens)[:255]


def family_key(name: str) -> str:
    """Manager family key: also drops vehicle words, numerals and single letters."""
    tokens = []
    for t in normalize_name(name).split():
        if t in _VEHICLE or t in _ROMAN or t.isdigit() or len(t) == 1:
            continue
        tokens.append(t)
    return " ".join(tokens)[:255] or normalize_name(name)


def normalize_domain(value: str | None) -> str | None:
    """``https://www.Example.com:443/x`` -> ``example.com``; None if not a host."""
    if not value or not value.strip():
        return None
    raw = value.strip()
    if "@" in raw and "/" not in raw:
        raw = raw.rsplit("@", 1)[1]
    if "://" not in raw:
        raw = "https://" + raw
    try:
        host = (urlsplit(raw).hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    if host.startswith("www."):
        host = host[4:]
    if "." not in host or not re.fullmatch(r"[a-z0-9.-]+", host):
        return None
    return host[:255]


def normalize_cik(value: str | int | None) -> str | None:
    digits = re.sub(r"\D", "", str(value or ""))
    return digits.zfill(10)[-10:] if digits and int(digits) > 0 else None


def normalize_crd(value: str | int | None) -> str | None:
    digits = re.sub(r"\D", "", str(value or ""))
    return digits or None


def domain_matches(domain: str | None, patterns: list[str]) -> bool:
    """True when ``domain`` equals or is a subdomain of any listed domain."""
    if not domain:
        return False
    for pattern in patterns:
        p = normalize_domain(pattern)
        if p and (domain == p or domain.endswith("." + p)):
            return True
    return False

"""Name / domain / identifier normalisation used for account dedupe."""

from __future__ import annotations

from app.services.revenue_engine.enterprise.normalize import (
    clean_display_name,
    domain_matches,
    family_key,
    normalize_cik,
    normalize_crd,
    normalize_domain,
    normalize_name,
)


def test_clean_display_name_strips_cik_and_relying_markers() -> None:
    assert clean_display_name("Nuveen Churchill Private Credit Fund  (CIK 0002022625)") == (
        "Nuveen Churchill Private Credit Fund"
    )
    assert clean_display_name("ARES MEZZANINE LLC (RELYING ADVISER)") == "ARES MEZZANINE LLC"


def test_normalize_name_drops_legal_suffixes_and_punctuation() -> None:
    assert normalize_name("Derby Lane Partners, L.P.") == "derby lane partners"
    assert normalize_name("Smith & Co., LLC") == "smith and"


def test_family_key_collapses_parallel_vehicles() -> None:
    names = [
        "PineBridge Private Credit III, L.P.",
        "PineBridge Private Credit III Parallel RFF, L.P.",
        "PineBridge Private Credit III Series Feeder, L.P. - Series C",
    ]
    assert {family_key(n) for n in names} == {"pinebridge private credit"}


def test_normalize_domain() -> None:
    assert normalize_domain("https://www.Example.com:443/x?y=1") == "example.com"
    assert normalize_domain("gid.com") == "gid.com"
    assert normalize_domain("jane@caroinvestors.com") == "caroinvestors.com"
    assert normalize_domain("not a host") is None
    assert normalize_domain("") is None
    assert normalize_domain(None) is None


def test_identifiers() -> None:
    assert normalize_cik("2075948") == "0002075948"
    assert normalize_cik(2075948) == "0002075948"
    assert normalize_cik("0") is None
    assert normalize_cik(None) is None
    assert normalize_crd("CRD# 334739") == "334739"
    assert normalize_crd("") is None


def test_domain_matches_subdomains_only() -> None:
    assert domain_matches("credit.acme.com", ["acme.com"])
    assert domain_matches("acme.com", ["https://www.acme.com"])
    assert not domain_matches("notacme.com", ["acme.com"])
    assert not domain_matches(None, ["acme.com"])

"""Configurable journal tiers and DOI-prefix publisher registry.

The built-in registry is deliberately explicit and auditable.  User configuration may
append or override venues without requiring a code change.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from typing import Any

TIER1_FLAGSHIP = "TIER1_FLAGSHIP"
TIER2_HIGH_IMPACT = "TIER2_HIGH_IMPACT"
PREPRINT = "PREPRINT"
STANDARD = "STANDARD"
UNRANKED = "UNRANKED"

TIER_WEIGHTS = {
    TIER1_FLAGSHIP: 5,
    TIER2_HIGH_IMPACT: 4,
    PREPRINT: 1,
    STANDARD: 2,
    UNRANKED: 0,
}

DEFAULT_JOURNALS: tuple[dict[str, Any], ...] = (
    {"name": "Chemical Reviews", "issns": ["0009-2665", "1520-6890"], "tier": TIER1_FLAGSHIP, "aliases": ["Chem. Rev."]},
    {"name": "Chemical Society Reviews", "issns": ["0306-0012", "1460-4744"], "tier": TIER1_FLAGSHIP, "aliases": ["Chem. Soc. Rev."]},
    {"name": "Nature Reviews Chemistry", "issns": ["2397-3358"], "tier": TIER1_FLAGSHIP, "aliases": ["Nat. Rev. Chem."]},
    {"name": "Nature Reviews Materials", "issns": ["2058-8437"], "tier": TIER1_FLAGSHIP, "aliases": ["Nat. Rev. Mater."]},
    {"name": "Nature Reviews Earth & Environment", "issns": ["2662-138X"], "tier": TIER1_FLAGSHIP, "aliases": ["Nat. Rev. Earth Environ."]},
    {"name": "Nature Reviews Physics", "issns": ["2522-5820"], "tier": TIER1_FLAGSHIP, "aliases": ["Nat. Rev. Phys."]},
    {"name": "Reviews of Modern Physics", "issns": ["0034-6861", "1539-0756"], "tier": TIER1_FLAGSHIP, "aliases": ["Rev. Mod. Phys."]},
    {"name": "Progress in Materials Science", "issns": ["0079-6425", "1873-2208"], "tier": TIER1_FLAGSHIP, "aliases": ["Prog. Mater. Sci."]},
    {"name": "Accounts of Chemical Research", "issns": ["0001-4842", "1520-4898"], "tier": TIER1_FLAGSHIP, "aliases": ["Acc. Chem. Res."]},
    {"name": "Coordination Chemistry Reviews", "issns": ["0010-8545", "1873-3840"], "tier": TIER1_FLAGSHIP, "aliases": ["Coord. Chem. Rev."]},
    {"name": "Energy & Environmental Science", "issns": ["1754-5692", "1754-5706"], "tier": TIER1_FLAGSHIP, "aliases": ["Energy Environ. Sci."]},
    {"name": "Annual Review of Physical Chemistry", "issns": ["0066-426X", "1545-1593"], "tier": TIER1_FLAGSHIP, "aliases": ["Annu. Rev. Phys. Chem."]},
    {"name": "Annual Review of Materials Research", "issns": ["1531-7331", "1545-4118"], "tier": TIER1_FLAGSHIP, "aliases": ["Annu. Rev. Mater. Res."]},
    {"name": "Nature", "issns": ["0028-0836", "1476-4687"], "tier": TIER2_HIGH_IMPACT},
    {"name": "Science", "issns": ["0036-8075", "1095-9203"], "tier": TIER2_HIGH_IMPACT},
    {"name": "Nature Catalysis", "issns": ["2520-1158"], "tier": TIER2_HIGH_IMPACT, "aliases": ["Nat. Catal."]},
    {"name": "Nature Energy", "issns": ["2058-7546"], "tier": TIER2_HIGH_IMPACT, "aliases": ["Nat. Energy"]},
    {"name": "Nature Communications", "issns": ["2041-1723"], "tier": TIER2_HIGH_IMPACT, "aliases": ["Nat. Commun."]},
    {"name": "Journal of the American Chemical Society", "issns": ["0002-7863", "1520-5126"], "tier": TIER2_HIGH_IMPACT, "aliases": ["J. Am. Chem. Soc.", "JACS"]},
    {"name": "Angewandte Chemie International Edition", "issns": ["1433-7851", "1521-3773"], "tier": TIER2_HIGH_IMPACT, "aliases": ["Angew. Chem. Int. Ed."]},
    {"name": "Advanced Materials", "issns": ["0935-9648", "1521-4095"], "tier": TIER2_HIGH_IMPACT, "aliases": ["Adv. Mater."]},
    {"name": "Environmental Science & Technology", "issns": ["0013-936X", "1520-5851"], "tier": TIER2_HIGH_IMPACT, "aliases": ["Environ. Sci. Technol.", "ES&T"]},
    {"name": "Applied Catalysis B: Environment and Energy", "issns": ["0926-3373", "1873-3883"], "tier": TIER2_HIGH_IMPACT, "aliases": ["Applied Catalysis B", "Appl. Catal. B"]},
    {"name": "ACS Catalysis", "issns": ["2155-5435"], "tier": TIER2_HIGH_IMPACT},
    {"name": "Chemical Science", "issns": ["2041-6520", "2041-6539"], "tier": TIER2_HIGH_IMPACT, "aliases": ["Chem. Sci."]},
    {"name": "Joule", "issns": ["2542-4351"], "tier": TIER2_HIGH_IMPACT},
    {"name": "Chem", "issns": ["2451-9294"], "tier": TIER2_HIGH_IMPACT},
)

DEFAULT_PUBLISHER_PREFIXES: dict[str, list[str]] = {
    "acs": ["10.1021/"],
    "rsc": ["10.1039/"],
    "elsevier": ["10.1016/"],
    "wiley": ["10.1002/"],
    "nature": ["10.1038/"],
    "springer": ["10.1007/"],
    "science": ["10.1126/"],
    "aip": ["10.1063/"],
    "aps": ["10.1103/"],
    "oup": ["10.1093/"],
    "iop": ["10.1088/"],
    "pnas": ["10.1073/"],
}

_DEFAULT_PUBLISHER_ALIASES = {
    "american chemical society": "acs",
    "acs publications": "acs",
    "royal society of chemistry": "rsc",
    "rsc": "rsc",
    "elsevier": "elsevier",
    "john wiley and sons": "wiley",
    "wiley": "wiley",
    "springer nature": "springer",
    "springer": "springer",
    "nature portfolio": "nature",
    "nature publishing group": "nature",
    "american association for the advancement of science": "science",
    "aaas": "science",
    "aip publishing": "aip",
    "american physical society": "aps",
    "oxford university press": "oup",
    "iop publishing": "iop",
    "national academy of sciences": "pnas",
    "proceedings of the national academy of sciences": "pnas",
}


def _normalize_name(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return re.sub(r"[^a-z0-9]+", "", text)


def _clean_issns(value: Any) -> list[str]:
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, (list, tuple, set)):
        return []
    return list(dict.fromkeys(
        str(item).strip().upper() for item in items
        if isinstance(item, str) and item.strip()
    ))


class VenueRegistry:
    """Resolve journal tiers, ISSNs, and publisher identities from source configuration."""

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        config = config if isinstance(config, Mapping) else {}
        raw = config.get("venue_registry", {})
        raw = raw if isinstance(raw, Mapping) else {}
        self.journals: list[dict[str, Any]] = [dict(item) for item in DEFAULT_JOURNALS]
        self.publisher_prefixes = {
            key: list(values) for key, values in DEFAULT_PUBLISHER_PREFIXES.items()
        }
        self.publisher_aliases = {
            _normalize_name(key): value for key, value in _DEFAULT_PUBLISHER_ALIASES.items()
        }

        custom_publishers = raw.get("publishers", {})
        if isinstance(custom_publishers, Mapping):
            for key, values in custom_publishers.items():
                slug = str(key).strip().casefold()
                prefixes = [values] if isinstance(values, str) else values
                if isinstance(prefixes, (list, tuple)):
                    cleaned = [str(value).strip().lower() for value in prefixes if str(value).strip()]
                    if cleaned:
                        self.publisher_prefixes[slug] = list(dict.fromkeys(cleaned))

        custom_aliases = raw.get("publisher_aliases", {})
        if isinstance(custom_aliases, Mapping):
            self.publisher_aliases.update({
                _normalize_name(key): str(value).strip().casefold()
                for key, value in custom_aliases.items()
            })

        custom_journals = raw.get("journals", [])
        if isinstance(custom_journals, Mapping):
            custom_journals = [
                {"name": name, **(dict(value) if isinstance(value, Mapping) else {})}
                for name, value in custom_journals.items()
            ]
        if isinstance(custom_journals, list):
            for item in custom_journals:
                if not isinstance(item, Mapping) or not str(item.get("name", "")).strip():
                    continue
                entry = dict(item)
                entry["name"] = str(entry["name"]).strip()
                entry["issns"] = _clean_issns(entry.get("issns", entry.get("issn")))
                tier = str(entry.get("tier", entry.get("venue_tier", STANDARD))).upper()
                if tier not in {TIER1_FLAGSHIP, TIER2_HIGH_IMPACT, STANDARD, UNRANKED, PREPRINT}:
                    raise ValueError(f"unsupported venue tier for {entry['name']}: {tier}")
                entry["tier"] = tier
                aliases = entry.get("aliases", [])
                entry["aliases"] = [str(value) for value in aliases] if isinstance(aliases, list) else []
                key = _normalize_name(entry["name"])
                self.journals = [
                    old for old in self.journals if _normalize_name(old["name"]) != key
                ]
                self.journals.append(entry)

        self._venue_lookup: dict[str, dict[str, Any]] = {}
        for entry in self.journals:
            for name in [entry["name"], *entry.get("aliases", [])]:
                self._venue_lookup[_normalize_name(name)] = entry

    def issns_for_tiers(self, tiers: set[str] | None = None) -> list[str]:
        allowed = tiers or {TIER1_FLAGSHIP, TIER2_HIGH_IMPACT}
        # Primary ISSN per journal avoids multiplying Crossref requests by print/eISSN variants.
        return list(dict.fromkeys(
            entry["issns"][0]
            for entry in self.journals
            if entry.get("tier") in allowed and entry.get("issns")
        ))

    def venue_tier(self, journal: str, *, is_preprint: bool = False) -> str:
        if is_preprint:
            return PREPRINT
        entry = self._venue_lookup.get(_normalize_name(journal))
        if entry:
            return str(entry["tier"])
        return STANDARD if journal and str(journal).strip().upper() != "NOT_REPORTED" else UNRANKED

    def publisher_for(self, doi: str = "", reported: str = "") -> str:
        normalized_doi = str(doi or "").strip().lower()
        for slug, prefixes in sorted(
            self.publisher_prefixes.items(),
            key=lambda pair: max((len(value) for value in pair[1]), default=0),
            reverse=True,
        ):
            if any(normalized_doi.startswith(prefix.lower()) for prefix in prefixes):
                return slug
        if reported:
            normalized_reported = _normalize_name(reported)
            for alias, slug in self.publisher_aliases.items():
                if normalized_reported == alias or alias in normalized_reported:
                    return slug
            if str(reported).strip().upper() != "NOT_REPORTED":
                return str(reported).strip()
        return "NOT_REPORTED"

    def resolve_publishers(self, names: list[str] | None) -> tuple[list[str], list[str]]:
        if names is None:
            return [], []
        if not isinstance(names, list):
            raise TypeError("publishers must be a list of publisher keys")
        selected: list[str] = []
        prefixes: list[str] = []
        for raw in names:
            key = str(raw).strip().casefold()
            if not key:
                continue
            normalized = _normalize_name(key)
            slug = self.publisher_aliases.get(normalized, key)
            if slug not in self.publisher_prefixes:
                raise ValueError(f"unknown publisher: {raw}")
            selected.append(slug)
            prefixes.extend(self.publisher_prefixes[slug])
        return list(dict.fromkeys(selected)), list(dict.fromkeys(prefixes))

    def publisher_matches(
        self, doi: str, publisher: str, selected: list[str], prefixes: list[str]
    ) -> bool:
        if not selected:
            return True
        normalized_doi = str(doi or "").strip().lower()
        if any(normalized_doi.startswith(prefix.lower()) for prefix in prefixes):
            return True
        reported = str(publisher or "").strip().casefold()
        return reported in selected


__all__ = [
    "PREPRINT", "STANDARD", "TIER1_FLAGSHIP", "TIER2_HIGH_IMPACT", "TIER_WEIGHTS",
    "UNRANKED", "VenueRegistry",
]

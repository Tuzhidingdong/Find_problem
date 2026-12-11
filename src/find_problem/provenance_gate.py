"""Fail-closed provenance verification before scientific dossiers are finalized."""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from find_problem.schemas import ExtractedPaper, FetchResult, Provenance

_ALLOWED_LOCATIONS = {"MAIN TEXT", "SI", "TABLE", "FIG.", "ABSTRACT-ONLY"}
_NUMBER_RE = re.compile(r"(?<![A-Za-z])[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?")
_METADATA_KEYS = {
    "title", "authors", "journal", "year", "doi", "hypothesis_id", "id", "name",
    "status", "verdict", "method", "notes", "metadata", "bibliography", "references",
}


@dataclass(frozen=True)
class GateViolation:
    code: str
    message: str
    claim: str = ""
    doi: str = ""
    location: str = ""

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


@dataclass
class GateReport:
    passed: bool
    violations: list[GateViolation] = field(default_factory=list)
    checked_claims: int = 0
    corpus_dois: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "violations": [item.to_dict() for item in self.violations],
            "checked_claims": self.checked_claims,
            "corpus_dois": list(self.corpus_dois),
        }


def _get(obj: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if isinstance(obj, Mapping) and name in obj:
            return obj[name]
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _norm_doi(value: Any) -> str:
    doi = str(value or "").strip().lower()
    doi = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", doi)
    doi = re.sub(r"^doi:\s*", "", doi)
    return doi


def _norm_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def _provenance(obj: Any) -> tuple[str, str, str]:
    p = _get(obj, "provenance", default=obj)
    return (
        _norm_doi(_get(p, "doi", default="")),
        str(_get(p, "section", default="") or "").strip(),
        str(_get(p, "figure_table", default="") or "").strip(),
    )


def _infer_location(section: str, figure_table: str) -> str:
    text = f"{section} {figure_table}".lower()
    if "abstract" in text:
        return "Abstract-only"
    if re.search(r"\b(supplementary|supporting information|si)\b", text):
        return "SI"
    if re.search(r"\b(table|tab\.)\s*\w*", figure_table, re.I):
        return "Table"
    if re.search(r"\b(fig(?:ure)?\.?)\s*\w*", figure_table, re.I):
        return "Fig."
    return "Main Text"


def _source_texts(paper: Any) -> list[tuple[tuple[str, str, str], str, str]]:
    """Return exact coordinate, inferred location, and inspectable source text."""
    doi = _norm_doi(_get(paper, "doi", default=""))
    out: list[tuple[tuple[str, str, str], str, str]] = []
    for section in (_get(paper, "sections", default=[]) or []):
        coord = _provenance(section)
        text = str(_get(section, "text", default="") or "")
        out.append((coord, _infer_location(coord[1], coord[2]), text))
    for record in (_get(paper, "figures_tables", default=[]) or []):
        coord = _provenance(record)
        kind = str(_get(record, "kind", default="")).lower()
        inferred = _infer_location(coord[1], coord[2])
        if inferred == "Main Text":
            inferred = "Table" if "table" in kind else "Fig." if "fig" in kind else inferred
        text = str(_get(record, "caption", default="") or "")
        out.append((coord, inferred, text))
    for claim in (_get(paper, "quantitative_claims", default=[]) or []):
        coord = _provenance(claim)
        inferred = _infer_location(coord[1], coord[2])
        text = " ".join(str(_get(claim, key, default="") or "") for key in ("claim", "value", "unit"))
        out.append((coord, inferred, text))
    for limitation in (_get(paper, "stated_limitations", default=[]) or []):
        coord = _provenance(limitation)
        out.append((coord, _infer_location(coord[1], coord[2]), str(_get(limitation, "text", default="") or "")))
    # Empty DOI is never promoted from a parent record silently. Provenance must carry it.
    return out


def _fetch_index(fetch_results: Iterable[FetchResult | Mapping[str, Any]] | Mapping[str, Any] | None) -> dict[str, dict[str, str]]:
    if fetch_results is None:
        return {}
    values = fetch_results.values() if isinstance(fetch_results, Mapping) and not _get(fetch_results, "doi") else fetch_results
    if not isinstance(values, Iterable) or isinstance(values, (str, bytes, Mapping)):
        values = [fetch_results]
    result: dict[str, dict[str, str]] = {}
    for item in values:
        doi = _norm_doi(_get(item, "doi", default=""))
        if doi:
            main_status = str(_get(item, "main_status", "status", default="OK") or "OK").split(".")[-1].upper()
            si_status = str(_get(item, "si_status", default="OK") or "OK").split(".")[-1].upper()
            result[doi] = {"main_status": main_status, "si_status": si_status}
    return result


def _extract_claims(dossier: Any) -> list[Any]:
    if isinstance(dossier, (list, tuple)):
        return list(dossier)
    if isinstance(dossier, str):
        return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", dossier) if s.strip()]
    if not isinstance(dossier, Mapping):
        return [dossier]
    claims: list[Any] = []
    found = False
    for key in ("claims", "factual_claims", "quantitative_claims", "facts"):
        values = dossier.get(key)
        if values:
            found = True
            claims.extend(values if isinstance(values, (list, tuple)) else [values])
    for key in ("report", "markdown", "body", "narrative", "summary"):
        value = dossier.get(key)
        if isinstance(value, str) and value.strip():
            found = True
            claims.extend(s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", value) if s.strip())
    if not found:
        # Be conservative: claim-like values are checked; bibliographic metadata is skipped.
        for key, value in dossier.items():
            if key.lower() in _METADATA_KEYS:
                continue
            if isinstance(value, (str, int, float, Mapping)):
                claims.append(value if isinstance(value, Mapping) else {"claim": str(value)})
            elif isinstance(value, (list, tuple)):
                claims.extend(value)
    return claims


def _claim_fields(claim: Any) -> tuple[str, Any, Any, Any]:
    if isinstance(claim, str):
        return claim, None, None, None
    text = str(_get(claim, "claim", "text", "statement", default="") or "")
    prov = _get(claim, "provenance", default=None)
    evidence = _get(claim, "evidence", "source_excerpt", "quote", default=None)
    location = _get(claim, "location", default=_get(prov, "location", default=None))
    return text, prov, evidence, location


def _numeric_values(claim: Any, claim_text: str) -> list[str]:
    values = [m.group(0) for m in _NUMBER_RE.finditer(claim_text)]
    explicit_value = _get(claim, "value", default=None)
    if isinstance(explicit_value, (int, float)) and not isinstance(explicit_value, bool):
        values.append(str(explicit_value))
    elif isinstance(explicit_value, str):
        values.extend(m.group(0) for m in _NUMBER_RE.finditer(explicit_value))
    # Preserve first occurrence; comparison below is numeric rather than formatting-specific.
    return list(dict.fromkeys(values))


def _number_exists(number: str, text: str) -> bool:
    try:
        target = float(number)
    except ValueError:
        return False
    for match in _NUMBER_RE.finditer(text):
        try:
            if float(match.group(0)) == target:
                return True
        except ValueError:
            continue
    return False


def _claim_tokens(value: str) -> set[str]:
    stop = {"the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "by", "was", "were", "is", "are", "be", "been", "being", "at", "as", "with", "from"}
    return {token for token in re.findall(r"[a-z][a-z0-9-]*", value.casefold()) if token not in stop}


def _polarity_conflict(claim: str, evidence: str) -> bool:
    opposites = (("increase", "decrease"), ("higher", "lower"), ("rise", "fall"), ("enhance", "suppress"), ("promote", "inhibit"), ("positive", "negative"))
    claim_words = set(re.findall(r"[a-z]+", claim.casefold()))
    evidence_words = set(re.findall(r"[a-z]+", evidence.casefold()))
    for left, right in opposites:
        if (left in claim_words and right in evidence_words and left not in evidence_words) or (right in claim_words and left in evidence_words and right not in evidence_words):
            return True
    return False


def verify_claims(
    claims: Sequence[Any], corpus: Iterable[ExtractedPaper | Mapping[str, Any] | Any], *,
    fetch_results: Iterable[FetchResult | Mapping[str, Any]] | Mapping[str, Any] | None = None,
) -> GateReport:
    """Verify each factual claim against an exact corpus DOI/location and source excerpt.

    A paraphrased claim must supply `evidence`/`source_excerpt` as a verbatim excerpt from
    the cited local source. Exact-quote claims can use their own text as the evidence span.
    """
    papers = list(corpus)
    corpus_dois = sorted({_norm_doi(_get(p, "doi", default="")) for p in papers if _norm_doi(_get(p, "doi", default=""))})
    source_map: dict[tuple[str, str, str], list[tuple[str, str]]] = {}
    for paper in papers:
        for coordinate, location, text in _source_texts(paper):
            if coordinate[0]:
                source_map.setdefault(coordinate, []).append((location, text))
    fetch_map = _fetch_index(fetch_results)
    violations: list[GateViolation] = []
    checked = 0

    for claim in claims:
        claim_text, provenance, evidence, explicit_location = _claim_fields(claim)
        claim_text = claim_text.strip()
        if not claim_text and _get(claim, "value", default=None) is not None:
            claim_text = f"{_get(claim, 'value')} {_get(claim, 'unit', default='')}".strip()
        checked += 1
        if provenance is None:
            violations.append(GateViolation("MISSING_PROVENANCE", "Claim has no DOI/section/figure-table provenance.", claim_text))
            continue
        doi, section, figure_table = _provenance(provenance)
        inferred_location = _infer_location(section, figure_table)
        location = str(explicit_location or inferred_location).strip()
        if not doi:
            violations.append(GateViolation("MISSING_DOI", "Claim provenance has no DOI.", claim_text, location=location))
            continue
        if doi not in corpus_dois:
            violations.append(GateViolation("DOI_NOT_IN_CORPUS", "Cited DOI is not present in the local ExtractedPaper corpus.", claim_text, doi, location))
            continue
        if not section or not figure_table:
            violations.append(GateViolation("INCOMPLETE_LOCATION", "Provenance must include both section and figure/table coordinates.", claim_text, doi, location))
            continue
        if location.upper() not in _ALLOWED_LOCATIONS:
            violations.append(GateViolation("INVALID_LOCATION", f"Unsupported source location tag: {location!r}.", claim_text, doi, location))
            continue
        coordinates = (doi, section, figure_table)
        sources = source_map.get(coordinates, [])
        if not sources:
            violations.append(GateViolation("LOCATION_NOT_IN_CORPUS", "The DOI exists, but the cited section/figure-table coordinates do not.", claim_text, doi, location))
            continue
        actual_locations = {loc.upper() for loc, _ in sources}
        if location.upper() not in actual_locations:
            violations.append(GateViolation("LOCATION_TAG_MISMATCH", f"Claim location {location!r} does not match the corpus source location {sorted(actual_locations)!r}.", claim_text, doi, location))
            continue

        fetch = fetch_map.get(doi, {})
        main_status = fetch.get("main_status", "OK")
        si_status = fetch.get("si_status", "OK")
        if location.upper() == "ABSTRACT-ONLY":
            # Abstract-only claims remain permissible even if full text retrieval failed.
            pass
        elif main_status in {"ACCESS_FAILED", "AUTH_EXPIRED"}:
            violations.append(GateViolation("FULLTEXT_ACCESS_FAILED", f"Main text access is {main_status}; only Abstract-only claims are allowed.", claim_text, doi, location))
            continue
        elif location.upper() == "SI" and si_status in {"ACCESS_FAILED", "AUTH_EXPIRED", "NOT_FOUND"}:
            violations.append(GateViolation("SI_ACCESS_FAILED", f"Supplementary-information access is {si_status}; SI claims are blocked.", claim_text, doi, location))
            continue

        combined_source = "\n".join(text for _, text in sources)
        evidence_text = str(evidence).strip() if evidence is not None else claim_text
        if evidence_text and _norm_text(evidence_text) not in _norm_text(combined_source):
            violations.append(GateViolation("EVIDENCE_NOT_IN_CORPUS", "Claim evidence is not an exact text span in the cited local source.", claim_text, doi, location))
            continue
        if claim_text and _norm_text(claim_text) not in _norm_text(evidence_text):
            claim_tokens = _claim_tokens(claim_text)
            evidence_tokens = _claim_tokens(evidence_text)
            if not claim_tokens.issubset(evidence_tokens) or _polarity_conflict(claim_text, evidence_text):
                violations.append(GateViolation("CLAIM_NOT_SUPPORTED_BY_EVIDENCE", "Claim wording is not supported by the cited verbatim evidence span.", claim_text, doi, location))
                continue
        numbers = _numeric_values(claim, claim_text)
        missing_numbers = [n for n in numbers if not _number_exists(n, combined_source)]
        if missing_numbers:
            violations.append(GateViolation("QUANTITATIVE_VALUE_NOT_VERIFIED", f"Numeric value(s) {missing_numbers!r} do not occur in the cited local source.", claim_text, doi, location))
            continue
        if not evidence_text:
            violations.append(GateViolation("MISSING_EVIDENCE_SPAN", "Factual claim has no verbatim evidence span to verify.", claim_text, doi, location))
            continue

    return GateReport(not violations, violations, checked, corpus_dois)


def verify_dossier(
    dossier: Any, corpus: Iterable[ExtractedPaper | Mapping[str, Any] | Any], *,
    fetch_results: Iterable[FetchResult | Mapping[str, Any]] | Mapping[str, Any] | None = None,
) -> GateReport:
    """Hard gate for a dossier mapping, list of claims, or text report."""
    return verify_claims(_extract_claims(dossier), corpus, fetch_results=fetch_results)


# Friendly aliases for pipeline integrations.
run_provenance_gate = verify_dossier
check_provenance = verify_claims

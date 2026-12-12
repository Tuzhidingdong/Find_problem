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


def _merge_gate_reports(reports: Sequence[GateReport]) -> GateReport:
    violations = [violation for report in reports for violation in report.violations]
    dois = sorted({doi for report in reports for doi in report.corpus_dois})
    return GateReport(
        passed=not violations,
        violations=violations,
        checked_claims=sum(report.checked_claims for report in reports),
        corpus_dois=dois,
    )


def verify_open_problem(
    problem: Any,
    gap_result: Any,
    review_paper: Any,
    recent_papers: Iterable[Any],
    fetch_results: Iterable[FetchResult | Mapping[str, Any]] | Mapping[str, Any] | None = None,
) -> GateReport:
    """Fail closed unless an UNRESOLVED problem and its review/latest-literature basis are real.

    The original review excerpt must occur verbatim (whitespace-normalized only) at the
    exact DOI/section/figure coordinates. Every DOI recorded as checked by the gap verifier
    must resolve to a locally extracted, inspectable post-review paper. A query plan alone,
    a BLOCKED_ACCESS outcome, or a fabricated DOI is never sufficient to open a loop.
    """
    from find_problem.schemas import GapCheckResult, OpenProblem, ResolutionStatus

    violations: list[GateViolation] = []
    if isinstance(problem, Mapping):
        try:
            problem = OpenProblem.from_dict(dict(problem))
        except (KeyError, TypeError, ValueError) as exc:
            return GateReport(False, [GateViolation(
                "INVALID_OPEN_PROBLEM", f"OpenProblem cannot be parsed: {exc}"
            )])
    if not isinstance(problem, OpenProblem):
        return GateReport(False, [GateViolation(
            "INVALID_OPEN_PROBLEM", "A typed OpenProblem is required."
        )])

    if isinstance(gap_result, Mapping):
        try:
            gap_result = GapCheckResult.from_dict(dict(gap_result))
        except (KeyError, TypeError, ValueError) as exc:
            return GateReport(False, [GateViolation(
                "INVALID_GAP_CHECK", f"GapCheckResult cannot be parsed: {exc}",
                claim=problem.statement, doi=problem.review_doi,
            )])
    if not isinstance(gap_result, GapCheckResult):
        return GateReport(False, [GateViolation(
            "MISSING_GAP_CHECK", "A typed, persisted GapCheckResult is required.",
            claim=problem.statement, doi=problem.review_doi,
        )])

    if gap_result.problem_id != problem.problem_id:
        violations.append(GateViolation(
            "PROBLEM_ID_MISMATCH", "GapCheckResult does not refer to this OpenProblem.",
            problem.statement, problem.review_doi,
        ))
    if gap_result.status is not ResolutionStatus.UNRESOLVED:
        violations.append(GateViolation(
            "PROBLEM_NOT_UNRESOLVED",
            f"Only UNRESOLVED problems may enter hypothesis iteration (got {gap_result.status.value}).",
            problem.statement, problem.review_doi,
        ))

    year_match = re.search(r"\b(?:19|20|21)\d{2}\b", gap_result.search_window)
    try:
        review_year = int(re.search(r"\b(?:19|20|21)\d{2}\b", str(problem.review_year)).group(0))
    except (AttributeError, TypeError, ValueError):
        review_year = None
    if not year_match or review_year is None or int(year_match.group(0)) > review_year:
        violations.append(GateViolation(
            "INVALID_GAP_SEARCH_WINDOW",
            "The latest-literature search window must start no later than the review publication year.",
            problem.statement, problem.review_doi,
        ))

    if not _norm_doi(problem.provenance.doi) or (
        _norm_doi(problem.provenance.doi) != _norm_doi(problem.review_doi)
    ):
        violations.append(GateViolation(
            "REVIEW_DOI_MISMATCH", "OpenProblem review DOI and its provenance DOI do not match.",
            problem.statement, problem.review_doi,
        ))

    if isinstance(review_paper, Mapping):
        try:
            review_paper = ExtractedPaper.from_dict(dict(review_paper))
        except (KeyError, TypeError, ValueError) as exc:
            review_paper = None
            violations.append(GateViolation(
                "INVALID_REVIEW_PAPER", f"Review source artifact cannot be parsed: {exc}",
                problem.statement, problem.review_doi,
            ))
    if review_paper is None:
        violations.append(GateViolation(
            "MISSING_REVIEW_SOURCE", "Original extracted review paper is required to verify the problem.",
            problem.statement, problem.review_doi,
        ))
    else:
        review_doi = _norm_doi(_get(review_paper, "doi", default=""))
        if review_doi != _norm_doi(problem.review_doi):
            violations.append(GateViolation(
                "REVIEW_PAPER_DOI_MISMATCH", "Embedded review paper DOI does not match OpenProblem.review_doi.",
                problem.statement, problem.review_doi,
            ))
        quote = _norm_text(problem.source_excerpt)
        target_coordinate = (
            _norm_doi(problem.provenance.doi),
            str(problem.provenance.section).strip(),
            str(problem.provenance.figure_table).strip(),
        )
        exact_match = any(
            coordinate == target_coordinate and quote and quote in _norm_text(source_text)
            for coordinate, _, source_text in _source_texts(review_paper)
        )
        if not exact_match:
            violations.append(GateViolation(
                "REVIEW_EXCERPT_NOT_VERIFIED",
                "OpenProblem.source_excerpt is not a verbatim span at its declared review DOI/section/figure coordinates.",
                problem.statement, problem.review_doi, problem.provenance.section,
            ))

    papers: list[Any] = []
    for paper in recent_papers or []:
        if isinstance(paper, Mapping):
            try:
                paper = ExtractedPaper.from_dict(dict(paper))
            except (KeyError, TypeError, ValueError):
                continue
        papers.append(paper)
    paper_index = {
        _norm_doi(_get(paper, "doi", default="")): paper
        for paper in papers if _norm_doi(_get(paper, "doi", default=""))
    }
    checked = {_norm_doi(doi) for doi in gap_result.checked_dois if _norm_doi(doi)}
    if not checked:
        violations.append(GateViolation(
            "NO_LATEST_LITERATURE_CHECKED",
            "GapCheckResult has no checked DOI records; an empty search cannot establish an unresolved gap.",
            problem.statement,
        ))
    for doi in sorted(checked):
        paper = paper_index.get(doi)
        if paper is None:
            violations.append(GateViolation(
                "CHECKED_DOI_NOT_IN_CORPUS",
                "A DOI listed as checked is absent from the persisted extracted-paper corpus.",
                problem.statement, doi,
            ))
            continue
        sources = _source_texts(paper)
        if not any(text.strip() for _, _, text in sources):
            violations.append(GateViolation(
                "LATEST_SOURCE_NOT_INSPECTABLE",
                "The checked latest-literature record contains no inspectable extracted text.",
                problem.statement, doi,
            ))

    if gap_result.provenance:
        # UNRESOLVED results should not contain source records that the verifier treats as a
        # positive solution; retaining such records would make the status internally unclear.
        for source in gap_result.provenance:
            source_doi = _norm_doi(source.doi)
            if source_doi not in checked:
                violations.append(GateViolation(
                    "GAP_PROVENANCE_DOI_NOT_CHECKED",
                    "GapCheckResult provenance includes a DOI not listed among checked papers.",
                    problem.statement, source.doi,
                ))
                continue
            source_paper = paper_index.get(source_doi)
            source_coordinate = (
                source_doi, str(source.section).strip(), str(source.figure_table).strip()
            )
            if source_paper is None or not any(
                coordinate == source_coordinate
                for coordinate, _, _ in _source_texts(source_paper)
            ):
                violations.append(GateViolation(
                    "GAP_PROVENANCE_COORDINATE_NOT_VERIFIED",
                    "GapCheckResult latest-literature DOI/section/figure coordinates are absent from the extracted corpus.",
                    problem.statement, source.doi, source.section,
                ))

    fetch_map = _fetch_index(fetch_results)
    for doi in sorted(checked):
        status = fetch_map.get(doi, {}).get("main_status", "OK")
        if status in {"ACCESS_FAILED", "AUTH_EXPIRED"} and doi not in paper_index:
            violations.append(GateViolation(
                "LATEST_FULLTEXT_ACCESS_FAILED",
                f"Checked post-review paper full text is {status}; it cannot support an UNRESOLVED finding.",
                problem.statement, doi,
            ))

    return GateReport(
        passed=not violations,
        violations=violations,
        checked_claims=1,
        corpus_dois=sorted(set(paper_index) | ({_norm_doi(problem.review_doi)} if review_paper else set())),
    )


def _finding_dois(row: Mapping[str, Any]) -> set[str]:
    """Collect DOI values bound to actual evidence items, never orphan provenance rows."""
    evidence_items = row.get("evidence", [])
    if isinstance(evidence_items, (str, Mapping)):
        evidence_items = [evidence_items]
    provenance_items = row.get("provenance", [])
    if isinstance(provenance_items, Mapping):
        provenance_items = [provenance_items]
    if not isinstance(evidence_items, list):
        return set()
    if not isinstance(provenance_items, list):
        provenance_items = []

    dois: set[str] = set()
    for index, item in enumerate(evidence_items):
        if not isinstance(item, Mapping):
            continue
        doi = _norm_doi(item.get("doi"))
        if doi:
            dois.add(doi)
        provenance = item.get("provenance")
        if not isinstance(provenance, Mapping):
            provenance = (
                provenance_items[index] if index < len(provenance_items)
                else provenance_items[0] if len(provenance_items) == 1
                else None
            )
        if isinstance(provenance, Mapping):
            doi = _norm_doi(provenance.get("doi"))
            if doi:
                dois.add(doi)
    return dois


def _has_counter_evidence_check(row: Mapping[str, Any]) -> bool:
    """Accept an explicit check or a clearly reasoned nearest-prior-art explanation."""
    checked = row.get("counter_evidence_checked")
    if isinstance(checked, str):
        if checked.strip() and _norm_text(checked) not in {
            "none", "n/a", "na", "not applicable", "not checked"
        }:
            return True
    elif isinstance(checked, (list, tuple)):
        if any(str(item or "").strip() for item in checked):
            return True
    elif isinstance(checked, Mapping):
        if any(str(value or "").strip() for value in checked.values()):
            return True

    findings_text = _norm_text(row.get("findings", ""))
    identifies_nearest = bool(re.search(
        r"\b(closest|nearest|most relevant)\b", findings_text
    )) and bool(re.search(
        r"\b(counterexample|prior art|precedent|prior work|previous study|earlier paper)\b",
        findings_text,
    ))
    explains_why_not_kill = bool(re.search(
        r"\b(does not|do not|doesn't|fails to|cannot|insufficient|different scope|"
        r"lacks|not reproduce|not explain|not falsify|not contradict)\b",
        findings_text,
    ))
    return identifies_nearest and explains_why_not_kill


def verify_hypothesis_evidence(
    findings: Mapping[str, Any],
    corpus: Iterable[ExtractedPaper | Mapping[str, Any] | Any],
    *,
    fetch_results: Iterable[FetchResult | Mapping[str, Any]] | Mapping[str, Any] | None = None,
    review_doi: str | None = None,
) -> GateReport:
    """Verify every literature-backed adversarial finding against exact local source spans.

    Every one of the four vectors must be reviewed and supply at least one evidence item
    and a complete DOI/section/figure-table provenance record. A planned query or free-text
    assertion is not accepted as inspected evidence.
    """
    violations: list[GateViolation] = []
    claims: list[dict[str, Any]] = []
    independent_adversarial_dois: set[str] = set()
    if not isinstance(findings, Mapping):
        return GateReport(False, [GateViolation(
            "INVALID_FINDINGS", "Falsification findings must be a mapping keyed by attack vector."
        )])

    for vector in (
        "direct_counterexamples",
        "blank_controls_and_extreme_limits",
        "adjacent_field_prior_art",
        "recent_theoretical_scoops",
    ):
        row = findings.get(vector)
        if not isinstance(row, Mapping):
            violations.append(GateViolation(
                "FINDING_NOT_REVIEWED", f"Attack vector {vector} has no structured finding."
            ))
            continue
        if str(row.get("status", "")).upper() not in {"REVIEWED", "COMPLETED"}:
            violations.append(GateViolation(
                "FINDING_NOT_REVIEWED", f"Attack vector {vector} is not marked REVIEWED/COMPLETED."
            ))
        if not row.get("search_date") or not row.get("sources") or not row.get("inspected_records"):
            violations.append(GateViolation(
                "INCOMPLETE_SEARCH_RECORD",
                f"Attack vector {vector} lacks search date, sources, or inspected records."
            ))
        if str(row.get("access_status", "")).upper() not in {"OK", "ACCESSIBLE"}:
            violations.append(GateViolation(
                "FINDING_ACCESS_NOT_VERIFIED", f"Attack vector {vector} has no confirmed accessible source."
            ))
        if str(row.get("decision", "")).upper() == "NO_KILL" and not _has_counter_evidence_check(row):
            violations.append(GateViolation(
                "NO_KILL_WITHOUT_COUNTER_EVIDENCE",
                f"Attack vector {vector} is marked NO_KILL without a non-empty counter_evidence_checked "
                "record or an explicit closest-counterexample/prior-art explanation in findings."
            ))
        if vector in {"direct_counterexamples", "recent_theoretical_scoops"} and review_doi:
            independent_adversarial_dois.update(
                doi for doi in _finding_dois(row) if doi != _norm_doi(review_doi)
            )

        evidence_items = row.get("evidence", [])
        if isinstance(evidence_items, (str, Mapping)):
            evidence_items = [evidence_items]
        provenance_items = row.get("provenance", [])
        if isinstance(provenance_items, Mapping):
            provenance_items = [provenance_items]
        if not isinstance(evidence_items, list) or not evidence_items:
            violations.append(GateViolation(
                "FINDING_EVIDENCE_MISSING", f"Attack vector {vector} has no source evidence."
            ))
            continue
        if not isinstance(provenance_items, list) or not provenance_items:
            violations.append(GateViolation(
                "FINDING_PROVENANCE_MISSING", f"Attack vector {vector} has no DOI/coordinate provenance."
            ))
            continue
        for index, evidence_item in enumerate(evidence_items):
            evidence = evidence_item if isinstance(evidence_item, Mapping) else {
                "claim": str(evidence_item), "source_excerpt": str(evidence_item)
            }
            provenance = evidence.get("provenance")
            if provenance is None:
                provenance = provenance_items[index] if index < len(provenance_items) else (
                    provenance_items[0] if len(provenance_items) == 1 else None
                )
            if not isinstance(provenance, Mapping):
                violations.append(GateViolation(
                    "FINDING_PROVENANCE_MISSING",
                    f"Evidence item {index + 1} in {vector} has no provenance mapping."
                ))
                continue
            excerpt = evidence.get("source_excerpt", evidence.get("excerpt", evidence.get("quote")))
            if not isinstance(excerpt, str) or not excerpt.strip():
                violations.append(GateViolation(
                    "FINDING_EXCERPT_MISSING",
                    f"Evidence item {index + 1} in {vector} has no verbatim source excerpt."
                ))
                continue
            claims.append({
                "claim": str(evidence.get("claim") or evidence.get("statement") or excerpt),
                "evidence": excerpt,
                "provenance": dict(provenance),
            })

    if review_doi and not independent_adversarial_dois:
        violations.append(GateViolation(
            "SELF_CITATION_ONLY_ADVERSARIAL",
            "The direct_counterexamples and recent_theoretical_scoops vectors cite no DOI independent "
            "of the original review; the review itself cannot serve as external adversarial evidence.",
            doi=_norm_doi(review_doi),
        ))

    claim_report = verify_claims(claims, corpus, fetch_results=fetch_results) if claims else GateReport(
        False, [GateViolation("NO_VERIFIABLE_HYPOTHESIS_EVIDENCE", "No complete source-backed finding could be verified.")]
    )
    violations.extend(claim_report.violations)
    return GateReport(
        passed=not violations,
        violations=violations,
        checked_claims=claim_report.checked_claims,
        corpus_dois=claim_report.corpus_dois,
    )



def verify_scoop_audit(scoop_audit: Mapping[str, Any], *, mechanism: str) -> GateReport:
    """Require an executed mechanism-relevant search before high-confidence promotion."""
    violations: list[GateViolation] = []
    if not isinstance(scoop_audit, Mapping):
        return GateReport(False, [GateViolation(
            "SCOOP_AUDIT_INVALID", "Scoop audit must be a JSON object."
        )])
    queries = scoop_audit.get("queries_executed")
    if not isinstance(queries, list) or not any(
        isinstance(query, str) and query.strip() for query in queries
    ):
        violations.append(GateViolation(
            "SCOOP_QUERIES_MISSING",
            "The scoop audit contains no executed wide-net literature queries."
        ))
    stop = {
        "the", "and", "for", "with", "from", "that", "this", "via", "based",
        "mechanism", "process", "system", "effect", "study", "using", "role",
    }
    mechanism_terms = {
        token for token in re.findall(r"[a-z0-9]+", str(mechanism or "").casefold())
        if len(token) > 2 and token not in stop
    }
    related = False
    if isinstance(queries, list) and mechanism_terms:
        required_overlap = min(2, len(mechanism_terms))
        for query in queries:
            if not isinstance(query, str):
                continue
            query_terms = set(re.findall(r"[a-z0-9]+", query.casefold()))
            if len(mechanism_terms.intersection(query_terms)) >= required_overlap:
                related = True
                break
    if not related:
        violations.append(GateViolation(
            "SCOOP_MECHANISM_QUERY_MISSING",
            "No executed scoop query independently contains the core terms of this hypothesis mechanism."
        ))
    return GateReport(
        passed=not violations, violations=violations, checked_claims=0, corpus_dois=[],
    )

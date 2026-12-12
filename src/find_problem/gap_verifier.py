"""Verify review-derived gaps against later literature with fail-closed provenance."""
from __future__ import annotations

import re
from typing import Any

from .schemas import (
    ExtractedPaper, FetchResult, GapCheckResult, OpenProblem, Provenance, ResolutionStatus,
)


def _normalize_doi(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    value = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", value.strip(), flags=re.I)
    value = re.sub(r"^doi\s*:\s*", "", value, flags=re.I)
    return value.split("?", 1)[0].split("#", 1)[0].strip().strip(".,;").casefold()


def _review_year(value: Any) -> int:
    match = re.search(r"\b(?:19|20|21)\d{2}\b", str(value or ""))
    if not match:
        raise ValueError("problem.review_year must contain a four-digit year")
    return int(match.group(0))


_GAP_QUERY_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "been", "being", "between", "by",
    "can", "could", "for", "from", "in", "into", "is", "it", "its", "of", "on",
    "or", "our", "that", "the", "their", "there", "these", "this", "those", "to",
    "under", "using", "was", "were", "with", "within", "without", "should", "would",
    "we", "they", "which", "while", "where", "when", "what", "how", "whether",
    "remains", "remain", "remained", "poorly", "well", "understood", "unknown",
    "unclear", "clear", "elusive", "question", "problem", "issue",
    "challenge", "challenges", "review", "future", "work", "study", "studies",
    "research", "outlook", "perspective", "perspectives", "conclusion", "conclusions",
    "limitation", "limitations", "key", "major", "significant", "important",
    "realistic", "practical", "conditions", "condition", "different", "various",
}
_GAP_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:[A-Z][a-z]?\d*(?:\.\d+)?){2,}(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])[A-Z]{2,}[A-Z0-9-]*(?![A-Za-z0-9])"
    r"|[A-Za-z][A-Za-z0-9]*(?:[-/][A-Za-z0-9]+)*"
)


def _gap_tokens(text: str) -> list[str]:
    """Keep chemical formulas, alphanumeric species, acronyms, and technical compounds intact."""
    return [match.group(0) for match in _GAP_TOKEN_RE.finditer(text or "")]


def _core_gap_keywords(statement: str, *, max_terms: int = 8) -> list[str]:
    """Extract a deterministic 4–8-term query core without quoting the source sentence."""
    tokens = _gap_tokens(statement)
    ranked: dict[str, tuple[int, int, str]] = {}
    for position, token in enumerate(tokens):
        folded = token.casefold()
        if folded in _GAP_QUERY_STOPWORDS or (
            len(folded) < 3 and not any(ch.isdigit() for ch in token)
        ):
            continue
        is_special = (
            any(ch.isdigit() for ch in token) or token.isupper()
            or "-" in token or "/" in token
        )
        score = 5 if is_special else 2 if len(token) >= 7 else 1
        old = ranked.get(folded)
        if old is None:
            ranked[folded] = (score, position, token)
        else:
            ranked[folded] = (old[0] + 1, old[1], old[2])
    selected = sorted(ranked.items(), key=lambda item: (-item[1][0], item[1][1]))[:max_terms]
    return [value[2] for _, value in sorted(selected, key=lambda item: item[1][1])]


def build_gap_verification_queries(
    problem: OpenProblem, *, current_year: int
) -> list[str]:
    """Build three deterministic, field-aware Boolean searches for post-review literature."""
    if isinstance(current_year, bool) or not isinstance(current_year, int):
        raise TypeError("current_year must be an integer")
    review_year = _review_year(problem.review_year)
    if review_year > current_year:
        raise ValueError("review_year cannot exceed current_year")
    statement = " ".join(problem.statement.split()).strip().strip('"')
    if not statement:
        raise ValueError("problem.statement must not be empty")
    keywords = _core_gap_keywords(statement)
    if len(keywords) < 4:
        extra = [
            token for token in _core_gap_keywords(
                statement + " " + str(problem.field_context or ""), max_terms=8
            ) if token.casefold() not in {item.casefold() for item in keywords}
        ]
        keywords.extend(extra[:8 - len(keywords)])
    if not keywords:
        raise ValueError("problem.statement must contain searchable scientific keywords")
    core_clause = " AND ".join(f'"{term}"' for term in keywords[:8])

    context = " ".join(str(problem.field_context or "").split()).strip().strip('"')
    context_terms = [
        token for token in _gap_tokens(context)
        if token.casefold() not in _GAP_QUERY_STOPWORDS
    ][:4]
    if not context_terms:
        context_terms = keywords[-min(3, len(keywords)):]
    topic_clause = " OR ".join(f'"{term}"' for term in context_terms)
    field_constraint = f' AND "{context}"' if context else ""

    # after: is inclusive of the year immediately following review publication.
    after_year = max(1800, review_year - 1)
    return [
        f"{core_clause} AND (mechanism OR kinetics OR DFT OR calculation) after:{after_year}",
        f"{core_clause} AND (resolved OR demonstrated OR selectivity OR pathway) after:{after_year}",
        f"{core_clause} AND ({topic_clause}){field_constraint} after:{after_year}",
    ]


def _source_spans(paper: ExtractedPaper) -> list[tuple[str, Provenance]]:
    spans: list[tuple[str, Provenance]] = []
    spans.extend((item.text, item.provenance) for item in paper.sections)
    spans.extend((item.caption, item.provenance) for item in paper.figures_tables)
    spans.extend((item.claim, item.provenance) for item in paper.quantitative_claims)
    spans.extend((item.text, item.provenance) for item in paper.stated_limitations)
    return spans


def _normalized_span(value: str) -> str:
    # Normalize only whitespace; quotation case and wording remain citation-significant.
    return " ".join(value.split())


def _verified_provenance(
    evidence: dict[str, Any], papers_by_doi: dict[str, ExtractedPaper]
) -> Provenance | None:
    doi = _normalize_doi(evidence.get("doi"))
    paper = papers_by_doi.get(doi)
    if paper is None:
        return None
    excerpt = evidence.get("source_excerpt", evidence.get("excerpt"))
    if not isinstance(excerpt, str) or not excerpt.strip():
        return None
    raw_provenance = evidence.get("provenance")
    if not isinstance(raw_provenance, dict):
        return None
    try:
        supplied = Provenance.from_dict(raw_provenance)
    except (KeyError, TypeError, ValueError):
        return None
    if _normalize_doi(supplied.doi) != doi:
        return None
    quote = _normalized_span(excerpt)
    for local_text, local_provenance in _source_spans(paper):
        if quote and quote in _normalized_span(local_text) and local_provenance == supplied:
            return local_provenance
    return None


def _fetch_status(result: FetchResult) -> str:
    value = getattr(result, "main_status", "")
    return str(getattr(value, "value", value)).upper()


def evaluate_gap_resolution(
    problem: OpenProblem,
    recent_papers: list[ExtractedPaper],
    fetch_results: list[FetchResult] | None = None,
    *,
    resolutions: dict | None = None,
) -> GapCheckResult:
    """Classify a gap using retrieved post-review papers and source-verified evidence.

    resolutions may be keyed by problem_id or be a single resolution object. Evidence items
    must include DOI, verbatim source_excerpt, and all three provenance fields.
    """
    review_year = _review_year(problem.review_year)
    if not isinstance(recent_papers, list) or not all(
        isinstance(item, ExtractedPaper) for item in recent_papers
    ):
        raise TypeError("recent_papers must be a list of ExtractedPaper")
    if fetch_results is not None and (
        not isinstance(fetch_results, list)
        or not all(isinstance(item, FetchResult) for item in fetch_results)
    ):
        raise TypeError("fetch_results must be a list of FetchResult or None")
    papers_by_doi = {
        _normalize_doi(paper.doi): paper
        for paper in recent_papers if _normalize_doi(paper.doi)
    }
    checked_dois = sorted({paper.doi for paper in recent_papers if _normalize_doi(paper.doi)})
    search_window = f"{review_year}-present"

    if fetch_results:
        fetch_by_doi = {
            _normalize_doi(result.doi): result
            for result in fetch_results if _normalize_doi(result.doi)
        }
        # Consider the union: an accessible fetch result must prevent an all-blocked verdict,
        # even when its extraction artifact has not yet been written.
        candidate_keys = set(papers_by_doi) | set(fetch_by_doi)
        matched = [fetch_by_doi[key] for key in candidate_keys if key in fetch_by_doi]
        has_readable_text = any(
            paper.sections or paper.figures_tables or paper.quantitative_claims or paper.stated_limitations
            for paper in recent_papers
        )
        if (
            candidate_keys and not has_readable_text
            and len(matched) == len(candidate_keys)
            and all(_fetch_status(item) in {"ACCESS_FAILED", "AUTH_EXPIRED"} for item in matched)
        ):
            failed_dois = sorted(item.doi for item in matched)
            return GapCheckResult(
                problem_id=problem.problem_id,
                status=ResolutionStatus.BLOCKED_ACCESS,
                search_window=search_window,
                checked_dois=checked_dois or failed_dois,
                answer_summary=(
                    "All identified post-review candidate papers failed full-text access; "
                    "the gap cannot be judged from inaccessible sources."
                ),
                provenance=[],
            )

    selected: dict[str, Any] = {}
    if isinstance(resolutions, dict):
        candidate = resolutions.get(problem.problem_id, resolutions)
        if isinstance(candidate, dict):
            selected = candidate
    raw_evidence = selected.get("evidence", [])
    if isinstance(raw_evidence, dict):
        raw_evidence = [raw_evidence]
    verified: list[Provenance] = []
    if isinstance(raw_evidence, list):
        for item in raw_evidence:
            if isinstance(item, dict):
                provenance = _verified_provenance(item, papers_by_doi)
                if provenance is not None and provenance not in verified:
                    verified.append(provenance)

    requested = str(selected.get("status", "")).upper()
    if verified and requested in {"SOLVED", "PARTIALLY_SOLVED"}:
        status = ResolutionStatus(requested)
        default_summary = (
            "Later literature provides a source-verified answer to the review-derived gap."
            if status is ResolutionStatus.SOLVED else
            "Later literature addresses part of the gap; residual scope remains unresolved."
        )
        return GapCheckResult(
            problem_id=problem.problem_id,
            status=status,
            search_window=search_window,
            checked_dois=checked_dois,
            answer_summary=str(selected.get("answer_summary") or selected.get("summary") or default_summary),
            provenance=verified,
        )

    return GapCheckResult(
        problem_id=problem.problem_id,
        status=ResolutionStatus.UNRESOLVED,
        search_window=search_window,
        checked_dois=checked_dois,
        answer_summary=(
            "No satisfactory, provenance-verified answer was found in the inspected "
            "post-review literature."
        ),
        provenance=[],
    )

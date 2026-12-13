"""Two-stage mechanism-directed literature novelty screening.

The ranker is deterministic triage, not a scientific novelty verdict. Top-K full texts must be
source-groundedly compared before a hypothesis can be called unscooped.
"""
from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

from .schemas import NOT_REPORTED, PaperRecord, ScoopAuditSummary
from .search_engine import SearchEngine, normalize_doi, normalize_title

_STOP_WORDS = {
    "the", "and", "for", "with", "from", "that", "this", "these", "those", "into",
    "onto", "using", "used", "via", "based", "between", "under", "over", "after",
    "before", "during", "study", "studies", "paper", "system", "systems", "effect",
    "effects", "mechanism", "mechanisms", "approach", "role", "new", "novel", "toward",
    "towards", "their", "there", "which", "where", "when", "what", "how", "while",
    "than", "then", "can", "could", "may", "might", "will", "would", "was", "were",
    "are", "is", "of", "in", "on", "at", "to", "by", "as", "an", "a", "or",
}
_SYNONYMS = {
    "adsorption": ("sorption", "surface binding", "interfacial binding"),
    "diffusion": ("mass transport", "migration", "transport kinetics"),
    "nucleation": ("precipitation", "crystallization", "phase formation"),
    "charge transfer": ("electron transfer", "redox kinetics", "interfacial electron exchange"),
    "reconstruction": ("surface restructuring", "structural rearrangement", "phase transformation"),
    "degradation": ("aging", "decomposition", "deactivation"),
    "defect": ("vacancy", "point defect", "lattice disorder"),
    "vacancy": ("point defect", "anion deficiency", "lattice defect"),
    "strain": ("lattice distortion", "stress", "mechanical deformation"),
    "solvation": ("solvent coordination", "desolvation", "solvent structure"),
    "passivation": ("interphase formation", "surface film", "protective layer"),
    "catalysis": ("catalytic turnover", "reaction kinetics", "active-site dynamics"),
}


def _tokens(value: Any) -> list[str]:
    return [
        token for token in re.findall(r"[a-z0-9]+", str(value or "").casefold())
        if len(token) > 2 and token not in _STOP_WORDS and not token.isdigit()
    ]


_CORE_GENERIC_TERMS = {
    "research", "paper", "article", "literature", "analysis", "analyses",
    "method", "methods", "result", "results", "model", "models",
    "application", "applications", "potential", "significant", "significantly",
    "investigation", "investigations", "mediated", "mediation", "approach",
    "approaches", "response", "responses", "performance", "property", "properties",
    "process", "processes", "behavior", "behaviour", "using", "based", "related",
    # Cross-disciplinary vocabulary is useful for recall, but not as a strong domain anchor.
    "water", "energy", "ratio", "low", "high", "different", "state", "rate",
    "control", "transfer", "change", "shift", "order", "value", "level", "factor",
    "scale", "time", "single", "double", "dual", "local", "global", "free",
    "surface", "active", "pathway", "pathways", "branch", "window", "limit",
    "spin", "coupling",
    # Broad discipline labels do not establish a specific target system.
    "science", "sciences", "chemistry", "chemical", "material", "materials",
    "physics", "physical", "engineering", "field",
}


def _core_terms(value: Any) -> list[str]:
    """Keep discipline-bearing tokens while dropping generic academic vocabulary."""
    return list(dict.fromkeys(
        token for token in _tokens(value) if token not in _CORE_GENERIC_TERMS
    ))


_BIOMEDICAL_CONTEXT_RE = re.compile(
    r"\b(?:biomed(?:ical)?|biological|biology|health sciences?|public health|biochemistry|immunology|virology|genetics|microbiology|medicine|medical|clinical|patient|"
    r"disease|surgery|surgical|cardiology|cardiovascular|cardiac|heart|cancer|"
    r"tumou?r|oncology|nursing|dentistry|pharmacology|therapeutic|diagnostic)\b",
    re.I,
)
_SOCIAL_SCIENCE_CONTEXT_RE = re.compile(
    r"\b(?:social sciences?|economics?|economic|finance|financial|law|legal|"
    r"sociology|political science|public policy|management|business studies)\b",
    re.I,
)
_OUT_OF_DOMAIN_SUBJECT_RE = re.compile(
    r"\b(?:health sciences?|medicine|social sciences?|economics?|law|nursing|dentistry)\b",
    re.I,
)
_OUT_OF_DOMAIN_JOURNAL_RE = re.compile(
    r"\b(?:surgery|surgical|cardiology|cardiovascular|cardiac|heart|clinical|"
    r"medical|medicine|hospital|economics?|finance|financial|law|legal|"
    r"social sciences?|nursing|dentistry|jmcms)\b",
    re.I,
)


def _is_biomedical_context(field_context: str, target_system: str, claim: str) -> bool:
    """Return True only when the requested topic is clearly biomedical or clinical."""
    combined = " ".join(str(value or "") for value in (field_context, target_system, claim))
    return bool(_BIOMEDICAL_CONTEXT_RE.search(combined))


def _is_social_science_context(field_context: str, target_system: str, claim: str) -> bool:
    """Identify social-science targets so their own journals/subjects are not misfiltered."""
    combined = " ".join(str(value or "") for value in (field_context, target_system, claim))
    return bool(_SOCIAL_SCIENCE_CONTEXT_RE.search(combined))


def _has_misaligned_subject_or_journal(record: PaperRecord) -> bool:
    areas = record.subject_areas
    if isinstance(areas, (list, tuple, set)):
        subject_text = " ".join(str(value) for value in areas)
    else:
        subject_text = str(areas or "")
    journal_text = str(record.journal or "")
    return bool(
        _OUT_OF_DOMAIN_SUBJECT_RE.search(subject_text)
        or _OUT_OF_DOMAIN_JOURNAL_RE.search(journal_text)
    )


def _strong_anchor_overlap(anchors: set[str], candidate_terms: set[str]) -> set[str]:
    """Match exact specialist anchors and close inflections such as catalysis/catalytic."""
    overlap = anchors & candidate_terms
    for anchor in anchors:
        if len(anchor) >= 6:
            stem = anchor[:6]
            overlap.update(
                term for term in candidate_terms
                if len(term) >= 6 and term.startswith(stem)
            )
    return overlap


def _weighted_preprint_terms(claim: str, mechanism: str, target_system: str,
                             field_context: str = "") -> list[str]:
    """Prioritize specialist terms from mechanism/system before generic claim language."""
    weighted: Counter[str] = Counter()
    for value, weight in (
        (mechanism, 4), (target_system, 3), (field_context, 2), (claim, 1),
    ):
        for term in _core_terms(value):
            weighted[term] += weight
    return [term for term, _ in weighted.most_common(5)]


def _record_key(record: PaperRecord) -> str:
    doi = normalize_doi(record.doi)
    return "doi:" + doi if doi else "title:" + normalize_title(record.title)


def _unique_records(records: Iterable[PaperRecord]) -> list[PaperRecord]:
    return SearchEngine._merge_records(list(records))


def _synonym_variants(mechanism: str) -> list[str]:
    lowered = mechanism.casefold()
    variants: list[str] = []
    for phrase, synonyms in _SYNONYMS.items():
        if phrase in lowered:
            variants.extend(synonyms)
    return list(dict.fromkeys(variants))


def build_hypothesis_scoop_queries(
    claim: str, mechanism: str, target_system: str, *, as_of_year: int,
) -> list[str]:
    """Build query families for exact mechanism, analogues, recent preprints, and classic methods."""
    claim, mechanism, target_system = (
        str(claim or "").strip(), str(mechanism or "").strip(), str(target_system or "").strip()
    )
    if not claim or not mechanism or not target_system:
        raise ValueError("claim, mechanism, and target_system must be non-empty")
    if isinstance(as_of_year, bool) or not isinstance(as_of_year, int):
        raise TypeError("as_of_year must be an integer")
    recent_from = as_of_year - 1
    variants = _synonym_variants(mechanism)
    synonym_clause = " OR ".join([f'"{mechanism}"'] + [f'"{item}"' for item in variants[:6]])
    mechanism_terms = " ".join(dict.fromkeys(_tokens(mechanism))) or mechanism
    claim_terms = " ".join(_tokens(claim)[:8]) or claim
    target_terms = " ".join(_tokens(target_system)[:6]) or target_system
    preprint_terms = _weighted_preprint_terms(claim, mechanism, target_system)
    preprint_core = " ".join(f'"{term}"' for term in preprint_terms)
    queries = [
        f'"{mechanism}" "{target_system}"',
        f'({synonym_clause}) ("{target_system}" OR {target_terms})',
        f'({synonym_clause}) ({claim_terms}) "{target_system}"',
        f'({preprint_core}) ({recent_from} OR {as_of_year}) '
        f'(preprint OR arXiv OR ChemRxiv OR "Research Square")',
        f'({mechanism_terms}) "{target_system}" (operando OR "in situ" OR spectroscopy OR kinetics OR '
        f'control OR characterization OR precedent)',
        f'("{claim}" OR {claim_terms}) "{target_system}" prior art',
    ]
    return list(dict.fromkeys(queries))


def rank_nearest_competitors(
    claim: str, mechanism: str, records: list[PaperRecord], *,
    target_system: str = "", field_context: str = "", top_k: int = 10,
) -> list[dict[str, Any]]:
    """Rank only candidates with a specific target-domain anchor and aligned venue/subjects."""
    if top_k < 1:
        raise ValueError("top_k must be >= 1")
    claim_terms = set(_core_terms(claim))
    mechanism_terms = set(_core_terms(mechanism))
    target_terms = set(_core_terms(target_system))
    field_terms = set(_core_terms(field_context))
    strong_anchors = mechanism_terms | target_terms | field_terms
    protected_context = (
        _is_biomedical_context(field_context, target_system, claim)
        or _is_social_science_context(field_context, target_system, claim)
    )
    ranked: list[dict[str, Any]] = []
    seen: set[str] = set()
    for record in _unique_records(records):
        if not isinstance(record, PaperRecord) or record.title == NOT_REPORTED:
            continue
        if not protected_context and _has_misaligned_subject_or_journal(record):
            continue
        key = _record_key(record)
        text = f"{record.title} {record.abstract if record.abstract != NOT_REPORTED else ''}"
        candidate_terms = set(_tokens(text))
        strong_overlap = _strong_anchor_overlap(strong_anchors, candidate_terms)
        # Generic overlap (water/energy/ratio/transfer/etc.) is never sufficient for Top-K.
        if not strong_overlap:
            continue
        mechanism_overlap = sorted(mechanism_terms & candidate_terms)
        claim_overlap = sorted((claim_terms - mechanism_terms) & candidate_terms)
        if key in seen:
            continue
        seen.add(key)
        weighted = 3.0 * len(mechanism_overlap) + len(claim_overlap)
        denominator = max(1.0, 3.0 * len(mechanism_terms) + len(claim_terms - mechanism_terms))
        score = weighted / denominator
        distinctive = [
            term for term, _ in Counter(_tokens(text)).most_common(12)
            if term not in claim_terms and term not in mechanism_terms
        ][:6]
        ranked.append({
            "doi": record.doi, "title": record.title,
            "year": record.year if record.year != NOT_REPORTED else None,
            "source": record.source, "is_preprint": bool(record.is_preprint),
            "fulltext_status": "NOT_ATTEMPTED",
            "overlap_summary": (
                f"weighted_overlap={score:.3f}; strong_anchor_terms={','.join(sorted(strong_overlap))}; "
                f"mechanism_terms={','.join(mechanism_overlap) or 'none'}; "
                f"claim_terms={','.join(claim_overlap) or 'none'}"
            ),
            "key_difference": (
                "Title/abstract distinctive terms: " + ", ".join(distinctive)
                if distinctive else "No clearly distinguishing title/abstract terms were identified."
            ),
            "score": round(score, 6), "_record_key": key,
        })
    ranked.sort(key=lambda row: (row["score"], row["year"] or 0), reverse=True)
    return ranked[:top_k]


def _read_fulltext(record: PaperRecord, paths: dict[str, str | None]) -> str:
    from .extractor import LiteratureExtractor

    kwargs: dict[str, Any] = {}
    if paths.get("pdf"):
        kwargs["pdf_path"] = paths["pdf"]
    if paths.get("xml"):
        kwargs["xml_path"] = paths["xml"]
    if paths.get("html"):
        kwargs["html_path"] = paths["html"]
    if not kwargs:
        raise ValueError("full-text fetch returned no extractable local article path")
    extracted = LiteratureExtractor().extract(normalize_doi(record.doi) or record.title, **kwargs)
    return " ".join(section.text for section in extracted.sections)


def _retrieve_competitor_fulltext(record: PaperRecord, fetcher: Any, output_dir: Path) -> tuple[str, str]:
    """Try public full text only; never consume the shared authenticated VPN quota."""
    from .fetcher import is_valid_pdf

    output_dir.mkdir(parents=True, exist_ok=True)
    doi = normalize_doi(record.doi)
    paths: dict[str, str | None] = {"pdf": None, "xml": None, "html": None}
    if doi:
        result = fetcher.fetch(
            doi, output_dir, paper=record, include_si=False, require_pdf=False, oa_only=True,
        )
        status = str(getattr(result.main_status, "value", result.main_status)).upper()
        paths["pdf"] = getattr(result, "main_pdf_path", None)
        paths["xml"] = getattr(result, "main_xml_path", None)
        paths["html"] = getattr(result, "main_html_path", None)
        if status != "OK":
            return status or "ACCESS_FAILED", ""
    else:
        candidates: list[str] = []
        if isinstance(record.open_access_pdf, str) and record.open_access_pdf.startswith("http"):
            candidates.append(record.open_access_pdf)
        if isinstance(record.urls, list):
            candidates.extend(url for url in record.urls if isinstance(url, str) and "/pdf/" in url)
        for index, url in enumerate(dict.fromkeys(candidates)):
            try:
                response = fetcher.session.get(url, timeout=getattr(fetcher, "timeout", 30))
                body = getattr(response, "content", b"")
                if int(response.status_code) == 200 and is_valid_pdf(body):
                    target = output_dir / f"preprint-{index + 1}.pdf"
                    target.write_bytes(body)
                    paths["pdf"] = str(target)
                    break
            except Exception:
                continue
        if not paths["pdf"]:
            return "DOI_UNAVAILABLE_OR_PUBLIC_FULLTEXT_FAILED", ""
    try:
        return "OK", _read_fulltext(record, paths)
    except Exception:
        return "EXTRACTION_FAILED", ""


def run_scoop_scan(
    *, hypothesis_id: str, claim: str, mechanism: str, target_system: str, as_of_year: int,
    limit_per_query: int = 25, top_k: int = 10, field_context: str = "",
    search_engine: Any | None = None, fulltext_fetcher: Any | None = None,
    output_dir: str | Path = "runs/scoop_fulltext",
) -> ScoopAuditSummary:
    """Run broad metadata recall, Top-K ranking, and full-text retrieval/comparison."""
    if limit_per_query < 1 or top_k < 1:
        raise ValueError("limit_per_query and top_k must be >= 1")
    queries = build_hypothesis_scoop_queries(
        claim, mechanism, target_system, as_of_year=as_of_year,
    )
    engine = search_engine or SearchEngine()
    all_records: list[PaperRecord] = []
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", hypothesis_id).strip("-")[:48] or "hypothesis"
    exclude_biomedical_providers = not _is_biomedical_context(
        field_context, target_system, claim,
    )
    for index, query in enumerate(queries, start=1):
        found = engine.search(
            query, max_results=limit_per_query, run_id=f"scoop-{slug}-{index:02d}",
            include_preprints=True,
            exclude_biomedical_providers=exclude_biomedical_providers,
        )
        if found:
            all_records.extend(found)
    candidates = _unique_records(all_records)
    competitors = rank_nearest_competitors(
        claim, mechanism, candidates, target_system=target_system,
        field_context=field_context, top_k=top_k,
    )
    record_by_key = {_record_key(record): record for record in candidates}
    out_dir = Path(output_dir).expanduser()
    blind_spots: list[str] = []
    claim_terms, mechanism_terms = set(_tokens(claim)), set(_tokens(mechanism))
    for competitor in competitors:
        record = record_by_key.get(competitor["_record_key"])
        if record is None:
            status, full_text = "ACCESS_FAILED", ""
        elif fulltext_fetcher is None:
            status, full_text = "NOT_ATTEMPTED", ""
        else:
            stem = re.sub(r"[^A-Za-z0-9_-]+", "_", str(competitor["doi"] or record.title))[:80]
            status, full_text = _retrieve_competitor_fulltext(record, fulltext_fetcher, out_dir / stem)
        competitor["fulltext_status"] = status
        if status == "OK" and full_text:
            terms = set(_tokens(full_text))
            mechanism_overlap = sorted(mechanism_terms & terms)
            claim_overlap = sorted((claim_terms - mechanism_terms) & terms)
            distinct = [term for term, count in Counter(_tokens(full_text)).most_common(20)
                        if term not in claim_terms and term not in mechanism_terms][:8]
            competitor["overlap_summary"] += (
                f"; fulltext_mechanism_terms={','.join(mechanism_overlap) or 'none'};"
                f" fulltext_claim_terms={','.join(claim_overlap) or 'none'}"
            )
            competitor["key_difference"] = (
                "Full-text terms outside the submitted claim/mechanism (heuristic): "
                + (", ".join(distinct) if distinct else "none identified")
                + ". This lexical differential is not a semantic novelty verdict."
            )
        else:
            doi = normalize_doi(competitor.get("doi"))
            if doi:
                blind_spots.append(doi)
        competitor.pop("_record_key", None)
    preprint_count = sum(1 for record in candidates if record.is_preprint)
    return ScoopAuditSummary(
        hypothesis_id=hypothesis_id, queries_executed=queries,
        total_candidates_screened=len(candidates), preprint_candidates_screened=preprint_count,
        nearest_competitors=competitors, blind_spot_dois=list(dict.fromkeys(blind_spots)),
        coverage_sufficient=len(candidates) >= 30 and len(queries) >= 4,
    )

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
    r"\b(?:health sciences?|medicine|social sciences?|economics?|law|nursing|dentistry|"
    r"mathematics?|applied mathematics|maths|statistics?|statistical|psychology|psychological|"
    r"behavioral|behavioural|food(?: science| engineering)?|agriculture|agricultural|"
    r"jmcms|mechanics of continua|humanities|education|business|management|azerbaijan)\b",
    re.I,
)
_OUT_OF_DOMAIN_JOURNAL_RE = re.compile(
    r"\b(?:surgery|surgical|cardiology|cardiovascular|cardiac|heart|clinical|"
    r"medical|medicine|hospital|economics?|finance|financial|law|legal|"
    r"social sciences?|nursing|dentistry|jmcms|mathematics?|applied mathematics|maths|"
    r"statistics?|psychology|behavioral|behavioural|food(?: science| engineering)?|"
    r"agriculture|mechanics of continua|humanities|education|business|management|azerbaijan)\b",
    re.I,
)
_PURE_MATH_ANCHORS = {
    "spectral", "density", "operator", "matrix", "theorem", "convergence", "bound",
}
_PHYSICAL_CHEMISTRY_TERM_RE = re.compile(
    r"^(?:electron\w*|electrode\w*|dft|aimd|pms|cataly\w*|solvent\w*|"
    r"proton\w*|spin\w*|peroxymonosulfate)$",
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
    """Match specialist anchors; mathematical vocabulary needs a shared chemistry anchor."""
    def matches(anchor: str) -> set[str]:
        found = {anchor} & candidate_terms
        if len(anchor) >= 6:
            stem = anchor[:6]
            found.update(term for term in candidate_terms
                         if len(term) >= 6 and term.startswith(stem))
        return found

    physical_anchors = {
        anchor for anchor in anchors if _PHYSICAL_CHEMISTRY_TERM_RE.fullmatch(anchor)
    }
    has_shared_physical_chemistry = any(matches(anchor) for anchor in physical_anchors)
    overlap: set[str] = set()
    for anchor in anchors:
        if anchor in _PURE_MATH_ANCHORS and not has_shared_physical_chemistry:
            continue
        overlap.update(matches(anchor))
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
            "abstract": record.abstract if record.abstract != NOT_REPORTED else "",
            "journal": record.journal if record.journal != NOT_REPORTED else "",
            "subject_areas": (
                list(record.subject_areas) if isinstance(record.subject_areas, (list, tuple, set))
                else record.subject_areas if record.subject_areas != NOT_REPORTED else []
            ),
            "year": record.year if record.year != NOT_REPORTED else None,
            "source": record.source, "is_preprint": bool(record.is_preprint),
            "target_system": target_system, "mechanism": mechanism,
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


def _retrieve_competitor_fulltext(
    record: PaperRecord, fetcher: Any, output_dir: Path, *, cdp_html: bool = False,
) -> tuple[str, str]:
    """Retrieve OA/WebVPN HTML through requests and isolated headless rendering only."""
    from .fetcher import is_valid_pdf

    output_dir.mkdir(parents=True, exist_ok=True)
    doi = normalize_doi(record.doi)
    paths: dict[str, str | None] = {"pdf": None, "xml": None, "html": None}
    if doi:
        fetch_options: dict[str, Any] = {
            "paper": record,
            "include_si": False,
            "require_pdf": False,
            "allow_vpn_pdf": False,
            "oa_only": False,
        }
        # Legacy cdp_html is accepted as a no-op; this workflow never attaches to Edge.
        result = fetcher.fetch(doi, output_dir, **fetch_options)
        try:
            fetcher._last_fulltext_method = getattr(result, "method_used", None)
        except Exception:
            pass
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
    output_dir: str | Path = "runs/scoop_fulltext", cdp_html: bool = False,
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
            status, full_text = _retrieve_competitor_fulltext(
                record, fulltext_fetcher, out_dir / stem, cdp_html=cdp_html,
            )
        competitor["fulltext_status"] = status
        competitor["fulltext_read"] = bool(status == "OK" and full_text.strip())
        if record is not None:
            competitor["venue_tier"] = record.venue_tier
            competitor["publisher"] = record.publisher
            competitor["cited_by_count"] = record.cited_by_count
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
    fulltext_read_count = sum(1 for row in competitors if row.get("fulltext_read") is True)
    high_impact_count = sum(
        1 for record in candidates
        if record.venue_tier in {"TIER1_FLAGSHIP", "TIER2_HIGH_IMPACT"}
    )
    readable_coverage = not competitors or fulltext_read_count / len(competitors) >= 0.80
    return ScoopAuditSummary(
        hypothesis_id=hypothesis_id, queries_executed=queries,
        total_candidates_screened=len(candidates), preprint_candidates_screened=preprint_count,
        nearest_competitors=competitors, blind_spot_dois=list(dict.fromkeys(blind_spots)),
        coverage_sufficient=(len(candidates) >= 30 and len(queries) >= 4
                             and readable_coverage and not blind_spots),
        target_system=target_system, mechanism=mechanism,
        fulltext_read_count=fulltext_read_count,
        high_impact_candidates_count=high_impact_count,
    )


def _triage_is_safe(
    competitor: dict[str, Any], *, category: str, target_system: str,
    mechanism: str, as_of_year: int,
) -> bool:
    """Fail closed when metadata suggests the target system or a recent direct competitor."""
    title_abstract = " ".join(
        str(competitor.get(key) or "") for key in ("title", "abstract")
    )
    candidate_terms = set(_tokens(title_abstract))
    target_terms = set(_core_terms(target_system))
    system_overlap = target_terms & candidate_terms
    same_system = bool(
        target_system and normalize_title(target_system) in normalize_title(title_abstract)
    ) or len(system_overlap) >= (2 if len(target_terms) > 1 else 1)
    mechanism_overlap = set(_core_terms(mechanism)) & candidate_terms
    try:
        raw_year = competitor.get("year")
        year = int(raw_year) if raw_year is not None and not isinstance(raw_year, bool) else None
    except (TypeError, ValueError):
        year = None

    if competitor.get("same_system") is True or competitor.get("direct_competitor") is True:
        return False
    if same_system:
        return False
    if year is not None and year >= as_of_year - 4 and mechanism_overlap:
        return False

    if category == "off_domain":
        record = PaperRecord(
            doi=str(competitor.get("doi") or ""),
            journal=str(competitor.get("journal") or NOT_REPORTED),
            subject_areas=competitor.get("subject_areas") or NOT_REPORTED,
        )
        return _has_misaligned_subject_or_journal(record)

    if category == "background_theory":
        if year is None or year > as_of_year - 5:
            return False
        background_cues = re.compile(
            r"(?<![a-z])(?:theory|theoretical|method|methodology|framework|formalism|"
            r"mathematical|operator|matrix|spectral|density|theorem|algorithm|"
            r"convergence|numerical scheme)(?![a-z])",
            re.I,
        )
        return bool(background_cues.search(title_abstract))
    return False


def resolve_blindspots(
    audit: dict[str, Any], *, fulltext_fetcher: Any | None = None,
    cdp_html: bool = False, triage_records: list[dict[str, Any]] | None = None,
    output_dir: str | Path = "runs/blindspot_resolution", as_of_year: int,
) -> dict[str, Any]:
    """Resolve blind spots by requests/headless HTML retrieval or conservative triage.

    When a fetcher is supplied, unread DOIs are always attempted using OA and WebVPN HTML;
    this path never opens or attaches to a user-visible browser.
    Human triage never overrides same-system evidence.
    """
    if not isinstance(audit, dict):
        raise TypeError("scoop audit must be a JSON object")
    if isinstance(as_of_year, bool) or not isinstance(as_of_year, int):
        raise TypeError("as_of_year must be an integer")
    blind_spots = audit.get("blind_spot_dois")
    if not isinstance(blind_spots, list) or not all(
        isinstance(doi, str) and doi.strip() for doi in blind_spots
    ):
        raise ValueError("scoop audit blind_spot_dois must be a list of DOI strings")
    competitors = audit.get("nearest_competitors", [])
    if not isinstance(competitors, list) or not all(isinstance(row, dict) for row in competitors):
        raise ValueError("scoop audit nearest_competitors must be a list of objects")

    competitor_by_doi = {
        normalize_doi(str(row.get("doi") or "")): row
        for row in competitors if normalize_doi(str(row.get("doi") or ""))
    }
    remaining = list(dict.fromkeys(normalize_doi(doi) for doi in blind_spots if normalize_doi(doi)))
    resolved_by_fulltext: list[str] = []
    resolved_by_headless_html: list[str] = []
    out_dir = Path(output_dir).expanduser()
    if fulltext_fetcher is not None:
        for doi in list(remaining):
            competitor = competitor_by_doi.get(doi)
            if competitor is None:
                continue
            record = PaperRecord(
                doi=doi,
                title=str(competitor.get("title") or NOT_REPORTED),
                abstract=str(competitor.get("abstract") or NOT_REPORTED),
                journal=str(competitor.get("journal") or NOT_REPORTED),
                subject_areas=competitor.get("subject_areas") or NOT_REPORTED,
                year=competitor.get("year") if competitor.get("year") is not None else NOT_REPORTED,
                source=str(competitor.get("source") or NOT_REPORTED),
                urls=competitor.get("urls") or NOT_REPORTED,
                open_access_pdf=str(competitor.get("open_access_pdf") or NOT_REPORTED),
            )
            status, full_text = _retrieve_competitor_fulltext(
                record, fulltext_fetcher,
                out_dir / re.sub(r"[^A-Za-z0-9_-]+", "_", doi)[:80],
            )
            competitor["fulltext_status"] = status
            competitor["fulltext_read"] = bool(status == "OK" and full_text.strip())
            fetch_method = getattr(fulltext_fetcher, "_last_fulltext_method", None)
            if fetch_method:
                competitor["fulltext_method"] = str(fetch_method)
            if status == "OK" and full_text.strip():
                remaining.remove(doi)
                resolved_by_fulltext.append(doi)
                if fetch_method == "Tier2_Headless_HTML":
                    resolved_by_headless_html.append(doi)

    existing_triaged = audit.get("triaged_non_competing", [])
    if not isinstance(existing_triaged, list) or not all(isinstance(row, dict) for row in existing_triaged):
        raise ValueError("triaged_non_competing must be a list of objects")
    triaged_dois = {
        normalize_doi(str(row.get("doi") or "")) for row in existing_triaged
        if normalize_doi(str(row.get("doi") or ""))
    }
    target_system = str(audit.get("target_system") or "")
    mechanism = str(audit.get("mechanism") or "")
    moved: list[dict[str, Any]] = []
    for item in triage_records or []:
        if not isinstance(item, dict):
            raise ValueError("each triage record must be a JSON object")
        doi = normalize_doi(str(item.get("doi") or ""))
        category = str(item.get("category") or "").strip()
        reason = str(item.get("reason") or "").strip()
        if not doi or category not in {"off_domain", "background_theory"} or not reason:
            raise ValueError(
                "each triage record requires doi, category=off_domain|background_theory, and non-empty reason"
            )
        if doi not in remaining or doi in triaged_dois:
            continue
        competitor = competitor_by_doi.get(doi)
        if competitor is None or not _triage_is_safe(
            competitor, category=category, target_system=target_system,
            mechanism=mechanism, as_of_year=as_of_year,
        ):
            continue
        raw_year = competitor.get("year")
        try:
            year = int(raw_year) if raw_year is not None else None
        except (TypeError, ValueError):
            year = None
        row = {"doi": doi, "year": year, "category": category, "reason": reason}
        existing_triaged.append(row)
        triaged_dois.add(doi)
        remaining.remove(doi)
        moved.append(row)

    # A .s001-style SI DOI follows its parent only when the parent is already
    # explicitly confirmed non-competing in the audit's triage record.
    for doi in list(remaining):
        match = re.match(r"^(?P<parent>.+)\.s\d{3,}$", doi, re.I)
        parent_doi = normalize_doi(match.group("parent")) if match else ""
        if not parent_doi or parent_doi not in triaged_dois:
            continue
        row = {
            "doi": doi,
            "parent_doi": parent_doi,
            "year": None,
            "category": "si_of_non_competing_parent",
            "reason": (
                "Supporting-information DOI grouped with its parent, which was already "
                "confirmed non-competing after full-text review."
            ),
        }
        existing_triaged.append(row)
        triaged_dois.add(doi)
        remaining.remove(doi)
        moved.append(row)
    audit["blind_spot_dois"] = remaining
    audit["triaged_non_competing"] = existing_triaged
    audit["fulltext_read_count"] = sum(
        1 for row in competitors
        if row.get("fulltext_read") is True or (
            "fulltext_read" not in row and row.get("fulltext_status") == "OK"
        )
    )
    audit["coverage_sufficient"] = bool(
        int(audit.get("total_candidates_screened", 0)) >= 30
        and len(audit.get("queries_executed", [])) >= 4
        and (not competitors or audit["fulltext_read_count"] / len(competitors) >= 0.80)
        and not remaining
    )
    audit["fulltext_resolved_dois"] = list(dict.fromkeys(
        [*audit.get("fulltext_resolved_dois", []), *resolved_by_fulltext]
    ))
    audit["headless_html_resolved_dois"] = list(dict.fromkeys(
        [*audit.get("headless_html_resolved_dois", []), *resolved_by_headless_html]
    ))
    # Keep a backwards-compatible field; CDP is no longer invoked.
    audit.setdefault("cdp_html_resolved_dois", [])
    audit["triage_added_count"] = len(moved)
    return audit

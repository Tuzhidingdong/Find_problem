"""Extract review-derived open research problems with verbatim provenance."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Iterable

from .schemas import ExtractedPaper, OpenProblem, Provenance

_PREFERRED_SECTION_RE = re.compile(
    r"(?:^|\b)(outlook|challenges?|future\s+perspectives?|conclusions?|limitations?)(?:\b|$)",
    re.I,
)
_SIGNAL_RE = re.compile(
    r"\b(?:"
    r"remains?\s+(?:a\s+)?(?:major\s+|significant\s+)?challenge|"
    r"open\s+(?:question|problem|issue)|poorly\s+understood|bottleneck|"
    r"lack\s+of\s+consensus|future\s+work\s+should|unresolved|still\s+lacks?|"
    r"remains?\s+unclear|remains?\s+unknown|limited\s+understanding|"
    r"not\s+yet\s+understood|remains?\s+unexplored|"
    r"controversial|debated|elusive|ambiguity|ambiguous|discrepancy|contradictory|"
    r"difficult\s+to\s+distinguish|hinders?|critical\s+barrier|key\s+challenge|"
    r"urgent\s+need|far\s+from\s+clear|remains?\s+elusive|still\s+debated"
    r")\b",
    re.I,
)
_BOILERPLATE_RE = re.compile(
    r"(?:this\s+review\s+(?:aims|attempts|provides|summarizes)|"
    r"we\s+(?:hope|believe)\s+that|it\s+is\s+(?:our\s+)?hope\s+that|"
    r"we\s+would\s+like\s+to\s+thank|more\s+research\s+is\s+needed\s+in\s+general|"
    r"further\s+studies\s+are\s+needed\s+to\s+advance\s+the\s+field)",
    re.I,
)
_GENERIC_FUTURE_RE = re.compile(
    r"^\s*(?:future\s+work|future\s+research|further\s+studies)\s+should\s+"
    r"(?:continue|focus\s+on\s+this\s+topic|explore\s+this\s+area)\b",
    re.I,
)


def _sentences(text: str) -> list[str]:
    """Split while retaining each sentence's original wording and punctuation."""
    return [part.strip() for part in re.split(r"(?<=[.!?])\s+|\n+", text) if part.strip()]


def _is_substantive_open_problem(sentence: str) -> bool:
    if not _SIGNAL_RE.search(sentence):
        return False
    if _BOILERPLATE_RE.search(sentence) or _GENERIC_FUTURE_RE.search(sentence):
        return False
    words = re.findall(r"[A-Za-z0-9][A-Za-z0-9'-]*", sentence)
    return len(words) >= 8


def _iter_sources(paper: ExtractedPaper) -> Iterable[tuple[str, str, Provenance]]:
    sections = list(enumerate(paper.sections))
    preferred = [item for item in sections if _PREFERRED_SECTION_RE.search(item[1].title or "")]
    remaining = [item for item in sections if item not in preferred]
    for _index, section in preferred:
        yield section.title or "NOT_REPORTED", section.text, section.provenance
    # Explicit extractor limitations are co-prioritized with outlook/challenge sections.
    for item in paper.stated_limitations:
        yield item.provenance.section or "Limitations", item.text, item.provenance
    for _index, section in remaining:
        yield section.title or "NOT_REPORTED", section.text, section.provenance


def extract_open_problems_from_review(
    paper: ExtractedPaper, *, review_year: int
) -> list[OpenProblem]:
    """Mine concrete open problems, prioritizing outlook/challenge sections and limitations."""
    if isinstance(review_year, bool) or not isinstance(review_year, int):
        raise TypeError("review_year must be an integer")
    problems: list[OpenProblem] = []
    seen: set[tuple[str, str]] = set()
    for section_name, source_text, provenance in _iter_sources(paper):
        if not isinstance(source_text, str) or not source_text.strip():
            continue
        # A source from another DOI cannot be used as evidence for this review.
        if provenance.doi != paper.doi:
            continue
        for sentence in _sentences(source_text):
            if not _is_substantive_open_problem(sentence):
                continue
            normalized = re.sub(r"\W+", " ", sentence).casefold().strip()
            key = (provenance.doi.casefold(), normalized)
            if key in seen:
                continue
            seen.add(key)
            digest = hashlib.sha1(
                (provenance.doi + "\0" + section_name + "\0" + sentence).encode("utf-8")
            ).hexdigest()[:12]
            problems.append(OpenProblem(
                problem_id=f"OP-{digest}",
                statement=sentence,
                field_context=section_name,
                review_doi=paper.doi,
                review_year=review_year,
                provenance=provenance,
                source_excerpt=sentence,
            ))
    return problems


def build_review_mining_llm_prompt(paper: ExtractedPaper) -> str:
    """Build a constrained second-pass prompt that only permits exact local quotations."""
    spans = []
    for index, section in enumerate(paper.sections):
        spans.append({
            "span_id": f"section-{index}",
            "section": section.title,
            "provenance": section.provenance.to_dict(),
            "text": section.text,
        })
    for index, limitation in enumerate(paper.stated_limitations):
        spans.append({
            "span_id": f"limitation-{index}",
            "section": limitation.provenance.section,
            "provenance": limitation.provenance.to_dict(),
            "text": limitation.text,
        })
    return (
        "Extract concrete unresolved scientific or industry problems from ONE locally extracted "
        "review. Do not use prior knowledge, web search, or facts absent from supplied spans.\n\n"
        "Ignore courtesy language and generic calls for more research. Keep each candidate narrow, "
        "specific, and grounded in an explicit limitation, bottleneck, disagreement, or unknown.\n\n"
        "HARD QUOTATION / PROVENANCE RULES:\n"
        "1. Every candidate MUST include source_excerpt copied verbatim as one contiguous substring "
        "of exactly one supplied local span; preserve original wording and punctuation.\n"
        "2. Never synthesize, paraphrase, repair, translate, or combine quotations. Omit a candidate "
        "if no exact local span supports it.\n"
        "3. Copy provenance.doi, provenance.section, and provenance.figure_table unchanged from "
        "that same span. Never guess missing fields.\n"
        "4. The concise statement may normalize the problem, but source_excerpt is immutable.\n"
        "5. Return JSON only, as an array of objects with keys statement, field_context, source_excerpt, "
        "span_id, provenance. Return [] when nothing qualifies.\n\n"
        "LOCAL SOURCE SPANS (JSON):\n"
        + json.dumps({"doi": paper.doi, "spans": spans}, ensure_ascii=False, indent=2)
    )

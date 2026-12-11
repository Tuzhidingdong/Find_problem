"""Deterministic anomaly and quantitative-evidence mining for ExtractedPaper records."""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable, Mapping

from find_problem.schemas import ExtractedPaper, Provenance

ANOMALY_TERMS = (
    "remains unclear", "remain unclear", "unexpected", "contrary to", "paradox",
    "deviation", "deviates from", "anomalous", "threshold", "discontinuity",
    "contradicts", "cannot be explained by", "hysteresis", "inversion",
)
_ANOMALY_RE = re.compile(
    r"\b(?:remains?\s+unclear|unexpected(?:ly)?|contrary\s+to|paradox(?:ical)?|"
    r"deviation|deviat(?:e|es|ed|ing)\s+from|anomalous|thresholds?|discontinuity|"
    r"contradicts?|cannot\s+be\s+explained\s+by|hysteresis|inversion)\b", re.I,
)
_STATISTICAL_DEVIATION_PREFIX_RE = re.compile(r"\b(?:relative\s+)?standard\s+$", re.I)
_ERROR_BAR_CAPTION_RE = re.compile(r"\berror\s*bars?\s+(?:represent|show|indicate)\b", re.I)
_UNEXPECTED_DEVIATION_RE = re.compile(r"\b(?:unexpected\s+)?deviation\s+from\b", re.I)


def _is_statistical_deviation_match(sentence: str, match: re.Match[str]) -> bool:
    """Ignore generic deviation hits when they describe standard-deviation captions."""
    if match.group(0).lower() != "deviation":
        return False
    if _STATISTICAL_DEVIATION_PREFIX_RE.search(sentence[:match.start()]):
        return True
    return bool(
        _ERROR_BAR_CAPTION_RE.search(sentence)
        and not _UNEXPECTED_DEVIATION_RE.search(sentence)
    )
_NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_VALUE_RE = re.compile(
    rf"(?P<value>{_NUMBER})(?:\s*(?:±|\+/-)\s*(?P<error>{_NUMBER}))?\s*"
    r"(?P<unit>mV|V|mmol\s*/\s*L|mol\s*/\s*L|μM|uM|mM|M|°C|K|%|"
    r"s\s*\^?\s*-?1|h\s*\^?\s*-?1|min\s*\^?\s*-?1|eV|kJ\s*/\s*mol|"
    r"J\s*/\s*mol|A\s*/\s*cm2|mA\s*/\s*cm2|mg\s*/\s*L|g\s*/\s*L)?", re.I,
)
_METRICS = {
    "potential": re.compile(r"\b(potential|overpotential|voltage|electrode potential)\b", re.I),
    "rate": re.compile(r"\b(rate|turnover frequency|production rate|current density)\b", re.I),
    "concentration": re.compile(r"\b(concentration|molarity|loading|substrate content)\b", re.I),
    "temperature": re.compile(r"\b(temperature|thermal|heated to)\b", re.I),
    "efficiency": re.compile(r"\b(efficiency|selectivity|yield|conversion)\b", re.I),
    "barrier": re.compile(r"\b(barrier|activation energy|free energy|energy barrier)\b", re.I),
}
_DIRECTION = {
    "increase": re.compile(r"\b(increas\w*|higher|enhanc\w*|promot\w*|improv\w*)\b", re.I),
    "decrease": re.compile(r"\b(decreas\w*|drop\w*|lower|reduc\w*|suppress\w*|inhibit\w*)\b", re.I),
}


@dataclass(frozen=True)
class AnomalyRecord:
    doi: str
    sentence: str
    matched_terms: tuple[str, ...]
    anomaly_type: str
    provenance: Provenance

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "provenance": self.provenance.to_dict()}


@dataclass(frozen=True)
class QuantitativeBenchmark:
    doi: str
    metric: str
    value: float
    unit: str
    quote: str
    provenance: Provenance
    system: str = ""
    uncertainty: float | None = None
    direction: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "provenance": self.provenance.to_dict()}


@dataclass(frozen=True)
class CrossPaperContradiction:
    system: str
    metric: str
    contradiction_type: str
    summary: str
    benchmarks: tuple[QuantitativeBenchmark, QuantitativeBenchmark]

    def to_dict(self) -> dict[str, Any]:
        return {
            "system": self.system, "metric": self.metric,
            "contradiction_type": self.contradiction_type, "summary": self.summary,
            "benchmarks": [item.to_dict() for item in self.benchmarks],
        }


@dataclass
class AnomalyMiningResult:
    anomalies: list[AnomalyRecord] = field(default_factory=list)
    benchmarks: list[QuantitativeBenchmark] = field(default_factory=list)
    contradictions: list[CrossPaperContradiction] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "anomalies": [x.to_dict() for x in self.anomalies],
            "benchmarks": [x.to_dict() for x in self.benchmarks],
            "contradictions": [x.to_dict() for x in self.contradictions],
        }


def _get(obj: Any, *names: str, default: Any = None) -> Any:
    for name in names:
        if isinstance(obj, Mapping) and name in obj:
            return obj[name]
        if hasattr(obj, name):
            return getattr(obj, name)
    return default


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        keys = ("caption", "title", "heading", "text", "content", "body", "value", "description", "rows", "cells")
        pieces = [_text(value[k]) for k in keys if k in value]
        return "\n".join(x for x in pieces if x) or "\n".join(_text(x) for x in value.values())
    if isinstance(value, (list, tuple, set)):
        return "\n".join(x for x in (_text(v) for v in value) if x)
    for key in ("text", "content", "caption", "body", "value"):
        nested = getattr(value, key, None)
        if nested is not None:
            return _text(nested)
    return str(value)


def _prov(obj: Any, fallback_doi: str = "") -> Provenance:
    p = _get(obj, "provenance", default=obj)
    doi = str(_get(p, "doi", default=fallback_doi) or fallback_doi)
    section = str(_get(p, "section", default="NOT_REPORTED") or "NOT_REPORTED")
    figure_table = str(_get(p, "figure_table", default="NOT_REPORTED") or "NOT_REPORTED")
    return Provenance(doi=doi, section=section, figure_table=figure_table)


def _location(p: Provenance, fallback: str = "Main Text") -> str:
    joined = f"{p.section} {p.figure_table}".lower()
    if "abstract" in joined:
        return "Abstract-only"
    if re.search(r"\b(supplement|supporting information|\bsi\b)\b", joined):
        return "SI"
    if re.search(r"\b(table|tab\.)\s*[\w.-]*", p.figure_table, re.I):
        return "Table"
    if re.search(r"\b(fig(?:ure)?\.?)\s*[\w.-]*", p.figure_table, re.I):
        return "Fig."
    return fallback


def _split_sentences(text: str) -> list[str]:
    protected = re.sub(r"\b(Fig|Figs|Eq|Eqs|Ref|Refs|Dr|Prof|et al)\.", r"\1<PERIOD>", text, flags=re.I)
    return [x.strip().replace("<PERIOD>", ".") for x in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9(])", protected) if x.strip()]


def _paper_sources(paper: Any) -> list[tuple[str, str, str, str, Provenance]]:
    """Return (location, section title, text, source label, provenance) tuples."""
    doi = str(_get(paper, "doi", default="") or "")
    out: list[tuple[str, str, str, str, Provenance]] = []
    for sec in (_get(paper, "sections", default=[]) or []):
        p = _prov(sec, doi)
        title = str(_get(sec, "title", default=p.section) or p.section)
        out.append((_location(p), title, _text(_get(sec, "text", default=sec)), title, p))
    for ft in (_get(paper, "figures_tables", default=[]) or []):
        p = _prov(ft, doi)
        kind = str(_get(ft, "kind", default="") or "").lower()
        loc = _location(p, "Table" if "table" in kind else "Fig." if "fig" in kind else "Main Text")
        label = str(_get(ft, "label", default=kind) or kind)
        caption = _text(_get(ft, "caption", default=ft))
        out.append((loc, label, caption, label, p))
    for claim in (_get(paper, "quantitative_claims", default=[]) or []):
        p = _prov(claim, doi)
        value = _get(claim, "value", default="")
        unit = _get(claim, "unit", default="")
        quote = str(_get(claim, "claim", "text", default="") or "")
        out.append((_location(p), str(_get(claim, "claim", default="Quantitative Claim")), f"{quote} {value} {unit}".strip(), "Quantitative Claim", p))
    for limitation in (_get(paper, "stated_limitations", default=[]) or []):
        p = _prov(limitation, doi)
        out.append((_location(p), "Stated Limitation", _text(_get(limitation, "text", default=limitation)), "Stated Limitation", p))
    return out


def _classify_anomaly(terms: Iterable[str]) -> str:
    terms = {x.lower() for x in terms}
    for special in ("hysteresis", "inversion", "paradox"):
        if any(special in x for x in terms):
            return special
    if "contrary to" in terms:
        return "contradictory_observation"
    return "unexplained_observation"


def extract_anomalies_from_paper(paper: ExtractedPaper | Mapping[str, Any] | Any) -> list[AnomalyRecord]:
    records: list[AnomalyRecord] = []
    doi = str(_get(paper, "doi", default="") or "")
    for location, section, text, _, provenance in _paper_sources(paper):
        for sentence in _split_sentences(text):
            matched = tuple(dict.fromkeys(
                m.group(0).lower()
                for m in _ANOMALY_RE.finditer(sentence)
                if not _is_statistical_deviation_match(sentence, m)
            ))
            if matched:
                records.append(AnomalyRecord(doi, sentence, matched, _classify_anomaly(matched), provenance))
    return records


def build_llm_extraction_prompt(paper: ExtractedPaper | Mapping[str, Any] | Any) -> str:
    """Build a constrained second-pass prompt; the model must quote corpus spans."""
    doi = str(_get(paper, "doi", default="") or "")
    spans = [
        {"location": loc, "section": section, "text": text,
         "provenance": prov.to_dict()}
        for loc, section, text, _, prov in _paper_sources(paper)
    ]
    return (
        "Extract only explicit anomalies and reported quantitative benchmarks. Do not infer mechanisms, "
        "repair missing values, or invent citations. Each item must quote a verbatim source span and "
        "retain the exact DOI and provenance coordinates. Mark location as Abstract-only, Main Text, "
        "SI, Table, or Fig. Return JSON with anomalies and benchmarks.\n"
        f"DOI: {doi}\nSOURCE_SPANS: {json.dumps(spans, ensure_ascii=False)}"
    )


def _metric_for(text: str, unit: str = "") -> str | None:
    for name, pattern in _METRICS.items():
        if pattern.search(text):
            return name
    ul = unit.lower()
    if ul in {"v", "mv"}:
        return "potential"
    if ul in {"k", "°c"}:
        return "temperature"
    if ul == "%":
        return "efficiency"
    if "mol" in ul or ul in {"m", "mm", "um", "μm"}:
        return "concentration"
    if "/" in ul or ul.startswith("s") or ul.startswith("h"):
        return "rate"
    if "ev" in ul or "j/mol" in ul:
        return "barrier"
    return None


def _system_for(text: str) -> str:
    patterns = (
        r"\b(?:in|for|on|using|within)\s+(?:the\s+)?([A-Z][A-Za-z0-9()₀-₉+./-]*(?:\s+[A-Z][A-Za-z0-9()₀-₉+./-]*){0,3})",
        r"\b([A-Z][A-Za-z0-9()₀-₉+./-]*(?:\s+[A-Z][A-Za-z0-9()₀-₉+./-]*){0,2})\s+(?:catalyst|electrode|system|membrane|electrolyte)\b",
    )
    for pattern in patterns:
        m = re.search(pattern, text)
        if m:
            candidate = re.sub(r"\s+", " ", m.group(1)).strip(" ,.;:")
            if candidate.lower() not in {"this", "these", "our", "their", "the"}:
                return candidate
    leading = re.match(
        r"\s*([A-Z][A-Za-z0-9()₀-₉+./-]{1,})\s+(?:potential|overpotential|rate|efficiency|selectivity|yield)\b",
        text,
    )
    if leading and leading.group(1).lower() not in {"the", "this", "these", "our", "their"}:
        return leading.group(1)
    return ""


def _direction(text: str) -> str | None:
    found = [name for name, pattern in _DIRECTION.items() if pattern.search(text)]
    return found[0] if len(found) == 1 else None


def extract_quantitative_benchmarks_from_paper(paper: ExtractedPaper | Mapping[str, Any] | Any) -> list[QuantitativeBenchmark]:
    out: list[QuantitativeBenchmark] = []
    doi = str(_get(paper, "doi", default="") or "")
    # Prefer typed QuantitativeClaim entries: their values and units are already parsed.
    for claim in (_get(paper, "quantitative_claims", default=[]) or []):
        p = _prov(claim, doi)
        raw_value = _get(claim, "value", default=None)
        try:
            value = float(raw_value)
        except (TypeError, ValueError):
            continue
        unit = str(_get(claim, "unit", default="") or "")
        quote = str(_get(claim, "claim", "text", default="") or "").strip()
        metric = _metric_for(quote, unit)
        if metric:
            out.append(QuantitativeBenchmark(doi, metric, value, unit, quote or f"{value:g} {unit}", p,
                                               _system_for(quote), None, _direction(quote)))
    # Scan figure/table captions and prose for numeric records with explicit metric context.
    for location, _, text, source_kind, p in _paper_sources(paper):
        if source_kind == "Quantitative Claim":
            continue
        if location == "Table":
            # Tables often store units and metrics in headers, with bare values in cells.
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            if len(lines) >= 2:
                def split_cells(line: str) -> list[str]:
                    return [cell.strip() for cell in re.split(r"\s*\|\s*|\t+", line.strip().strip("|"))]
                headers = split_cells(lines[0])
                specs: list[tuple[str | None, str]] = []
                for header in headers:
                    unit_match = re.search(r"\(([^)]+)\)|/\s*([A-Za-zμ°%]+(?:\s*/\s*[A-Za-z]+)?)", header)
                    unit = (unit_match.group(1) or unit_match.group(2)).strip() if unit_match else ""
                    specs.append((_metric_for(header, unit), unit))
                table_added = False
                for line in lines[1:]:
                    cells = split_cells(line)
                    for index, cell in enumerate(cells):
                        if index >= len(specs):
                            continue
                        metric, unit = specs[index]
                        number = re.search(_NUMBER, cell)
                        if not metric or not unit or not number:
                            continue
                        value = float(number.group(0))
                        quote = f"{lines[0]} | {line}"
                        out.append(QuantitativeBenchmark(doi, metric, value, unit, quote, p,
                                                           _system_for(line), None, _direction(f"{headers[index]} {cell}")))
                        table_added = True
                if table_added:
                    continue
        for match in _VALUE_RE.finditer(text):
            value_raw, error_raw = match.group("value"), match.group("error")
            unit = (match.group("unit") or "").strip()
            left, right = max(0, match.start() - 90), min(len(text), match.end() + 90)
            quote = text[left:right].strip()
            metric = _metric_for(quote, unit)
            if not metric or not unit:
                continue
            try:
                value = float(value_raw)
                uncertainty = float(error_raw) if error_raw else None
            except ValueError:
                continue
            out.append(QuantitativeBenchmark(doi, metric, value, unit, quote, p,
                                               _system_for(quote), uncertainty, _direction(quote)))
    # Stable de-duplication: same paper, metric, value, unit, and provenance.
    unique: dict[tuple[Any, ...], QuantitativeBenchmark] = {}
    for item in out:
        key = (item.doi, item.metric, item.value, item.unit.lower(), item.provenance.section,
               item.provenance.figure_table, item.system, item.quote)
        unique.setdefault(key, item)
    return list(unique.values())


def detect_cross_paper_contradictions(
    benchmarks: Iterable[QuantitativeBenchmark], *, magnitude_ratio: float = 100.0,
) -> list[CrossPaperContradiction]:
    """Flag opposite directions or large same-unit discrepancies for matching systems/metrics."""
    grouped: dict[tuple[str, str], list[QuantitativeBenchmark]] = {}
    for item in benchmarks:
        system = re.sub(r"[^a-z0-9]+", " ", item.system.lower()).strip()
        if system:
            grouped.setdefault((system, item.metric), []).append(item)
    results: list[CrossPaperContradiction] = []
    for (system, metric), items in grouped.items():
        for i, left in enumerate(items):
            for right in items[i + 1:]:
                if left.doi.lower() == right.doi.lower():
                    continue
                kind = ""
                summary = ""
                if left.direction and right.direction and left.direction != right.direction:
                    kind = "opposite_trends"
                    summary = f"Conflicting {metric} trends for {system}: {left.direction} vs {right.direction}."
                elif left.unit.lower() == right.unit.lower() and left.value and right.value:
                    ratio = max(abs(left.value), abs(right.value)) / min(abs(left.value), abs(right.value))
                    if ratio >= magnitude_ratio:
                        kind = "orders_of_magnitude"
                        summary = f"Reported {metric} values for {system} differ by {ratio:.3g}× in the same unit."
                if kind:
                    results.append(CrossPaperContradiction(system, metric, kind, summary, (left, right)))
    return results


def mine_anomalies(papers: Iterable[ExtractedPaper | Mapping[str, Any] | Any]) -> AnomalyMiningResult:
    anomalies: list[AnomalyRecord] = []
    benchmarks: list[QuantitativeBenchmark] = []
    for paper in papers:
        anomalies.extend(extract_anomalies_from_paper(paper))
        benchmarks.extend(extract_quantitative_benchmarks_from_paper(paper))
    return AnomalyMiningResult(anomalies, benchmarks, detect_cross_paper_contradictions(benchmarks))


# Short aliases for orchestration callers.
extract_anomalies = extract_anomalies_from_paper
extract_quantitative_benchmarks = extract_quantitative_benchmarks_from_paper
mine_paper_corpus = mine_anomalies

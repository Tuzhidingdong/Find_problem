"""Lightweight, JSON-serializable interchange contracts for pipeline stages."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from enum import Enum
from typing import Any


NOT_REPORTED = "NOT_REPORTED"
ACCESS_FAILED = "ACCESS_FAILED"


class MainFetchStatus(str, Enum):
    """Retrieval status for the main article."""

    OK = "OK"
    ACCESS_FAILED = "ACCESS_FAILED"
    AUTH_EXPIRED = "AUTH_EXPIRED"


class SIFetchStatus(str, Enum):
    """Retrieval status for supplementary information."""

    OK = "OK"
    ACCESS_FAILED = "ACCESS_FAILED"
    NOT_FOUND = "NOT_FOUND"


class FalsificationVerdict(str, Enum):
    """Adversarial evaluation outcome for a candidate hypothesis."""

    CONFIRMED = "CONFIRMED"
    FALSIFIED = "FALSIFIED"
    SCOOPED = "SCOOPED"
    OPEN = "OPEN"


@dataclass(frozen=True)
class Provenance:
    """Required source coordinates for one scientific claim.

    Use ``NOT_REPORTED`` for a field absent from an inspected source. Use
    ``ACCESS_FAILED`` only when the source could not be inspected; it is not a citation.
    """

    doi: str
    section: str
    figure_table: str

    def __post_init__(self) -> None:
        for name in ("doi", "section", "figure_table"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"provenance.{name} must be a non-empty string")

    def to_dict(self) -> dict[str, str]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Provenance":
        return cls(**{key: data[key] for key in ("doi", "section", "figure_table")})


@dataclass
class PaperRecord:
    """Bibliographic metadata and known article/SI locations.

    Use the literal ``NOT_REPORTED`` for unavailable scalar metadata or list-valued
    metadata (authors/URLs) when the source did not report it. Do not substitute an empty
    list for an unknown value.
    """

    doi: str = NOT_REPORTED
    title: str = NOT_REPORTED
    authors: list[str] | str = NOT_REPORTED
    journal: str = NOT_REPORTED
    year: int | str = NOT_REPORTED
    abstract: str = NOT_REPORTED
    urls: list[str] | str = NOT_REPORTED
    open_access_pdf: str = NOT_REPORTED
    si_urls: list[str] | str = NOT_REPORTED
    source: str = NOT_REPORTED
    is_preprint: bool = False
    subject_areas: list[str] | str = NOT_REPORTED
    cited_by_count: int | None = None
    venue_tier: str = "UNRANKED"
    publisher: str = NOT_REPORTED

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PaperRecord":
        declared = {item.name for item in fields(cls) if item.init}
        return cls(**{key: value for key, value in data.items() if key in declared})


@dataclass
class FetchResult:
    """Auditable outcome of retrieving a main paper and its SI."""

    doi: str
    main_status: MainFetchStatus | str = MainFetchStatus.ACCESS_FAILED
    si_status: SIFetchStatus | str = SIFetchStatus.NOT_FOUND
    main_pdf_path: str | None = None
    si_paths: list[str] = field(default_factory=list)
    method_used: str = NOT_REPORTED
    error_reason: str | None = None
    main_xml_path: str | None = None
    main_html_path: str | None = None
    figures_dir: str | None = None

    def __post_init__(self) -> None:
        self.main_status = MainFetchStatus(self.main_status)
        self.si_status = SIFetchStatus(self.si_status)

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["main_status"] = self.main_status.value
        result["si_status"] = self.si_status.value
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FetchResult":
        declared = {item.name for item in fields(cls) if item.init}
        return cls(**{key: value for key, value in data.items() if key in declared})


@dataclass(frozen=True)
class PaperSection:
    title: str
    text: str
    provenance: Provenance

    def to_dict(self) -> dict[str, Any]:
        return {"title": self.title, "text": self.text, "provenance": self.provenance.to_dict()}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PaperSection":
        return cls(data["title"], data["text"], Provenance.from_dict(data["provenance"]))


@dataclass(frozen=True)
class FigureTableRecord:
    kind: str
    label: str
    caption: str
    provenance: Provenance

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "label": self.label,
            "caption": self.caption,
            "provenance": self.provenance.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FigureTableRecord":
        return cls(
            data["kind"],
            data["label"],
            data["caption"],
            Provenance.from_dict(data["provenance"]),
        )


@dataclass(frozen=True)
class QuantitativeClaim:
    claim: str
    value: int | float | str
    unit: str
    provenance: Provenance

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim": self.claim,
            "value": self.value,
            "unit": self.unit,
            "provenance": self.provenance.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "QuantitativeClaim":
        return cls(
            data["claim"],
            data["value"],
            data["unit"],
            Provenance.from_dict(data["provenance"]),
        )


@dataclass(frozen=True)
class StatedLimitation:
    text: str
    provenance: Provenance

    def to_dict(self) -> dict[str, Any]:
        return {"text": self.text, "provenance": self.provenance.to_dict()}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StatedLimitation":
        return cls(data["text"], Provenance.from_dict(data["provenance"]))


@dataclass
class ExtractedPaper:
    """Structured extraction from one article and any accessible SI."""

    doi: str
    sections: list[PaperSection] = field(default_factory=list)
    figures_tables: list[FigureTableRecord] = field(default_factory=list)
    quantitative_claims: list[QuantitativeClaim] = field(default_factory=list)
    stated_limitations: list[StatedLimitation] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "doi": self.doi,
            "sections": [item.to_dict() for item in self.sections],
            "figures_tables": [item.to_dict() for item in self.figures_tables],
            "quantitative_claims": [item.to_dict() for item in self.quantitative_claims],
            "stated_limitations": [item.to_dict() for item in self.stated_limitations],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ExtractedPaper":
        return cls(
            doi=data["doi"],
            sections=[PaperSection.from_dict(item) for item in data.get("sections", [])],
            figures_tables=[
                FigureTableRecord.from_dict(item) for item in data.get("figures_tables", [])
            ],
            quantitative_claims=[
                QuantitativeClaim.from_dict(item)
                for item in data.get("quantitative_claims", [])
            ],
            stated_limitations=[
                StatedLimitation.from_dict(item)
                for item in data.get("stated_limitations", [])
            ],
        )


@dataclass
class FalsificationItem:
    """One claim and the counter-evidence collected against its hypothesis."""

    hypothesis_id: str
    claim: str
    counter_evidence: str
    provenance: list[Provenance]
    verdict: FalsificationVerdict | str = FalsificationVerdict.OPEN

    def __post_init__(self) -> None:
        self.verdict = FalsificationVerdict(self.verdict)
        if not self.provenance:
            raise ValueError("FalsificationItem requires at least one provenance record")
        if not all(isinstance(item, Provenance) for item in self.provenance):
            raise TypeError("provenance entries must be Provenance instances")

    def to_dict(self) -> dict[str, Any]:
        return {
            "hypothesis_id": self.hypothesis_id,
            "claim": self.claim,
            "counter_evidence": self.counter_evidence,
            "provenance": [item.to_dict() for item in self.provenance],
            "verdict": self.verdict.value,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FalsificationItem":
        return cls(
            hypothesis_id=data["hypothesis_id"],
            claim=data["claim"],
            counter_evidence=data["counter_evidence"],
            provenance=[Provenance.from_dict(item) for item in data["provenance"]],
            verdict=data.get("verdict", FalsificationVerdict.OPEN),
        )


@dataclass
class ScoopAuditSummary:
    """Persisted two-stage literature novelty audit for one hypothesis."""

    hypothesis_id: str
    queries_executed: list[str] = field(default_factory=list)
    total_candidates_screened: int = 0
    preprint_candidates_screened: int = 0
    nearest_competitors: list[dict[str, Any]] = field(default_factory=list)
    blind_spot_dois: list[str] = field(default_factory=list)
    coverage_sufficient: bool = False
    triaged_non_competing: list[dict[str, Any]] = field(default_factory=list)
    target_system: str = ""
    mechanism: str = ""
    fulltext_read_count: int = 0
    high_impact_candidates_count: int = 0

    def __post_init__(self) -> None:
        _require_non_empty_text(self.hypothesis_id, "ScoopAuditSummary.hypothesis_id")
        if not isinstance(self.queries_executed, list) or not all(
            isinstance(item, str) and item.strip() for item in self.queries_executed
        ):
            raise TypeError("ScoopAuditSummary.queries_executed must contain non-empty query strings")
        for name in (
            "total_candidates_screened", "preprint_candidates_screened",
            "fulltext_read_count", "high_impact_candidates_count",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"ScoopAuditSummary.{name} must be a non-negative integer")
        if not isinstance(self.nearest_competitors, list) or not all(
            isinstance(item, dict) for item in self.nearest_competitors
        ):
            raise TypeError("ScoopAuditSummary.nearest_competitors must be a list of objects")
        if not isinstance(self.blind_spot_dois, list) or not all(
            isinstance(item, str) and item.strip() for item in self.blind_spot_dois
        ):
            raise TypeError("ScoopAuditSummary.blind_spot_dois must contain non-empty DOI strings")
        if not isinstance(self.coverage_sufficient, bool):
            raise TypeError("ScoopAuditSummary.coverage_sufficient must be a boolean")
        if not isinstance(self.triaged_non_competing, list) or not all(
            isinstance(item, dict) for item in self.triaged_non_competing
        ):
            raise TypeError("ScoopAuditSummary.triaged_non_competing must be a list of objects")
        for item in self.triaged_non_competing:
            if not {"doi", "year", "category", "reason"} <= set(item):
                raise ValueError(
                    "each triaged_non_competing item requires doi, year, category, and reason"
                )
            if not isinstance(item["doi"], str) or not item["doi"].strip():
                raise ValueError("triaged_non_competing.doi must be a non-empty string")
            if item["year"] is not None and (
                isinstance(item["year"], bool) or not isinstance(item["year"], int)
            ):
                raise ValueError("triaged_non_competing.year must be an integer or null")
            if item["category"] not in {"off_domain", "background_theory"}:
                raise ValueError(
                    "triaged_non_competing.category must be off_domain or background_theory"
                )
            if not isinstance(item["reason"], str) or not item["reason"].strip():
                raise ValueError("triaged_non_competing.reason must be non-empty")
        for name in ("target_system", "mechanism"):
            if not isinstance(getattr(self, name), str):
                raise TypeError(f"ScoopAuditSummary.{name} must be a string")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ScoopAuditSummary":
        return cls(
            hypothesis_id=data["hypothesis_id"],
            queries_executed=list(data.get("queries_executed", [])),
            total_candidates_screened=int(data.get("total_candidates_screened", 0)),
            preprint_candidates_screened=int(data.get("preprint_candidates_screened", 0)),
            nearest_competitors=list(data.get("nearest_competitors", [])),
            blind_spot_dois=list(data.get("blind_spot_dois", [])),
            coverage_sufficient=bool(data.get("coverage_sufficient", False)),
            triaged_non_competing=list(data.get("triaged_non_competing", [])),
            target_system=str(data.get("target_system", "")),
            mechanism=str(data.get("mechanism", "")),
            fulltext_read_count=int(data.get("fulltext_read_count", 0)),
            high_impact_candidates_count=int(data.get("high_impact_candidates_count", 0)),
        )



@dataclass
class DimensionScore:
    """Auditable raw and policy-capped score for one topic dimension."""

    name: str
    raw_score: int
    capped_score: int
    weight: float
    cap_reason: str | None = None
    rationale: str = ""
    evidence_dois: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        _require_non_empty_text(self.name, "DimensionScore.name")
        for field_name in ("raw_score", "capped_score"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 5:
                raise ValueError(f"DimensionScore.{field_name} must be an integer from 0 to 5")
        if isinstance(self.weight, bool) or not isinstance(self.weight, (int, float)) or self.weight < 0:
            raise ValueError("DimensionScore.weight must be a non-negative number")
        _require_optional_text(self.cap_reason, "DimensionScore.cap_reason")
        if not isinstance(self.rationale, str):
            raise TypeError("DimensionScore.rationale must be a string")
        if not isinstance(self.evidence_dois, list) or not all(
            isinstance(doi, str) and doi.strip() for doi in self.evidence_dois
        ):
            raise TypeError("DimensionScore.evidence_dois must contain non-empty DOI strings")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DimensionScore":
        return cls(
            name=data["name"],
            raw_score=data["raw_score"],
            capped_score=data["capped_score"],
            weight=data["weight"],
            cap_reason=data.get("cap_reason"),
            rationale=data.get("rationale", ""),
            evidence_dois=list(data.get("evidence_dois", [])),
        )


@dataclass
class TopicScorecard:
    """Weighted six-dimension topic decision, including objective blockers."""

    hypothesis_id: str
    problem_id: str
    dimensions: list[DimensionScore]
    weighted_total: float
    recommendation: str
    blocking_risks: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        _require_non_empty_text(self.hypothesis_id, "TopicScorecard.hypothesis_id")
        _require_non_empty_text(self.problem_id, "TopicScorecard.problem_id")
        if not isinstance(self.dimensions, list) or not all(
            isinstance(item, DimensionScore) for item in self.dimensions
        ):
            raise TypeError("TopicScorecard.dimensions must contain DimensionScore objects")
        if isinstance(self.weighted_total, bool) or not isinstance(
            self.weighted_total, (int, float)
        ) or not 0 <= self.weighted_total <= 100:
            raise ValueError("TopicScorecard.weighted_total must be between 0 and 100")
        if self.recommendation not in {"RECOMMEND", "CAUTION", "HOLD"}:
            raise ValueError("TopicScorecard.recommendation must be RECOMMEND, CAUTION, or HOLD")
        if not isinstance(self.blocking_risks, list) or not all(
            isinstance(item, str) and item.strip() for item in self.blocking_risks
        ):
            raise TypeError("TopicScorecard.blocking_risks must contain non-empty strings")

    def to_dict(self) -> dict[str, Any]:
        return {
            "hypothesis_id": self.hypothesis_id,
            "problem_id": self.problem_id,
            "dimensions": [item.to_dict() for item in self.dimensions],
            "weighted_total": float(self.weighted_total),
            "recommendation": self.recommendation,
            "blocking_risks": list(self.blocking_risks),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TopicScorecard":
        return cls(
            hypothesis_id=data["hypothesis_id"],
            problem_id=data["problem_id"],
            dimensions=[
                item if isinstance(item, DimensionScore) else DimensionScore.from_dict(item)
                for item in data.get("dimensions", [])
            ],
            weighted_total=float(data["weighted_total"]),
            recommendation=data["recommendation"],
            blocking_risks=list(data.get("blocking_risks", [])),
        )


def _validate_narrative_dois(value: Any, field_name: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{field_name} must be a non-empty DOI list")
    if not all(isinstance(doi, str) and doi.strip() for doi in value):
        raise TypeError(f"{field_name} must contain non-empty DOI strings")
    return list(dict.fromkeys(doi.strip() for doi in value))


def _validate_narrative_claims(value: Any, field_name: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{field_name} must be a non-empty list of cited claim objects")
    rows: list[dict[str, Any]] = []
    for index, item in enumerate(value):
        path = f"{field_name}[{index}]"
        if not isinstance(item, dict):
            raise TypeError(f"{path} must be an object")
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"{path}.text must be a non-empty string")
        rows.append({
            **item,
            "text": text.strip(),
            "dois": _validate_narrative_dois(item.get("dois"), f"{path}.dois"),
        })
    return rows


@dataclass
class ProposalNarrative:
    """Structured proposal narrative; every factual claim carries explicit DOI references.

    JSON shape:
      background / innovation / significance: [{text, dois: [...]}]
      state_of_the_art: {summary: [{text, dois: [...]}],
                         prior_works: [{doi, approach, key_finding, limitation}]}
      verification_plan: [{step, software_method, control_design, milestone,
                           falsification_threshold, dois: [...]}]
    """

    background: list[dict[str, Any]]
    state_of_the_art: dict[str, Any]
    innovation: list[dict[str, Any]]
    significance: list[dict[str, Any]]
    verification_plan: list[dict[str, Any]]

    def __post_init__(self) -> None:
        self.background = _validate_narrative_claims(self.background, "background")
        self.innovation = _validate_narrative_claims(self.innovation, "innovation")
        self.significance = _validate_narrative_claims(self.significance, "significance")

        if not isinstance(self.state_of_the_art, dict):
            raise TypeError("state_of_the_art must be an object")
        summary = _validate_narrative_claims(
            self.state_of_the_art.get("summary"), "state_of_the_art.summary"
        )
        prior_works = self.state_of_the_art.get("prior_works")
        if not isinstance(prior_works, list):
            raise TypeError("state_of_the_art.prior_works must be a list")
        normalized_works: list[dict[str, Any]] = []
        for index, work in enumerate(prior_works):
            path = f"state_of_the_art.prior_works[{index}]"
            if not isinstance(work, dict):
                raise TypeError(f"{path} must be an object")
            for key in ("doi", "approach", "key_finding", "limitation"):
                if not isinstance(work.get(key), str) or not work[key].strip():
                    raise ValueError(f"{path}.{key} must be a non-empty string")
            normalized_works.append({
                **work,
                "doi": work["doi"].strip(),
                "approach": work["approach"].strip(),
                "key_finding": work["key_finding"].strip(),
                "limitation": work["limitation"].strip(),
            })
        self.state_of_the_art = {
            **self.state_of_the_art,
            "summary": summary,
            "prior_works": normalized_works,
        }

        if not isinstance(self.verification_plan, list) or not self.verification_plan:
            raise ValueError("verification_plan must be a non-empty list")
        normalized_steps: list[dict[str, Any]] = []
        required = (
            "step", "software_method", "control_design", "milestone",
            "falsification_threshold",
        )
        for index, item in enumerate(self.verification_plan):
            path = f"verification_plan[{index}]"
            if not isinstance(item, dict):
                raise TypeError(f"{path} must be an object")
            for key in required:
                if not isinstance(item.get(key), str) or not item[key].strip():
                    raise ValueError(f"{path}.{key} must be a non-empty string")
            normalized_steps.append({
                **item,
                **{key: item[key].strip() for key in required},
                "dois": _validate_narrative_dois(item.get("dois"), f"{path}.dois"),
            })
        self.verification_plan = normalized_steps

    def to_dict(self) -> dict[str, Any]:
        return {
            "background": self.background,
            "state_of_the_art": self.state_of_the_art,
            "innovation": self.innovation,
            "significance": self.significance,
            "verification_plan": self.verification_plan,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ProposalNarrative":
        if not isinstance(data, dict):
            raise TypeError("proposal narrative must be a JSON object")
        required = (
            "background", "state_of_the_art", "innovation",
            "significance", "verification_plan",
        )
        missing = [key for key in required if key not in data]
        if missing:
            raise ValueError("proposal narrative is missing fields: " + ", ".join(missing))
        return cls(**{key: data[key] for key in required})


SCHEMA_VERSION = "1.0"


# Version 2 discovery and hypothesis-loop contracts. The v1.0 records above remain
# intentionally unchanged so existing serialized records keep their original shape.


class ResolutionStatus(str, Enum):
    """Outcome of checking a review-derived research gap against later literature."""

    SOLVED = "SOLVED"
    PARTIALLY_SOLVED = "PARTIALLY_SOLVED"
    UNRESOLVED = "UNRESOLVED"
    BLOCKED_ACCESS = "BLOCKED_ACCESS"


class LoopStatus(str, Enum):
    """Lifecycle state for iterative hypothesis generation and screening."""

    ITERATING = "ITERATING"
    SURVIVED = "SURVIVED"
    EXHAUSTED = "EXHAUSTED"


def _require_non_empty_text(value: Any, field_name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")


def _require_optional_text(value: Any, field_name: str) -> None:
    if value is not None and not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string or None")


@dataclass
class OpenProblem:
    """A review-sourced open problem with traceable original wording."""

    problem_id: str
    statement: str
    field_context: str
    review_doi: str
    review_year: int | str
    provenance: Provenance
    source_excerpt: str

    def __post_init__(self) -> None:
        for name in ("problem_id", "statement", "field_context", "review_doi", "source_excerpt"):
            _require_non_empty_text(getattr(self, name), f"OpenProblem.{name}")
        if isinstance(self.review_year, bool) or not isinstance(self.review_year, (int, str)):
            raise TypeError("OpenProblem.review_year must be an integer or string")
        if isinstance(self.review_year, str) and not self.review_year.strip():
            raise ValueError("OpenProblem.review_year must not be empty")
        if not isinstance(self.provenance, Provenance):
            raise TypeError("OpenProblem.provenance must be a Provenance instance")
        if self.provenance.doi != self.review_doi:
            raise ValueError("OpenProblem.provenance.doi must match review_doi")

    def to_dict(self) -> dict[str, Any]:
        return {
            "problem_id": self.problem_id,
            "statement": self.statement,
            "field_context": self.field_context,
            "review_doi": self.review_doi,
            "review_year": self.review_year,
            "provenance": self.provenance.to_dict(),
            "source_excerpt": self.source_excerpt,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "OpenProblem":
        return cls(
            problem_id=data["problem_id"],
            statement=data["statement"],
            field_context=data["field_context"],
            review_doi=data["review_doi"],
            review_year=data["review_year"],
            provenance=Provenance.from_dict(data["provenance"]),
            source_excerpt=data["source_excerpt"],
        )


@dataclass
class GapCheckResult:
    """Auditable result of checking whether later literature solved an open problem."""

    problem_id: str
    status: ResolutionStatus | str
    search_window: str
    checked_dois: list[str]
    answer_summary: str
    provenance: list[Provenance]

    def __post_init__(self) -> None:
        _require_non_empty_text(self.problem_id, "GapCheckResult.problem_id")
        _require_non_empty_text(self.search_window, "GapCheckResult.search_window")
        _require_non_empty_text(self.answer_summary, "GapCheckResult.answer_summary")
        self.status = ResolutionStatus(self.status)
        if not isinstance(self.checked_dois, list) or not all(
            isinstance(doi, str) and doi.strip() for doi in self.checked_dois
        ):
            raise TypeError("GapCheckResult.checked_dois must be a list of non-empty strings")
        if not isinstance(self.provenance, list) or not all(
            isinstance(item, Provenance) for item in self.provenance
        ):
            raise TypeError("GapCheckResult.provenance entries must be Provenance instances")

    def to_dict(self) -> dict[str, Any]:
        return {
            "problem_id": self.problem_id,
            "status": self.status.value,
            "search_window": self.search_window,
            "checked_dois": list(self.checked_dois),
            "answer_summary": self.answer_summary,
            "provenance": [item.to_dict() for item in self.provenance],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "GapCheckResult":
        return cls(
            problem_id=data["problem_id"],
            status=data["status"],
            search_window=data["search_window"],
            checked_dois=data["checked_dois"],
            answer_summary=data["answer_summary"],
            provenance=[Provenance.from_dict(item) for item in data["provenance"]],
        )


@dataclass
class HypothesisAttempt:
    """One autonomous candidate hypothesis and the outcome of screening it."""

    attempt_index: int
    hypothesis_id: str
    statement: str
    mechanism_summary: str
    target_system: str
    verdict: str
    kill_stage: str | None = None
    kill_reason: str | None = None
    audit_report_path: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.attempt_index, bool) or not isinstance(self.attempt_index, int):
            raise TypeError("HypothesisAttempt.attempt_index must be an integer")
        if self.attempt_index < 1:
            raise ValueError("HypothesisAttempt.attempt_index must be >= 1")
        for name in (
            "hypothesis_id",
            "statement",
            "mechanism_summary",
            "target_system",
            "verdict",
        ):
            _require_non_empty_text(getattr(self, name), f"HypothesisAttempt.{name}")
        for name in ("kill_stage", "kill_reason", "audit_report_path"):
            _require_optional_text(getattr(self, name), f"HypothesisAttempt.{name}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt_index": self.attempt_index,
            "hypothesis_id": self.hypothesis_id,
            "statement": self.statement,
            "mechanism_summary": self.mechanism_summary,
            "target_system": self.target_system,
            "verdict": self.verdict,
            "kill_stage": self.kill_stage,
            "kill_reason": self.kill_reason,
            "audit_report_path": self.audit_report_path,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "HypothesisAttempt":
        return cls(
            attempt_index=data["attempt_index"],
            hypothesis_id=data["hypothesis_id"],
            statement=data["statement"],
            mechanism_summary=data["mechanism_summary"],
            target_system=data["target_system"],
            verdict=data["verdict"],
            kill_stage=data.get("kill_stage"),
            kill_reason=data.get("kill_reason"),
            audit_report_path=data.get("audit_report_path"),
        )


@dataclass
class HypothesisLoopState:
    """Serializable state for the bounded hypothesis iteration loop."""

    problem_id: str
    open_problem: OpenProblem
    max_attempts: int = 3
    status: LoopStatus | str = LoopStatus.ITERATING
    attempts: list[HypothesisAttempt] = field(default_factory=list)
    banned_directions: list[str] = field(default_factory=list)
    finalist_hypothesis_id: str | None = None

    def __post_init__(self) -> None:
        _require_non_empty_text(self.problem_id, "HypothesisLoopState.problem_id")
        if not isinstance(self.open_problem, OpenProblem):
            raise TypeError("HypothesisLoopState.open_problem must be an OpenProblem instance")
        if self.problem_id != self.open_problem.problem_id:
            raise ValueError("HypothesisLoopState.problem_id must match open_problem.problem_id")
        if isinstance(self.max_attempts, bool) or not isinstance(self.max_attempts, int):
            raise TypeError("HypothesisLoopState.max_attempts must be an integer")
        if self.max_attempts < 1:
            raise ValueError("HypothesisLoopState.max_attempts must be >= 1")
        self.status = LoopStatus(self.status)
        if not isinstance(self.attempts, list) or not all(
            isinstance(item, HypothesisAttempt) for item in self.attempts
        ):
            raise TypeError("HypothesisLoopState.attempts entries must be HypothesisAttempt instances")
        if len(self.attempts) > self.max_attempts:
            raise ValueError("HypothesisLoopState.attempts cannot exceed max_attempts")
        if not isinstance(self.banned_directions, list) or not all(
            isinstance(item, str) and item.strip() for item in self.banned_directions
        ):
            raise TypeError("HypothesisLoopState.banned_directions must contain non-empty strings")
        _require_optional_text(
            self.finalist_hypothesis_id, "HypothesisLoopState.finalist_hypothesis_id"
        )
        if self.status is LoopStatus.SURVIVED and not self.finalist_hypothesis_id:
            raise ValueError("a SURVIVED loop requires finalist_hypothesis_id")
        if self.finalist_hypothesis_id and not any(
            item.hypothesis_id == self.finalist_hypothesis_id for item in self.attempts
        ):
            raise ValueError("finalist_hypothesis_id must identify an entry in attempts")

    def to_dict(self) -> dict[str, Any]:
        return {
            "problem_id": self.problem_id,
            "open_problem": self.open_problem.to_dict(),
            "max_attempts": self.max_attempts,
            "status": self.status.value,
            "attempts": [item.to_dict() for item in self.attempts],
            "banned_directions": list(self.banned_directions),
            "finalist_hypothesis_id": self.finalist_hypothesis_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "HypothesisLoopState":
        return cls(
            problem_id=data["problem_id"],
            open_problem=OpenProblem.from_dict(data["open_problem"]),
            max_attempts=data.get("max_attempts", 3),
            status=data.get("status", LoopStatus.ITERATING),
            attempts=[
                HypothesisAttempt.from_dict(item) for item in data.get("attempts", [])
            ],
            banned_directions=data.get("banned_directions", []),
            finalist_hypothesis_id=data.get("finalist_hypothesis_id"),
        )

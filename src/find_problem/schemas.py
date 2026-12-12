"""Lightweight, JSON-serializable interchange contracts for pipeline stages."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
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

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PaperRecord":
        return cls(**data)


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
        return cls(**data)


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


SCHEMA_VERSION = "1.0"

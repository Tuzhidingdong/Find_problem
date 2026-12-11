"""Four-vector adversarial search planning and finalist-gate scoring."""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from calendar import monthrange
from datetime import date, datetime, timezone
from typing import Any, Mapping, Sequence

ATTACK_VECTOR_ORDER = (
    "direct_counterexamples",
    "blank_controls_and_extreme_limits",
    "adjacent_field_prior_art",
    "recent_theoretical_scoops",
)


@dataclass(frozen=True)
class AttackVector:
    key: str
    title: str
    objective: str
    queries: tuple[str, ...]
    evidence_to_seek: tuple[str, ...]
    kill_criteria: tuple[str, ...]
    recommended_sources: tuple[str, ...] = ()
    date_filter: str | None = None


@dataclass
class AdversarialFalsificationQueryPlan:
    hypothesis: str
    target_system: str
    generated_on: str
    recent_window_start: str
    recent_window_end: str
    attack_vectors: list[AttackVector] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "hypothesis": self.hypothesis,
            "target_system": self.target_system,
            "generated_on": self.generated_on,
            "recent_window": {"start": self.recent_window_start, "end": self.recent_window_end},
            "attack_vectors": [asdict(x) for x in self.attack_vectors],
        }

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)


@dataclass(frozen=True)
class FinalistGateScore:
    name: str
    score: int
    maximum: int
    passed: bool
    status: str
    rationale: str
    required_evidence: tuple[str, ...] = ()


@dataclass
class WhiteSpaceAuditMatrix:
    hypothesis: str
    target_system: str
    query_plan: AdversarialFalsificationQueryPlan
    findings: dict[str, dict[str, Any]] = field(default_factory=dict)
    finalist_gates: list[FinalistGateScore] = field(default_factory=list)
    overall_survives: bool = False
    overall_score: int = 0
    maximum_score: int = 15

    def to_dict(self) -> dict[str, Any]:
        matrix = []
        for vector in self.query_plan.attack_vectors:
            finding = self.findings.get(vector.key, {})
            matrix.append({
                "attack_vector": vector.key,
                "title": vector.title,
                "queries": list(vector.queries),
                "status": finding.get("status", "NOT_RUN"),
                "search_date": finding.get("search_date", ""),
                "search_terms": finding.get("search_terms", list(vector.queries)),
                "sources": finding.get("sources", list(vector.recommended_sources)),
                "inspected_records": finding.get("inspected_records", []),
                "findings": finding.get("findings", "Not yet searched"),
                "evidence": finding.get("evidence", []),
                "provenance": finding.get("provenance", []),
                "access_status": finding.get("access_status", "NOT_REPORTED"),
                "decision": finding.get("decision", "PENDING"),
            })
        return {
            "hypothesis": self.hypothesis,
            "target_system": self.target_system,
            "query_plan": self.query_plan.to_dict(),
            "matrix": matrix,
            "finalist_gates": [asdict(x) for x in self.finalist_gates],
            "overall_score": self.overall_score,
            "maximum_score": self.maximum_score,
            "overall_survives": self.overall_survives,
        }

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    def to_markdown(self) -> str:
        rows = [
            "# White-Space & Falsification Audit Matrix", "",
            f"**Target system:** {self.target_system}",
            f"**Candidate hypothesis:** {self.hypothesis}", "",
            "| Attack vector | Adversarial search queries | Search record | Finding / evidence / provenance | Status / decision |",
            "|---|---|---|---|---|",
        ]
        for vector in self.query_plan.attack_vectors:
            finding = self.findings.get(vector.key, {})
            esc = lambda value: str(value).replace("|", "\\|").replace("\n", " ")
            query_text = "<br>".join(esc(q) for q in vector.queries)
            record = "; ".join((
                f"date={finding.get('search_date', 'NOT_RUN')}",
                f"sources={', '.join(map(str, finding.get('sources', vector.recommended_sources)))}",
                f"inspected={', '.join(map(str, finding.get('inspected_records', [])))}",
                f"access={finding.get('access_status', 'NOT_REPORTED')}",
            ))
            evidence = "; ".join(map(str, finding.get("evidence", [])))
            provenance = "; ".join(map(str, finding.get("provenance", [])))
            support = esc(finding.get("findings", "Not yet searched"))
            rows.append(
                f"| {vector.title} | {query_text} | {esc(record)} | {support}<br>{esc(evidence)}<br>{esc(provenance)} | "
                f"{esc(finding.get('status', 'NOT_RUN'))} / {esc(finding.get('decision', 'PENDING'))} |"
            )
        rows.extend(["", "## Finalist gates", "", "| Gate | Score | Status | Rationale |", "|---|---:|---|---|"])
        for gate in self.finalist_gates:
            escaped_rationale = gate.rationale.replace("|", "\\|")
            rows.append(f"| {gate.name} | {gate.score}/{gate.maximum} | {gate.status} | {escaped_rationale} |")
        state = "survives" if self.overall_survives else "does not yet pass"
        rows.extend(["", f"**Overall:** {self.overall_score}/{self.maximum_score}; candidate {state} the finalist gates.",
                     "", "A planned search is not evidence of execution. Unreviewed vectors remain `NOT_RUN`."])
        return "\n".join(rows)


def _as_date(value: date | datetime | str | None) -> date:
    if value is None:
        return datetime.now(timezone.utc).date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def generate_adversarial_query_plan(
    hypothesis: str, target_system: str, *, as_of: date | datetime | str | None = None,
) -> AdversarialFalsificationQueryPlan:
    """Generate the four mandatory adversarial tracks; recent theory is rolling 12 months."""
    hypothesis = re.sub(r"\s+", " ", str(hypothesis)).strip()
    target_system = re.sub(r"\s+", " ", str(target_system)).strip()
    if not hypothesis or not target_system:
        raise ValueError("hypothesis and target_system must be non-empty")
    end = _as_date(as_of)
    try:
        start = end.replace(year=end.year - 1)
    except ValueError:  # 29 February -> 28 February in the prior year.
        start = end.replace(year=end.year - 1, day=monthrange(end.year - 1, end.month)[1])
    hq, sq = f'"{hypothesis}"', f'"{target_system}"'
    broad_sources = ("Web of Science", "Scopus", "Google Scholar", "Crossref", "OpenAlex")
    vectors = [
        AttackVector(
            "direct_counterexamples", "Direct counter-examples / opposite experimental trends",
            "Find same-system experiments reporting the opposite sign, trend, ranking, or outcome.",
            (f"{sq} {hq} counterexample OR contradictory result", f"{sq} opposite trend OR reversed order OR null result",
             f"{sq} failed replication OR conflicting experimental evidence"),
            ("opposite-sign response", "reversed system/material ranking", "matched-condition replication", "documented null result"),
            ("A reproducible matched-condition counter-example contradicts a required premise.",
             "The apparent trend vanishes after matching conditions or normalization."), broad_sources,
        ),
        AttackVector(
            "blank_controls_and_extreme_limits", "Blank controls & extreme limits",
            "Remove the hypothesized causal ingredient and test zero/vanishing and limiting regimes.",
            (f"{sq} blank control OR no-substrate OR no-catalyst", f"{sq} anhydrous OR dry OR zero-substrate control",
             f"{sq} low-concentration limit OR dilution OR background signal"),
            ("blank/no-substrate/no-catalyst controls", "anhydrous or solvent-only control",
             "zero- and low-concentration limits", "background/detection-limit corrections"),
            ("The effect persists when its proposed cause is absent.", "A blank reproduces the signal or uncontrolled background explains it."),
            ("Web of Science", "Scopus", "Google Scholar", "Methods / Supplementary Information"),
        ),
        AttackVector(
            "adjacent_field_prior_art", "Prior art / identical prototype in adjacent fields",
            "Search adjacent / neighboring disciplines for an already-published equivalent mechanism or prediction.",
            (f"{hq} mechanism prototype adjacent field", f"{sq} analogous phenomenon materials physics biology geochemistry",
             f"{hq} equivalent model prior art review patent"),
            ("same causal mechanism under alternate terminology", "identical prototype in another field",
             "earlier equivalent prediction or demonstration"),
            ("Earlier work contains the central mechanism and discriminating prediction.",
             "The claimed paradigm shift is only relabeling or parameter transfer."),
            ("Crossref", "Google Scholar", "Google Patents", "OpenAlex", "field-specific review databases"),
        ),
        AttackVector(
            "recent_theoretical_scoops", "Recent theoretical scoops (last 12 months)",
            "Find recent papers/preprints that already derive or predict the proposed effect.",
            (f"{hq} theory OR first-principles OR mechanistic model after:{start.isoformat()} before:{end.isoformat()}",
             f"{sq} theoretical prediction mechanism after:{start.isoformat()} before:{end.isoformat()}",
             f"{hq} arXiv preprint computational prediction {start.year} {end.year}"),
            ("theory published within the rolling 12-month window", "equivalent preprint prediction",
             "new model already explaining the anomaly"),
            ("A recent paper publishes the same explanatory mechanism and falsifiable prediction.",
             "A recent theoretical result makes the proposed prediction non-distinctive."),
            ("arXiv", "ChemRxiv", "bioRxiv", "Google Scholar", "Crossref"),
            f"{start.isoformat()} through {end.isoformat()} (inclusive)",
        ),
    ]
    return AdversarialFalsificationQueryPlan(
        hypothesis, target_system, end.isoformat(), start.isoformat(), end.isoformat(), vectors,
    )


def score_finalist_gates(
    *, explanatory_power: int | None, paradigm_shift: int | None,
    falsifiable_prediction: int | None, rationales: Mapping[str, str] | None = None,
    evidence: Mapping[str, Sequence[str]] | None = None, threshold: int = 3,
) -> list[FinalistGateScore]:
    """Score each finalist gate 0–5; missing evidence/score is BLOCKED, never a pass."""
    if not 1 <= threshold <= 5:
        raise ValueError("threshold must be between 1 and 5")
    scores = {
        "Explanatory Power": explanatory_power,
        "Paradigm Shift": paradigm_shift,
        "Falsifiable Prediction": falsifiable_prediction,
    }
    rationales = rationales or {}
    evidence = evidence or {}
    result: list[FinalistGateScore] = []
    for name, score in scores.items():
        proof = tuple(str(x) for x in evidence.get(name, ()) if str(x).strip())
        if score is not None and (isinstance(score, bool) or not isinstance(score, int) or not 0 <= score <= 5):
            raise ValueError(f"{name} score must be an integer from 0 to 5")
        status = "BLOCKED" if score is None or not proof else "PASS" if score >= threshold else "FAIL"
        result.append(FinalistGateScore(
            name, score or 0, 5, status == "PASS", status,
            str(rationales.get(name, "No reviewer rationale supplied.")), proof,
        ))
    return result


def build_white_space_audit_matrix(
    hypothesis: str, target_system: str, *,
    query_plan: AdversarialFalsificationQueryPlan | None = None,
    findings: Mapping[str, Mapping[str, Any]] | None = None,
    finalist_gates: Sequence[FinalistGateScore] | None = None,
) -> WhiteSpaceAuditMatrix:
    plan = query_plan or generate_adversarial_query_plan(hypothesis, target_system)
    normalized = {key: dict(value) for key, value in (findings or {}).items()}
    unknown = set(normalized) - set(ATTACK_VECTOR_ORDER)
    if unknown:
        raise ValueError(f"unknown attack vector(s): {', '.join(sorted(unknown))}")
    gates = list(finalist_gates or [])
    reviewed = all(
        normalized.get(key, {}).get("status", "").upper() in {"REVIEWED", "COMPLETED"}
        and normalized[key].get("search_date")
        and normalized[key].get("sources")
        and normalized[key].get("inspected_records")
        and normalized[key].get("evidence")
        and normalized[key].get("provenance")
        and str(normalized[key].get("access_status", "")).upper() in {"OK", "ACCESSIBLE"}
        for key in ATTACK_VECTOR_ORDER
    )
    no_disqualifying_finding = all(
        str(normalized.get(key, {}).get("decision", "PENDING")).upper()
        not in {"KILL", "FALSIFIED", "REJECT", "SCOOPED", "BLOCKED"}
        for key in ATTACK_VECTOR_ORDER
    )
    gates_pass = len(gates) == 3 and all(g.passed and g.status == "PASS" for g in gates)
    return WhiteSpaceAuditMatrix(
        hypothesis=hypothesis.strip(), target_system=target_system.strip(), query_plan=plan,
        findings=normalized, finalist_gates=gates,
        overall_survives=reviewed and no_disqualifying_finding and gates_pass,
        overall_score=sum(g.score for g in gates), maximum_score=15,
    )


def run_falsification_audit(
    hypothesis: str, target_system: str, *, findings=None, gate_scores=None,
    gate_rationales=None, gate_evidence=None, as_of=None,
) -> WhiteSpaceAuditMatrix:
    plan = generate_adversarial_query_plan(hypothesis, target_system, as_of=as_of)
    scores = gate_scores or {}
    gates = score_finalist_gates(
        explanatory_power=scores.get("Explanatory Power"),
        paradigm_shift=scores.get("Paradigm Shift"),
        falsifiable_prediction=scores.get("Falsifiable Prediction"),
        rationales=gate_rationales, evidence=gate_evidence,
    )
    return build_white_space_audit_matrix(hypothesis, target_system, query_plan=plan,
                                           findings=findings, finalist_gates=gates)


# Orchestration-friendly aliases.
generate_adversarial_falsification_query_plan = generate_adversarial_query_plan
create_white_space_audit_matrix = build_white_space_audit_matrix

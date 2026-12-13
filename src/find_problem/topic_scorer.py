"""Transparent six-dimension topic scoring with fail-closed objective caps."""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from .schemas import DimensionScore, TopicScorecard

DIMENSION_WEIGHTS: tuple[tuple[str, float], ...] = (
    ("Novelty & Paradigm Shift", 0.25),
    ("Anti-Scoop Confidence", 0.20),
    ("Significance & Ceiling", 0.15),
    ("Mechanistic Rigor", 0.15),
    ("Falsifiability", 0.15),
    ("Feasibility", 0.10),
)

_ALIASES = {
    "noveltyparadigmshift": ("novelty", "paradigm_shift"),
    "antiscoopconfidence": ("anti_scoop", "scoop_confidence"),
    "significanceceiling": ("significance", "ceiling"),
    "mechanisticrigor": ("mechanism", "mechanistic_rigor"),
    "falsifiability": ("falsifiable_prediction", "gate_c"),
    "feasibility": ("execution_feasibility",),
}


def _key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value).casefold())


def _find_dimension_entry(mapping: Mapping[str, Any], name: str) -> Any:
    wanted = {_key(name), *(_key(alias) for alias in _ALIASES.get(_key(name), ()))}
    for key, value in mapping.items():
        if _key(key) in wanted:
            return value
    return None


def _evidence_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, (list, tuple, set)):
        values = list(value)
    else:
        raise TypeError("evidence_dois must be a DOI string or a list of DOI strings")
    result = [str(item).strip() for item in values if str(item).strip()]
    return list(dict.fromkeys(result))


def _score_value(value: Any, dimension: str) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 5:
        raise ValueError(f"{dimension} raw score must be an integer from 0 to 5")
    return value


def _contains_not_reported(value: Any, path: str = "physical_precheck") -> list[str]:
    missing: list[str] = []
    if isinstance(value, str):
        if value.strip().upper() == "NOT_REPORTED":
            missing.append(path)
    elif isinstance(value, Mapping):
        for key, child in value.items():
            missing.extend(_contains_not_reported(child, f"{path}.{key}"))
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            missing.extend(_contains_not_reported(child, f"{path}[{index}]"))
    return missing


def _has_physical_detail(value: Any) -> bool:
    """Return True only when at least one substantive pre-check parameter is reported."""
    if isinstance(value, Mapping):
        ignored = {"passed", "summary", "reason", "status"}
        return any(
            _has_physical_detail(child)
            for key, child in value.items()
            if str(key).casefold() not in ignored
        )
    if isinstance(value, (list, tuple)):
        return any(_has_physical_detail(child) for child in value)
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip()) and value.strip().upper() != "NOT_REPORTED"
    return True


def _gate_c_score(gate_results: list[dict]) -> int | float | None:
    for gate in gate_results or []:
        if not isinstance(gate, Mapping):
            continue
        identity = " ".join(
            str(gate.get(key, "")) for key in ("gate", "gate_id", "name", "title")
        ).casefold()
        normalized = _key(identity)
        is_gate_c = (
            "falsifiableprediction" in normalized
            or normalized in {"gatec", "c"}
            or normalized.startswith("gatec")
        )
        if not is_gate_c:
            continue
        score = gate.get("score", gate.get("raw_score"))
        if isinstance(score, (int, float)) and not isinstance(score, bool):
            return score
    return None


def score_topic(
    raw_scores: dict,
    *,
    scoop_audit: dict | None,
    physical_precheck: dict | None,
    gate_results: list[dict],
) -> TopicScorecard:
    """Score a candidate and enforce evidence-derived caps in code, not reviewer prose.

    raw_scores accepts either a dimension-name mapping or a wrapper with
    scores/dimensions, optional rationales and evidence_dois, plus IDs.
    """
    if not isinstance(raw_scores, dict):
        raise TypeError("raw_scores must be a dictionary")

    dimension_inputs = raw_scores.get("dimensions")
    if not isinstance(dimension_inputs, Mapping):
        dimension_inputs = raw_scores.get("scores")
    if not isinstance(dimension_inputs, Mapping):
        dimension_inputs = raw_scores.get("topic_scores")
    if not isinstance(dimension_inputs, Mapping):
        dimension_inputs = raw_scores

    rationales = raw_scores.get("rationales", {})
    if not isinstance(rationales, Mapping):
        rationales = {}
    evidence = raw_scores.get("evidence_dois", raw_scores.get("evidence", {}))
    if not isinstance(evidence, Mapping):
        evidence = {}

    blocking_risks: list[str] = []
    scored_dimensions: list[DimensionScore] = []
    for name, weight in DIMENSION_WEIGHTS:
        entry = _find_dimension_entry(dimension_inputs, name)
        if isinstance(entry, Mapping):
            raw_value = entry.get("raw_score", entry.get("score"))
            rationale = str(entry.get("rationale", "") or "")
            evidence_dois = _evidence_list(
                entry.get("evidence_dois", entry.get("dois", []))
            )
        else:
            raw_value = entry
            rationale = ""
            evidence_dois = []
        if not rationale:
            rationale_value = _find_dimension_entry(rationales, name)
            rationale = str(rationale_value or "")
        if not evidence_dois:
            evidence_value = _find_dimension_entry(evidence, name)
            evidence_dois = _evidence_list(evidence_value)

        raw_score = _score_value(raw_value, name)
        capped_score = raw_score
        cap_reasons: list[str] = []
        if entry is None:
            rationale = rationale or "No score supplied; defaulted to 0."

        if name == "Anti-Scoop Confidence":
            scoop_reasons: list[str] = []
            if not isinstance(scoop_audit, dict):
                scoop_reasons.append("scoop audit is missing")
            else:
                try:
                    screened = int(scoop_audit.get("total_candidates_screened", 0))
                except (TypeError, ValueError):
                    screened = 0
                if screened < 30:
                    scoop_reasons.append(
                        f"only {screened} candidates screened (minimum 30 required)"
                    )
                blind_spots = scoop_audit.get("blind_spot_dois")
                if not isinstance(blind_spots, list):
                    scoop_reasons.append("blind_spot_dois is missing or invalid")
                elif blind_spots:
                    scoop_reasons.append(
                        "Top-K competitor full-text blind spots remain: "
                        + ", ".join(map(str, blind_spots))
                    )
                competitors = scoop_audit.get("nearest_competitors")
                if isinstance(competitors, list) and competitors:
                    try:
                        read_count = int(scoop_audit.get("fulltext_read_count", sum(
                            1 for item in competitors
                            if isinstance(item, Mapping) and item.get("fulltext_read") is True
                        )))
                    except (TypeError, ValueError):
                        read_count = 0
                    total_top_k = len(competitors)
                    if read_count < 0:
                        read_count = 0
                    read_count = min(read_count, total_top_k)
                    if read_count / total_top_k < 0.80:
                        scoop_reasons.append(
                            f"Top-K full-text readability below 80%: 可读率不足 {read_count}/{total_top_k}。"
                        )
            if scoop_reasons:
                reason = "Anti-Scoop Confidence capped at 2: " + "; ".join(scoop_reasons) + "."
                capped_score = min(capped_score, 2)
                cap_reasons.append(reason)
                blocking_risks.append(reason)

        elif name == "Mechanistic Rigor":
            missing_paths = (
                ["physical_precheck is missing"]
                if not isinstance(physical_precheck, dict)
                else _contains_not_reported(physical_precheck)
            )
            if isinstance(physical_precheck, dict) and not _has_physical_detail(physical_precheck):
                missing_paths.append("physical_precheck contains no reported parameter details")
            if missing_paths:
                reason = (
                    "Mechanistic Rigor capped at 2: critical physical pre-check parameters "
                    "are unreported (" + ", ".join(missing_paths) + ")."
                )
                capped_score = min(capped_score, 2)
                cap_reasons.append(reason)
                blocking_risks.append(reason)

        elif name == "Falsifiability":
            gate_score = _gate_c_score(gate_results)
            if gate_score is not None and gate_score < 3:
                reason = (
                    f"Falsifiability capped at 2: Gate C (Falsifiable Prediction) "
                    f"scored {gate_score}/5, below the minimum of 3."
                )
                capped_score = min(capped_score, 2)
                cap_reasons.append(reason)
                blocking_risks.append(reason)

        scored_dimensions.append(DimensionScore(
            name=name,
            raw_score=raw_score,
            capped_score=capped_score,
            weight=weight,
            cap_reason=" ".join(cap_reasons) if cap_reasons else None,
            rationale=rationale,
            evidence_dois=evidence_dois,
        ))

    weighted_total = round(
        sum(item.capped_score * item.weight for item in scored_dimensions) * 20,
        2,
    )
    anti_scoop = next(
        item.capped_score for item in scored_dimensions
        if item.name == "Anti-Scoop Confidence"
    )
    if weighted_total < 65 or anti_scoop <= 2:
        recommendation = "HOLD"
    elif weighted_total >= 80 and anti_scoop >= 4 and not blocking_risks:
        recommendation = "RECOMMEND"
    else:
        recommendation = "CAUTION"

    return TopicScorecard(
        hypothesis_id=str(raw_scores.get("hypothesis_id") or "NOT_REPORTED"),
        problem_id=str(raw_scores.get("problem_id") or "NOT_REPORTED"),
        dimensions=scored_dimensions,
        weighted_total=weighted_total,
        recommendation=recommendation,
        blocking_risks=list(dict.fromkeys(blocking_risks)),
    )

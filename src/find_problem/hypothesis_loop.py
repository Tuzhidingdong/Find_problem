"""Bounded, provenance-aware hypothesis iteration state machine."""
from __future__ import annotations
import json
import re
from pathlib import Path
from typing import Any, Mapping

from .schemas import HypothesisAttempt, HypothesisLoopState, LoopStatus, OpenProblem

ATTACK_VECTOR_ORDER = (
    "direct_counterexamples",
    "blank_controls_and_extreme_limits",
    "adjacent_field_prior_art",
    "recent_theoretical_scoops",
)

def _jsonable(value: Any) -> Any:
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return value.to_dict()
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value

def save_loop_state(state: HypothesisLoopState, path: str | Path | None = None) -> Path:
    """Atomically persist state and evidence metadata without changing the M2 schema."""
    target_value = path or getattr(state, "_state_path", None)
    if target_value is None:
        raise ValueError("state_path is required to persist a hypothesis loop")
    target = Path(target_value).expanduser()
    payload = state.to_dict()
    for attribute, key in (
        ("_gap_check_result", "gap_check_result"),
        ("_review_paper", "review_paper"),
        ("_recent_papers", "recent_papers"),
        ("_fetch_results", "fetch_results"),
        ("_attempt_details", "attempt_details"),
        ("_scoop_audit", "scoop_audit"),
    ):
        value = getattr(state, attribute, None)
        if value is not None:
            payload[key] = _jsonable(value)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(target)
    setattr(state, "_state_path", str(target))
    return target

def load_loop_state(path: str | Path) -> HypothesisLoopState:
    """Load an M2 state plus optional provenance/audit metadata."""
    target = Path(path).expanduser()
    payload = json.loads(target.read_text(encoding="utf-8-sig"))
    state = HypothesisLoopState.from_dict(payload)
    setattr(state, "_state_path", str(target))
    setattr(state, "_gap_check_result", payload.get("gap_check_result"))
    setattr(state, "_review_paper", payload.get("review_paper"))
    setattr(state, "_recent_papers", payload.get("recent_papers", []))
    setattr(state, "_fetch_results", payload.get("fetch_results", []))
    setattr(state, "_attempt_details", payload.get("attempt_details", {}))
    setattr(state, "_scoop_audit", payload.get("scoop_audit"))
    return state

def init_loop(problem: OpenProblem, *, max_attempts: int = 3, state_path: Path) -> HypothesisLoopState:
    """Create and persist a fresh bounded loop for one open problem."""
    if not isinstance(problem, OpenProblem):
        raise TypeError("problem must be an OpenProblem")
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int):
        raise TypeError("max_attempts must be an integer")
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")
    state = HypothesisLoopState(problem_id=problem.problem_id, open_problem=problem,
                                max_attempts=max_attempts)
    setattr(state, "_attempt_details", {})
    save_loop_state(state, state_path)
    return state

def _kill_details(audit_result: Mapping[str, Any], provenance_passed: bool) -> tuple[str, str]:
    if not provenance_passed:
        report = audit_result.get("provenance_report", audit_result.get("provenance_gate", {}))
        violations = report.get("violations", []) if isinstance(report, Mapping) else []
        reason = "; ".join(
            f"{item.get('code', 'PROVENANCE')}: {item.get('message', '')}"
            for item in violations if isinstance(item, Mapping)
        )
        return "PROVENANCE_GATE", reason or "Review/latest-literature or hypothesis evidence failed provenance verification."
    precheck = audit_result.get("physical_precheck", audit_result.get("physical_precheck_summary"))
    if isinstance(precheck, Mapping) and precheck.get("passed") is False:
        return "PHYSICAL_PRECHECK", str(precheck.get("reason") or precheck.get("summary") or "Physical pre-check failed.")
    matrix = audit_result.get("matrix", [])
    if isinstance(matrix, list):
        for row in matrix:
            if not isinstance(row, Mapping):
                continue
            decision = str(row.get("decision", "")).upper()
            status = str(row.get("status", "")).upper()
            if decision in {"KILL", "FALSIFIED", "REJECT", "SCOOPED", "BLOCKED"}:
                reason = row.get("kill_reason") or row.get("findings") or row.get("notes")
                if not reason:
                    reason = "; ".join(str(x) for x in row.get("evidence", [])[:3])
                return str(row.get("attack_vector") or "FALSIFICATION_MATRIX"), str(reason or f"Adversarial vector returned {decision}.")
            if status in {"BLOCKED", "FAILED", "ACCESS_FAILED"}:
                return str(row.get("attack_vector") or "FALSIFICATION_MATRIX"), str(row.get("findings") or f"Adversarial vector is {status}.")
    for gate in audit_result.get("finalist_gates", []):
        if isinstance(gate, Mapping) and str(gate.get("status", "")).upper() in {"FAIL", "BLOCKED"}:
            return f"FINALIST_GATE:{gate.get('name', 'unknown')}", str(gate.get("rationale") or f"Gate status is {gate.get('status')}.")
    return "FALSIFICATION_AUDIT", "The four-vector falsification audit did not return overall_survives=true."

def record_attempt(
    state: HypothesisLoopState, *, statement: str, mechanism_summary: str,
    target_system: str, audit_result: dict, provenance_passed: bool,
) -> HypothesisLoopState:
    """Record one candidate and transition the bounded state machine."""
    if not isinstance(state, HypothesisLoopState):
        raise TypeError("state must be a HypothesisLoopState")
    if state.status is not LoopStatus.ITERATING:
        raise ValueError(f"cannot submit to a loop in terminal state {state.status.value}")
    if len(state.attempts) >= state.max_attempts:
        raise ValueError("max_attempts has already been reached")
    for name, value in (("statement", statement), ("mechanism_summary", mechanism_summary), ("target_system", target_system)):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} must be a non-empty string")
    if not isinstance(audit_result, dict):
        raise TypeError("audit_result must be a dictionary")
    if not isinstance(provenance_passed, bool):
        raise TypeError("provenance_passed must be a boolean")
    pending = getattr(state, "_pending_attempt_details", {})
    hypothesis_id = str(pending.get("hypothesis_id", "")).strip() or f"H{len(state.attempts) + 1}_v1"
    if any(item.hypothesis_id == hypothesis_id for item in state.attempts):
        raise ValueError(f"hypothesis_id has already been submitted: {hypothesis_id}")
    survives = audit_result.get("overall_survives") is True and provenance_passed is True
    kill_stage = kill_reason = None
    if survives:
        verdict = "SURVIVED"
        state.status = LoopStatus.SURVIVED
        state.finalist_hypothesis_id = hypothesis_id
    else:
        verdict = "KILLED"
        kill_stage, kill_reason = _kill_details(audit_result, provenance_passed)
        direction = f"{mechanism_summary.strip()} [kill_stage={kill_stage}; kill_reason={kill_reason}]"
        if direction not in state.banned_directions:
            state.banned_directions.append(direction)
        state.status = (LoopStatus.EXHAUSTED if len(state.attempts) + 1 >= state.max_attempts else LoopStatus.ITERATING)
    state.attempts.append(HypothesisAttempt(
        attempt_index=len(state.attempts) + 1, hypothesis_id=hypothesis_id,
        statement=statement.strip(), mechanism_summary=mechanism_summary.strip(),
        target_system=target_system.strip(), verdict=verdict,
        kill_stage=kill_stage, kill_reason=kill_reason,
    ))
    details = dict(getattr(state, "_attempt_details", {}) or {})
    detail = dict(pending)
    detail.update({"audit_result": _jsonable(audit_result), "provenance_passed": provenance_passed})
    details[hypothesis_id] = detail
    setattr(state, "_attempt_details", details)
    if hasattr(state, "_pending_attempt_details"):
        delattr(state, "_pending_attempt_details")
    if getattr(state, "_state_path", None):
        save_loop_state(state)
    return state

def build_next_hypothesis_prompt(state: HypothesisLoopState) -> str:
    """Build a structured Agent prompt that excludes previously killed mechanisms."""
    problem = state.open_problem
    gap = getattr(state, "_gap_check_result", None) or {}
    gap_status = gap.get("status", "NOT_AVAILABLE") if isinstance(gap, Mapping) else "NOT_AVAILABLE"
    search_window = gap.get("search_window", "NOT_REPORTED") if isinstance(gap, Mapping) else "NOT_REPORTED"
    checked_dois = gap.get("checked_dois", []) if isinstance(gap, Mapping) else []
    summary = gap.get("answer_summary", "No persisted gap-check summary.") if isinstance(gap, Mapping) else "No persisted gap-check summary."
    banned = "\n".join(f"- {item}" for item in state.banned_directions) or "- None yet."
    remaining = max(0, state.max_attempts - len(state.attempts))
    return f"""# Next hypothesis proposal

## Original review-derived open problem
- Problem ID: {problem.problem_id}
- Problem: {problem.statement}
- Field context: {problem.field_context}
- Review DOI: {problem.review_doi}
- Review year: {problem.review_year}
- Review source coordinates: section={problem.provenance.section}; figure/table={problem.provenance.figure_table}
- Verbatim review excerpt: {problem.source_excerpt}

## Latest-literature gap verification
- Status: {gap_status}
- Search window: {search_window}
- Checked DOIs: {", ".join(map(str, checked_dois)) or "NOT_REPORTED"}
- Result: {summary}

## Banned directions — do not repeat
The following mechanism directions have already been falsified, scooped, blocked, or failed provenance. Do not rephrase or cosmetically rename them:
{banned}

## Proposal constraints
- Attempts used: {len(state.attempts)} / {state.max_attempts}; remaining: {remaining}.
- Propose a genuinely different causal mechanism that addresses the original problem.
- State the causal chain, assumptions, target system, and a measurable falsifiable experimental prediction.
- Identify a physical/chemical plausibility pre-check and the most decisive blank-control or limiting-case test.
- Provide DOI, section, and figure/table provenance for every literature-derived factual premise.
- Distinguish source-backed facts from new deductions. Do not invent citations or claim a search was completed when it was only planned.
- Return a compact JSON object with keys: hypothesis_id, statement, mechanism_summary, target_system, physical_precheck, falsifiable_experimental_prediction, evidence, provenance.
"""

def _escape_table(value: Any) -> str:
    return str(value or "").replace("|", "\\|").replace("\n", " ").strip()

def _format_provenance(value: Any) -> list[str]:
    rows: list[str] = []
    if isinstance(value, Mapping):
        if value.get("doi"):
            rows.append(f"DOI {value.get('doi')} — section {value.get('section', 'NOT_REPORTED')}, figure/table {value.get('figure_table', 'NOT_REPORTED')}")
        for child in value.values():
            if isinstance(child, (Mapping, list, tuple)):
                rows.extend(_format_provenance(child))
    elif isinstance(value, (list, tuple)):
        for child in value:
            rows.extend(_format_provenance(child))
    return list(dict.fromkeys(rows))


def _topic_scorecard_for(state: HypothesisLoopState, attempt: Any) -> Mapping[str, Any] | None:
    details = (getattr(state, "_attempt_details", {}) or {}).get(attempt.hypothesis_id, {})
    if not isinstance(details, Mapping):
        return None
    card = details.get("topic_scorecard")
    return card if isinstance(card, Mapping) else None


def _topic_score_total(card: Mapping[str, Any] | None) -> float:
    if not isinstance(card, Mapping):
        return -1.0
    value = card.get("weighted_total")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return -1.0
    return float(value)


def _topic_dimension_score(card: Mapping[str, Any] | None, dimension_name: str, direct_key: str) -> float:
    if not isinstance(card, Mapping):
        return -1.0
    direct = card.get(direct_key)
    if isinstance(direct, (int, float)) and not isinstance(direct, bool):
        return float(direct)
    wanted = "".join(character for character in dimension_name.casefold() if character.isalnum())
    dimensions = card.get("dimensions", [])
    if isinstance(dimensions, list):
        for dimension in dimensions:
            if not isinstance(dimension, Mapping):
                continue
            actual = "".join(
                character for character in str(dimension.get("name", "")).casefold()
                if character.isalnum()
            )
            value = dimension.get("capped_score")
            if actual == wanted and isinstance(value, (int, float)) and not isinstance(value, bool):
                return float(value)
    return -1.0


def _hypothesis_sort_key(pair: tuple[HypothesisLoopState, Any]) -> tuple[Any, ...]:
    state, attempt = pair
    card = _topic_scorecard_for(state, attempt)
    details = (getattr(state, "_attempt_details", {}) or {}).get(attempt.hypothesis_id, {})
    scoop = details.get("scoop_audit", {}) if isinstance(details, Mapping) else {}
    scoop = scoop if isinstance(scoop, Mapping) else {}
    blindspots = scoop.get("blind_spot_dois", [])
    blindspot_count = len(blindspots) if isinstance(blindspots, list) else 0
    try:
        screened = max(0, int(scoop.get("total_candidates_screened", 0)))
    except (TypeError, ValueError, OverflowError):
        screened = 0
    return (
        _topic_score_total(card),
        _topic_dimension_score(card, "Anti-Scoop Confidence", "anti_scoop_capped_score"),
        _topic_dimension_score(card, "Novelty & Paradigm Shift", "novelty_capped_score"),
        -blindspot_count,
        screened,
        str(attempt.hypothesis_id),
    )


def _dimension_summary(card: Mapping[str, Any] | None) -> str:
    if not isinstance(card, Mapping):
        return "NOT SCORED"
    values = []
    for dimension in card.get("dimensions", []):
        if not isinstance(dimension, Mapping):
            continue
        name = str(dimension.get("name", "dimension"))
        raw = dimension.get("raw_score", "—")
        capped = dimension.get("capped_score", "—")
        score_text = str(capped) if raw == capped else f"{raw}→{capped}"
        values.append(f"{name}: {score_text}")
    return "; ".join(values) or "NOT SCORED"


def render_final_report(states: list[HypothesisLoopState]) -> str:
    """Render only survivors as finalists; rejected attempts appear only in the appendix."""
    survivors = []
    for state in states:
        if state.status is not LoopStatus.SURVIVED or not state.finalist_hypothesis_id:
            continue
        item = next((a for a in state.attempts if a.hypothesis_id == state.finalist_hypothesis_id and a.verdict == "SURVIVED"), None)
        if item is not None:
            survivors.append((state, item))
    survivors.sort(key=_hypothesis_sort_key, reverse=True)
    lines = [
        "# Final Hypotheses Report", "",
        "## 幸存选题综合评分与立项建议总览表", "",
        "| Rank | Problem ID | Hypothesis ID | Weighted total / 100 | Recommendation | Six-dimension capped scores (/5) |",
        "|---:|---|---|---:|---|---|",
    ]
    if not survivors:
        lines.extend([
            "| — | — | — | — | — | — |", "",
            "**NO_FINALIST** — no hypothesis passed both the four-vector falsification audit and the provenance gate.", "",
        ])
    else:
        for rank, (ranked_state, ranked_attempt) in enumerate(survivors, start=1):
            card = _topic_scorecard_for(ranked_state, ranked_attempt)
            total = card.get("weighted_total", "NOT SCORED") if card else "NOT SCORED"
            recommendation = card.get("recommendation", "NOT SCORED") if card else "NOT SCORED"
            dimension_summary = _dimension_summary(card)
            lines.append(
                f"| {rank} | {_escape_table(ranked_state.problem_id)} | "
                f"{_escape_table(ranked_attempt.hypothesis_id)} | {_escape_table(str(total))} | "
                f"{_escape_table(recommendation)} | {_escape_table(dimension_summary)} |"
            )
        lines.extend(["", "## Finalist Details", ""])
    for state, attempt in survivors:
        details = (getattr(state, "_attempt_details", {}) or {}).get(attempt.hypothesis_id, {})
        audit = details.get("audit_result", {}) if isinstance(details, Mapping) else {}
        lines.extend([
            f"## Finalist: {attempt.hypothesis_id}", "", "### Scientific problem", "",
            f"- Problem ID: {state.problem_id}",
            f"- Question: {state.open_problem.statement}",
            f"- Field context: {state.open_problem.field_context}",
            f"- Original review: DOI {state.open_problem.review_doi}; {state.open_problem.provenance.section}; {state.open_problem.provenance.figure_table}",
            f"- Review source excerpt: {state.open_problem.source_excerpt}", "",
            "### Surviving hypothesis", "", f"**Statement:** {attempt.statement}", "",
            f"**Mechanism:** {attempt.mechanism_summary}", "",
            f"**Target system:** {attempt.target_system}", "", "### Physical pre-check", "",
        ])
        physical = details.get("physical_precheck_summary", details.get("physical_precheck")) if isinstance(details, Mapping) else None
        if isinstance(physical, Mapping):
            lines.append(f"- Passed: {physical.get('passed', 'NOT_REPORTED')}")
            lines.append(f"- Summary: {physical.get('summary') or physical.get('reason') or 'NOT_REPORTED'}")
            for key, value in physical.items():
                if key not in {"passed", "summary", "reason"}:
                    lines.append(f"- {key}: {value}")
        else:
            lines.append(f"- {physical or 'Not supplied in the audit payload.'}")

        topic_scorecard = details.get("topic_scorecard") if isinstance(details, Mapping) else None
        if isinstance(topic_scorecard, Mapping):
            lines.extend([
                "", "### 六维选题评分卡", "",
                "| Dimension | Raw score | Capped score | Weight | Rationale | Cap reason | Evidence DOIs |",
                "|---|---:|---:|---:|---|---|---|",
            ])
            for dimension in topic_scorecard.get("dimensions", []):
                if not isinstance(dimension, Mapping):
                    continue
                evidence_dois = ", ".join(map(str, dimension.get("evidence_dois", [])))
                lines.append(
                    f"| {_escape_table(dimension.get('name'))} | "
                    f"{_escape_table(str(dimension.get('raw_score', '—')))} | "
                    f"{_escape_table(str(dimension.get('capped_score', '—')))} | "
                    f"{_escape_table(str(dimension.get('weight', '—')))} | "
                    f"{_escape_table(dimension.get('rationale'))} | "
                    f"{_escape_table(dimension.get('cap_reason') or '—')} | "
                    f"{_escape_table(evidence_dois)} |"
                )
            lines.append(
                f"**Weighted total:** {topic_scorecard.get('weighted_total', 'NOT SCORED')}/100; "
                f"**Recommendation:** {topic_scorecard.get('recommendation', 'NOT SCORED')}."
            )
            for risk in topic_scorecard.get("blocking_risks", []):
                lines.append(f"- Blocking risk: {_escape_table(risk)}")
        lines.extend(["", "### Four-dimensional falsification results", "",
                      "| Attack vector | Status | Decision | Findings / evidence |",
                      "|---|---|---|---|"])
        matrix = audit.get("matrix", []) if isinstance(audit, Mapping) else []
        by_key = {str(row.get("attack_vector")): row for row in matrix if isinstance(row, Mapping)} if isinstance(matrix, list) else {}
        for key in ATTACK_VECTOR_ORDER:
            row = by_key.get(key, {})
            evidence = "; ".join(map(str, row.get("evidence", []))) if isinstance(row, Mapping) else ""
            finding = row.get("findings", "NOT_REPORTED") if isinstance(row, Mapping) else "NOT_REPORTED"
            lines.append(f"| {key} | {_escape_table(row.get('status', 'NOT_REPORTED'))} | {_escape_table(row.get('decision', 'NOT_REPORTED'))} | {_escape_table(str(finding) + ('; ' + evidence if evidence else ''))} |")
        lines.extend(["", "### Falsifiable experimental prediction", ""])
        prediction = (details.get("experimental_prediction") or details.get("falsifiable_experimental_prediction")) if isinstance(details, Mapping) else None
        if not prediction and isinstance(audit, Mapping):
            rationales = audit.get("gate_rationales", {})
            if isinstance(rationales, Mapping):
                prediction = rationales.get("Falsifiable Prediction")
        lines.append(str(prediction or "Not explicitly supplied in the submitted audit; obtain a concrete measurable prediction before experimental use."))
        lines.extend(["", "### Complete DOI / figure-table provenance", ""])
        # Only report coordinates cited by the original review, the gap-check
        # summary, or evidence rows in the surviving audit matrix. The broad local
        # corpus is context for verification, not a bibliography to dump into prose.
        provenance_rows = _format_provenance(state.open_problem.provenance.to_dict())
        gap_result = getattr(state, "_gap_check_result", {})
        if isinstance(gap_result, Mapping):
            provenance_rows.extend(_format_provenance(gap_result.get("provenance", [])))
        if isinstance(audit, Mapping):
            matrix_rows = audit.get("matrix", [])
            if isinstance(matrix_rows, list):
                for row in matrix_rows:
                    if not isinstance(row, Mapping):
                        continue
                    provenance_rows.extend(_format_provenance(row.get("provenance", [])))
                    evidence_rows = row.get("evidence", [])
                    if isinstance(evidence_rows, Mapping):
                        evidence_rows = [evidence_rows]
                    if isinstance(evidence_rows, list):
                        for evidence in evidence_rows:
                            if isinstance(evidence, Mapping):
                                provenance_rows.extend(
                                    _format_provenance(evidence.get("provenance", {}))
                                )
        if provenance_rows:
            lines.extend(f"- {item}" for item in dict.fromkeys(provenance_rows))
        else:
            lines.append("- No additional source coordinates were returned.")
        if isinstance(gap_result, Mapping) and gap_result:
            gap_status = gap_result.get("status", "NOT_REPORTED")
            gap_window = gap_result.get("search_window", "NOT_REPORTED")
            checked_dois = ", ".join(map(str, gap_result.get("checked_dois", []) or []))
            gap_summary = gap_result.get("answer_summary", "NOT_REPORTED")
            lines.append(
                f"- Gap-check summary: status={gap_status}; window={gap_window}; "
                f"checked DOIs={checked_dois or 'NOT_REPORTED'}; summary={gap_summary}"
            )
        lines.extend(["", f"Provenance gate: {'PASS' if details.get('provenance_passed') else 'NOT_REPORTED'}", ""])
    lines.extend(["---", "", "## Appendix — rejected attempts and loop accounting", "",
                  "| Problem ID | Attempts | Final state | Elimination stage / reason |",
                  "|---|---:|---|---|"])
    for state in states:
        reasons = [f"{a.hypothesis_id}: {a.kill_stage or 'NOT_REPORTED'} — {a.kill_reason or 'NOT_REPORTED'}"
                   for a in state.attempts if a.verdict != "SURVIVED"]
        lines.append(f"| {_escape_table(state.problem_id)} | {len(state.attempts)}/{state.max_attempts} | {state.status.value} | {_escape_table('; '.join(reasons) or 'None')} |")
    lines.append("")
    return "\n".join(lines)

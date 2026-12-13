from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from find_problem.cli import main
from find_problem.hypothesis_loop import init_loop, load_loop_state, record_attempt, render_final_report
from find_problem.provenance_gate import GateReport
from find_problem.schemas import (
    ExtractedPaper, OpenProblem, PaperSection, Provenance,
)
from find_problem.topic_scorer import DIMENSION_WEIGHTS, score_topic


def _scores(hypothesis_id: str = "H-score", problem_id: str = "OP-score") -> dict:
    return {
        "hypothesis_id": hypothesis_id,
        "problem_id": problem_id,
        "scores": {name: 5 for name, _ in DIMENSION_WEIGHTS},
        "rationales": {name: f"Source-backed rationale for {name}." for name, _ in DIMENSION_WEIGHTS},
        "evidence_dois": {name: ["10.1234/example"] for name, _ in DIMENSION_WEIGHTS},
    }


def _good_scoop() -> dict:
    return {"total_candidates_screened": 42, "blind_spot_dois": []}


def _good_precheck() -> dict:
    return {
        "passed": True,
        "parameters": {
            "temperature": "298 K",
            "potential_window": "0.1–0.8 V",
            "concentration": "0.1 mol/L",
        },
    }


def _good_gates() -> list[dict]:
    return [
        {"name": "Explanatory Power", "score": 4},
        {"name": "Paradigm Shift", "score": 5},
        {"name": "Falsifiable Prediction", "score": 4},
    ]


def test_complete_high_score_topic_is_recommended():
    card = score_topic(
        _scores(),
        scoop_audit=_good_scoop(),
        physical_precheck=_good_precheck(),
        gate_results=_good_gates(),
    )
    assert card.weighted_total == 100
    assert card.recommendation == "RECOMMEND"
    assert len(card.dimensions) == 6
    assert all(item.capped_score == item.raw_score == 5 for item in card.dimensions)
    assert card.dimensions[1].weight == 0.20
    assert card.to_dict()["hypothesis_id"] == "H-score"


def test_blind_spot_forces_anti_scoop_cap_and_hold():
    scoop = _good_scoop()
    scoop["blind_spot_dois"] = ["10.1234/unread-top-k"]
    card = score_topic(
        _scores(),
        scoop_audit=scoop,
        physical_precheck=_good_precheck(),
        gate_results=_good_gates(),
    )
    anti_scoop = next(item for item in card.dimensions if item.name == "Anti-Scoop Confidence")
    assert anti_scoop.raw_score == 5
    assert anti_scoop.capped_score == 2
    assert "blind spots" in (anti_scoop.cap_reason or "")
    assert any("blind spots" in risk for risk in card.blocking_risks)
    assert card.recommendation == "HOLD"


def test_missing_blind_spot_field_is_not_treated_as_a_clean_audit():
    incomplete_scoop = {"total_candidates_screened": 42}
    card = score_topic(
        _scores(),
        scoop_audit=incomplete_scoop,
        physical_precheck=_good_precheck(),
        gate_results=_good_gates(),
    )
    anti_scoop = next(item for item in card.dimensions if item.name == "Anti-Scoop Confidence")
    assert anti_scoop.capped_score == 2
    assert "missing or invalid" in (anti_scoop.cap_reason or "")
    assert card.recommendation == "HOLD"


def test_empty_physical_precheck_is_capped_as_missing_parameters():
    card = score_topic(
        _scores(),
        scoop_audit=_good_scoop(),
        physical_precheck={"passed": True, "parameters": {}},
        gate_results=_good_gates(),
    )
    mechanism = next(item for item in card.dimensions if item.name == "Mechanistic Rigor")
    assert mechanism.capped_score == 2
    assert "no reported parameter details" in (mechanism.cap_reason or "")


def test_missing_physics_and_low_gate_c_force_objective_caps():
    card = score_topic(
        _scores(),
        scoop_audit=_good_scoop(),
        physical_precheck={"passed": True, "critical_parameter": "NOT_REPORTED"},
        gate_results=[{"name": "Gate C - Falsifiable Prediction", "score": 2}],
    )
    mechanism = next(item for item in card.dimensions if item.name == "Mechanistic Rigor")
    falsifiability = next(item for item in card.dimensions if item.name == "Falsifiability")
    assert mechanism.capped_score == 2 and mechanism.cap_reason
    assert falsifiability.capped_score == 2 and falsifiability.cap_reason
    assert card.recommendation == "CAUTION"


def _survivor(tmp_path: Path, hypothesis_id: str, weighted_total: float):
    problem = OpenProblem(
        problem_id=f"OP-{hypothesis_id}",
        statement="A source-backed unresolved scientific question.",
        field_context="test field",
        review_doi="10.1234/review",
        review_year=2025,
        provenance=Provenance("10.1234/review", "Outlook", "Figure 1"),
        source_excerpt="The underlying mechanism remains unresolved.",
    )
    state = init_loop(problem, state_path=tmp_path / f"{hypothesis_id}.loop.json")
    state._pending_attempt_details = {
        "hypothesis_id": hypothesis_id,
        "topic_scorecard": {
            "hypothesis_id": hypothesis_id,
            "problem_id": problem.problem_id,
            "weighted_total": weighted_total,
            "recommendation": "RECOMMEND" if weighted_total >= 80 else "CAUTION",
            "dimensions": [],
            "blocking_risks": [],
        },
    }
    return record_attempt(
        state,
        statement=f"Candidate {hypothesis_id}.",
        mechanism_summary="An independently testable causal mechanism.",
        target_system="test system",
        audit_result={"overall_survives": True},
        provenance_passed=True,
    )


def test_final_report_ranks_survivors_by_weighted_total(tmp_path):
    low = _survivor(tmp_path, "H-low", 72.5)
    high = _survivor(tmp_path, "H-high", 94.0)
    report = render_final_report([low, high])
    assert "幸存选题综合评分与立项建议总览表" in report
    assert report.index("| 1 | OP-H-high | H-high | 94.0 |") < report.index("| 2 | OP-H-low | H-low | 72.5 |")
    assert report.index("## Finalist: H-high") < report.index("## Finalist: H-low")


def test_loop_submit_accepts_topic_scores_and_persists_scorecard(tmp_path, monkeypatch):
    import find_problem.falsification_engine as falsification_module
    import find_problem.provenance_gate as gate_module

    problem = OpenProblem(
        problem_id="OP-cli-score",
        statement="A review-derived unresolved scientific question.",
        field_context="test field",
        review_doi="10.1234/review-cli",
        review_year=2025,
        provenance=Provenance("10.1234/review-cli", "Outlook", "Figure 2"),
        source_excerpt="The mechanism remains unresolved in the cited review.",
    )
    state_path = tmp_path / "loop.json"
    init_loop(problem, state_path=state_path)

    doi = "10.1234/evidence-cli"
    paper = ExtractedPaper(
        doi=doi,
        sections=[PaperSection(
            "Results", "The observed response is measurable.",
            Provenance(doi, "Results", "Figure 1"),
        )],
    )
    paper_path = tmp_path / "paper.json"
    paper_path.write_text(json.dumps(paper.to_dict()), encoding="utf-8")
    findings_path = tmp_path / "findings.json"
    findings_path.write_text(json.dumps({
        "findings": {},
        "physical_precheck": _good_precheck(),
    }), encoding="utf-8")
    gate_scores_path = tmp_path / "gate-scores.json"
    gate_scores_path.write_text(json.dumps({"scores": {}}), encoding="utf-8")
    scoop_path = tmp_path / "scoop.json"
    scoop_path.write_text(json.dumps({
        "hypothesis_id": "H-cli-score",
        "total_candidates_screened": 45,
        "blind_spot_dois": [],
        "queries_executed": ["query one", "query two", "query three", "query four"],
    }), encoding="utf-8")
    topic_scores_path = tmp_path / "topic-scores.json"
    topic_scores_path.write_text(json.dumps(_scores("H-cli-score", problem.problem_id)), encoding="utf-8")

    class Matrix:
        def to_dict(self):
            return {
                "overall_survives": True,
                "matrix": [],
                "finalist_gates": _good_gates(),
            }

    monkeypatch.setattr(falsification_module, "run_falsification_audit", lambda *args, **kwargs: Matrix())
    monkeypatch.setattr(gate_module, "verify_open_problem", lambda *args, **kwargs: GateReport(True, []))
    monkeypatch.setattr(gate_module, "verify_hypothesis_evidence", lambda *args, **kwargs: GateReport(True, []))
    monkeypatch.setattr(gate_module, "verify_scoop_audit", lambda *args, **kwargs: GateReport(True, []))

    result = main([
        "loop", "submit",
        "--state", str(state_path),
        "--hypothesis-id", "H-cli-score",
        "--claim", "A measurable response follows the proposed causal mechanism.",
        "--mechanism", "A source-backed causal pathway.",
        "--target-system", "test system",
        "--extracted-paper", str(paper_path),
        "--findings", str(findings_path),
        "--gate-scores", str(gate_scores_path),
        "--scoop-audit", str(scoop_path),
        "--topic-scores", str(topic_scores_path),
    ])
    assert result == 0
    saved = load_loop_state(state_path)
    card = saved._attempt_details["H-cli-score"]["topic_scorecard"]
    assert card["weighted_total"] == 100
    assert card["recommendation"] == "RECOMMEND"



def test_triaged_non_competing_entries_do_not_cap_anti_scoop_score():
    scoop = {
        "total_candidates_screened": 42,
        "blind_spot_dois": [],
        "triaged_non_competing": [
            {"doi": "10.1234/math-method", "year": 2018,
             "category": "background_theory",
             "reason": "Early general mathematical method, not the target system."},
            {"doi": "10.1234/jmcms", "year": 2026,
             "category": "off_domain",
             "reason": "Journal and subject area are outside the target discipline."},
        ],
    }
    card = score_topic(
        _scores(), scoop_audit=scoop,
        physical_precheck=_good_precheck(), gate_results=_good_gates(),
    )
    anti_scoop = next(
        item for item in card.dimensions if item.name == "Anti-Scoop Confidence"
    )
    assert anti_scoop.capped_score == 5
    assert anti_scoop.cap_reason is None
    assert card.weighted_total == 100
    assert card.recommendation == "RECOMMEND"

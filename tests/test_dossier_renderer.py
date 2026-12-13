from __future__ import annotations

from find_problem.dossier_renderer import render_research_dossier
from find_problem.hypothesis_loop import init_loop, record_attempt, render_final_report
from find_problem.schemas import OpenProblem, Provenance


def _narrative(doi: str) -> dict:
    claim = [{"text": "A source-backed field bottleneck exists.", "dois": [doi]}]
    return {
        "background": claim,
        "state_of_the_art": {
            "summary": [{"text": "Recent work has improved the method but left a causal gap.", "dois": [doi]}],
            "prior_works": [{
                "doi": doi,
                "approach": "Operando measurement under controlled cycling.",
                "key_finding": "The response depends on operating conditions.",
                "limitation": "The rate-limiting mechanism was not isolated.",
            }],
        },
        "innovation": [{"text": "The proposed mechanism separates bulk and surface contributions.", "dois": [doi]}],
        "significance": [{"text": "The result could establish a transferable causal descriptor.", "dois": [doi]}],
        "verification_plan": [{
            "step": "Calculate and measure the rate-limiting pathway.",
            "software_method": "DFT plus kinetic modelling",
            "control_design": "Pristine, defect-rich and blank controls",
            "milestone": "Converged energy barriers and validated rate trend",
            "falsification_threshold": "Reject if the predicted barrier shift is below 0.10 eV.",
            "dois": [doi],
        }],
    }


def _state(tmp_path, hypothesis_id: str, score: float):
    doi = "10.1234/review-dossier"
    problem = OpenProblem(
        problem_id=f"OP-{hypothesis_id}",
        statement="A source-backed unresolved research question.",
        field_context="electrochemical energy storage",
        review_doi=doi,
        review_year=2025,
        provenance=Provenance(doi, "Outlook", "Figure 2"),
        source_excerpt="The dominant mechanism under practical operation remains unresolved.",
    )
    state = init_loop(problem, state_path=tmp_path / f"{hypothesis_id}.loop.json")
    state._pending_attempt_details = {
        "hypothesis_id": hypothesis_id,
        "topic_scorecard": {
            "weighted_total": score,
            "recommendation": "RECOMMEND" if score >= 80 else "HOLD",
            "dimensions": [
                {"name": f"Dimension {index}", "raw_score": 5, "capped_score": 5 if score >= 80 else 3,
                 "weight": 1 / 6, "rationale": "Source-backed rationale", "evidence_dois": [doi]}
                for index in range(1, 7)
            ],
            "blocking_risks": [],
        },
        "proposal_narrative": _narrative(doi),
        "physical_precheck_summary": {
            "passed": True,
            "summary": "Energetic and timescale estimates are within the stated operating window.",
            "parameters": {"barrier": "0.42 eV", "timescale": "seconds"},
        },
        "scoop_audit": {
            "total_candidates_screened": 45,
            "preprint_candidates_screened": 8,
            "coverage_sufficient": True,
            "queries_executed": ["q1", "q2", "q3", "q4"],
            "nearest_competitors": [{
                "doi": "10.1234/competitor",
                "title": "A close prior-art study",
                "fulltext_status": "OK",
                "overlap_summary": "Shares the target material but not the proposed mechanism.",
                "key_difference": "No bulk-defect kinetic pathway was tested.",
            }],
            "blind_spot_dois": ["10.1234/unread-paywalled"],
        },
        "experimental_prediction": "The normalized rate changes by at least 20% under isotope substitution.",
    }
    return record_attempt(
        state,
        statement=f"Candidate {hypothesis_id} tests a new causal mechanism.",
        mechanism_summary="A defect-mediated transport mechanism.",
        target_system="operating electrode",
        audit_result={
            "overall_survives": True,
            "matrix": [{
                "attack_vector": "direct_counterexamples",
                "provenance": [{
                    "doi": doi, "section": "Results", "figure_table": "Figure 1"
                }],
                "evidence": [{
                    "provenance": {"doi": doi, "section": "Results", "figure_table": "Figure 1"}
                }],
            }],
            "provenance_report": {"passed": True},
        },
        provenance_passed=True,
    )


def test_dossier_contains_all_sections_and_explicit_blind_spots(tmp_path):
    state = _state(tmp_path, "H-dossier", 94.0)
    report = render_research_dossier([state])
    for section in (
        "## Executive Summary",
        "## 一、选题背景与原始综述锚点",
        "## 二、当前研究进展与局限总结",
        "## 三、科学假设与核心创新点",
        "## 四、研究意义",
        "## 五、验证路线与可证伪判据",
        "## 六、全方位防撞车审计与最接近竞品对比",
        "## 七、完整文献溯源表",
        "## 精简附录：被淘汰假设的死因统计",
    ):
        assert section in report
    assert "10.1234/unread-paywalled" in report
    assert "🔴" in report
    assert "NOT_REPORTED" in report


def test_dossier_ranks_by_topic_weighted_total(tmp_path):
    low = _state(tmp_path, "H-low", 68.0)
    high = _state(tmp_path, "H-high", 96.5)
    report = render_research_dossier([low, high])
    first = report.index("| 1 | OP-H-high | H-high |")
    second = report.index("| 2 | OP-H-low | H-low |")
    assert first < second
    assert report.index("# Dossier 1: H-high") < report.index("# Dossier 2: H-low")


def test_dossier_truncates_topk_and_sota_comparison_cells(tmp_path):
    state = _state(tmp_path, "H-long-cells", 88.0)
    details = state._attempt_details["H-long-cells"]
    competitor = details["scoop_audit"]["nearest_competitors"][0]
    competitor["title"] = "T" * 500
    competitor["overlap_summary"] = "O" * 700
    competitor["key_difference"] = "D" * 800
    prior_work = details["proposal_narrative"]["state_of_the_art"]["prior_works"][0]
    prior_work["title"] = "S" * 500
    prior_work["approach"] = "A" * 400
    prior_work["key_finding"] = "F" * 400
    prior_work["limitation"] = "L" * 500

    report = render_research_dossier([state])
    competitor_line = next(line for line in report.splitlines() if "| 10.1234/competitor |" in line)
    competitor_cells = [cell.strip() for cell in competitor_line.split("|")]
    assert len(competitor_cells[2]) <= 120
    assert len(competitor_cells[4]) <= 160
    assert len(competitor_cells[5]) <= 180

    sota_line = next(line for line in report.splitlines() if "| 10.1234/review-dossier |" in line and "operando" not in line)
    sota_cells = [cell.strip() for cell in sota_line.split("|")]
    assert len(sota_cells[2]) <= 120
    assert len(sota_cells[3]) <= 160
    assert len(sota_cells[4]) <= 180


def _set_tie_break_fields(state, hypothesis_id, *, anti, novelty, blind_spots, screened):
    details = state._attempt_details[hypothesis_id]
    card = details["topic_scorecard"]
    card["dimensions"][0]["name"] = "Novelty & Paradigm Shift"
    card["dimensions"][0]["capped_score"] = novelty
    card["dimensions"][1]["name"] = "Anti-Scoop Confidence"
    card["dimensions"][1]["capped_score"] = anti
    details["scoop_audit"]["blind_spot_dois"] = [
        f"10.9999/blind-{index}" for index in range(blind_spots)
    ]
    details["scoop_audit"]["total_candidates_screened"] = screened


def test_dossier_and_final_report_use_full_deterministic_tie_break_rule(tmp_path):
    specifications = [
        ("H-anti", 5, 1, 9, 1),
        ("H-novelty", 4, 5, 0, 100),
        ("H-few-blind", 4, 4, 0, 1),
        ("H-more-candidates", 4, 4, 1, 100),
        ("H-zeta", 4, 4, 1, 50),
        ("H-alpha", 4, 4, 1, 50),
    ]
    states = []
    for hypothesis_id, anti, novelty, blind_spots, screened in specifications:
        state = _state(tmp_path, hypothesis_id, 80.0)
        _set_tie_break_fields(
            state, hypothesis_id, anti=anti, novelty=novelty,
            blind_spots=blind_spots, screened=screened,
        )
        states.append(state)

    dossier = render_research_dossier(states)
    final_report = render_final_report(states)
    expected = [item[0] for item in specifications]
    for report in (dossier, final_report):
        positions = [report.index(f"| {rank} | OP-{hypothesis_id} | {hypothesis_id} |")
                     for rank, hypothesis_id in enumerate(expected, start=1)]
        assert positions == sorted(positions)
    assert "盲区更少者" in dossier


def test_dossier_marks_missing_narrative_instead_of_fabricating(tmp_path):
    state = _state(tmp_path, "H-no-narrative", 75.0)
    state._attempt_details["H-no-narrative"]["proposal_narrative"] = None
    report = render_research_dossier([state])
    assert "NOT_REPORTED" in report


def test_proposal_narrative_rejects_uncited_factual_claims():
    from find_problem.schemas import ProposalNarrative

    payload = _narrative("10.1234/example")
    payload["background"] = [{"text": "An uncited assertion.", "dois": []}]
    try:
        ProposalNarrative.from_dict(payload)
    except ValueError as exc:
        assert "DOI list" in str(exc)
    else:
        raise AssertionError("uncited factual claims must be rejected")



def test_dossier_lists_triaged_non_competing_count_and_reasons(tmp_path):
    state = _state(tmp_path, "H-triaged", 88.0)
    state._attempt_details["H-triaged"]["scoop_audit"]["blind_spot_dois"] = []
    state._attempt_details["H-triaged"]["scoop_audit"]["triaged_non_competing"] = [
        {"doi": "10.1234/math-background", "year": 2017,
         "category": "background_theory",
         "reason": "Early general mathematical method; no target-system overlap."},
        {"doi": "10.1234/jmcms", "year": 2026,
         "category": "off_domain",
         "reason": "JMCMS is outside the chemistry/materials/physics scope."},
    ]
    report = render_research_dossier([state])
    assert "经标题+摘要审计排除的非直接竞品/早期背景方法论文：** 2 项" in report
    assert "10.1234/math-background" in report
    assert "Early general mathematical method; no target-system overlap." in report
    assert "10.1234/jmcms" in report
    assert "JMCMS is outside the chemistry/materials/physics scope." in report

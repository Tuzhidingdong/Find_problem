import json
from pathlib import Path

from find_problem.hypothesis_loop import (
    build_next_hypothesis_prompt,
    init_loop,
    load_loop_state,
    record_attempt,
    render_final_report,
)
from find_problem.provenance_gate import verify_open_problem, verify_hypothesis_evidence
from find_problem.schemas import (
    ExtractedPaper, GapCheckResult, LoopStatus, OpenProblem, PaperSection,
    Provenance, ResolutionStatus,
)


def _problem_and_sources():
    review_doi = "10.1000/review-loop"
    latest_doi = "10.1000/latest-loop"
    review_prov = Provenance(review_doi, "Outlook", "Figure 2")
    excerpt = "The origin of long-term degradation remains unresolved under practical cycling."
    problem = OpenProblem(
        problem_id="OP-loop-test",
        statement=excerpt,
        field_context="battery degradation",
        review_doi=review_doi,
        review_year=2022,
        provenance=review_prov,
        source_excerpt=excerpt,
    )
    review = ExtractedPaper(
        doi=review_doi,
        sections=[PaperSection("Outlook", "Prior context. " + excerpt, review_prov)],
    )
    latest_prov = Provenance(latest_doi, "Results", "Figure 1")
    latest = ExtractedPaper(
        doi=latest_doi,
        sections=[PaperSection(
            "Results",
            "The latest study reports a measurable degradation trend but does not resolve its origin.",
            latest_prov,
        )],
    )
    gap = GapCheckResult(
        problem_id=problem.problem_id,
        status=ResolutionStatus.UNRESOLVED,
        search_window="2022-2026",
        checked_dois=[latest_doi],
        answer_summary="The checked post-review paper does not resolve the stated mechanism.",
        provenance=[],
    )
    return problem, review, latest, gap


def _surviving_audit():
    return {
        "overall_survives": True,
        "matrix": [
            {
                "attack_vector": key,
                "status": "REVIEWED",
                "decision": "NO_KILL",
                "findings": f"No disqualifying evidence in {key}.",
                "evidence": [f"Checked {key} evidence."],
                "provenance": [{
                    "doi": "10.1000/hypothesis",
                    "section": "Results",
                    "figure_table": "Figure 1",
                }],
            }
            for key in (
                "direct_counterexamples",
                "blank_controls_and_extreme_limits",
                "adjacent_field_prior_art",
                "recent_theoretical_scoops",
            )
        ],
        "finalist_gates": [
            {"name": name, "score": 4, "maximum": 5, "passed": True, "status": "PASS",
             "rationale": "Evidence supports the gate."}
            for name in ("Explanatory Power", "Paradigm Shift", "Falsifiable Prediction")
        ],
    }


def test_init_record_failure_prompt_and_reload_round_trip(tmp_path):
    problem, review, latest, gap = _problem_and_sources()
    path = tmp_path / "loops" / "OP-loop-test.loop.json"
    state = init_loop(problem, max_attempts=2, state_path=path)
    state._review_paper = review.to_dict()
    state._recent_papers = [latest.to_dict()]
    state._gap_check_result = gap.to_dict()

    state._pending_attempt_details = {"hypothesis_id": "H1_v1"}
    state = record_attempt(
        state,
        statement="A surface-only adsorption mechanism explains the degradation.",
        mechanism_summary="Surface adsorption is the dominant degradation pathway.",
        target_system="battery electrode",
        audit_result={
            "overall_survives": False,
            "matrix": [{
                "attack_vector": "blank_controls_and_extreme_limits",
                "status": "REVIEWED",
                "decision": "FALSIFIED",
                "findings": "The blank control reproduces the measured signal.",
            }],
        },
        provenance_passed=True,
    )
    assert state.status is LoopStatus.ITERATING
    assert "blank_controls_and_extreme_limits" in state.attempts[0].kill_stage
    assert any("Surface adsorption" in item and "blank control" in item.lower()
               for item in state.banned_directions)

    reloaded = load_loop_state(path)
    prompt = build_next_hypothesis_prompt(reloaded)
    assert problem.source_excerpt in prompt
    assert problem.review_doi in prompt
    assert "Surface adsorption" in prompt
    assert "do not repeat" in prompt.lower()
    assert reloaded._gap_check_result["status"] == "UNRESOLVED"


def test_only_overall_audit_and_provenance_pass_can_survive(tmp_path):
    problem, _, _, _ = _problem_and_sources()
    state = init_loop(problem, state_path=tmp_path / "state.json")
    state._pending_attempt_details = {"hypothesis_id": "H1_v1"}
    state = record_attempt(
        state, statement="candidate", mechanism_summary="mechanism", target_system="system",
        audit_result={"overall_survives": True}, provenance_passed=False,
    )
    assert state.status is LoopStatus.ITERATING
    assert state.attempts[0].kill_stage == "PROVENANCE_GATE"
    assert state.finalist_hypothesis_id is None

    state._pending_attempt_details = {"hypothesis_id": "H1_v2"}
    state = record_attempt(
        state, statement="candidate v2", mechanism_summary="different mechanism",
        target_system="system", audit_result=_surviving_audit(), provenance_passed=True,
    )
    assert state.status is LoopStatus.SURVIVED
    assert state.finalist_hypothesis_id == "H1_v2"


def test_max_attempts_transitions_to_exhausted(tmp_path):
    problem, _, _, _ = _problem_and_sources()
    state = init_loop(problem, max_attempts=1, state_path=tmp_path / "state.json")
    state._pending_attempt_details = {"hypothesis_id": "H1_v1"}
    state = record_attempt(
        state, statement="candidate", mechanism_summary="failed mechanism",
        target_system="system", audit_result={"overall_survives": False},
        provenance_passed=True,
    )
    assert state.status is LoopStatus.EXHAUSTED
    assert len(state.attempts) == 1


def test_survivor_report_excludes_killed_candidates_from_finalist_body(tmp_path):
    problem, _, _, _ = _problem_and_sources()
    state = init_loop(problem, max_attempts=2, state_path=tmp_path / "state.json")
    state._pending_attempt_details = {"hypothesis_id": "H1_v1"}
    state = record_attempt(
        state, statement="v1 claim", mechanism_summary="surface adsorption",
        target_system="system",
        audit_result={"overall_survives": False, "matrix": [{
            "attack_vector": "blank_controls_and_extreme_limits",
            "decision": "FALSIFIED", "findings": "Blank control reproduces effect.",
        }]},
        provenance_passed=True,
    )
    state._pending_attempt_details = {
        "hypothesis_id": "H1_v2",
        "physical_precheck_summary": {"passed": True, "summary": "Energetically plausible."},
        "experimental_prediction": "The isotope-labelled control shifts the rate by 20%.",
        "provenance_report": {"passed": True, "corpus_dois": ["10.1000/hypothesis"]},
    }
    state = record_attempt(
        state, statement="v2 claim", mechanism_summary="bulk defect-mediated transport",
        target_system="system", audit_result=_surviving_audit(), provenance_passed=True,
    )
    report = render_final_report([state])
    assert "## Finalist: H1_v2" in report
    assert "## Finalist: H1_v1" not in report
    assert "Energetically plausible" in report
    assert "isotope-labelled control" in report
    assert "10.1000/hypothesis" in report
    assert "H1_v1" in report  # Rejected history remains in the compact appendix.
    assert "Blank control reproduces effect" in report


def test_report_emits_no_finalist_when_all_loops_are_rejected(tmp_path):
    problem, _, _, _ = _problem_and_sources()
    state = init_loop(problem, state_path=tmp_path / "state.json")
    report = render_final_report([state])
    assert "NO_FINALIST" in report
    assert "| OP-loop-test | 0/3 | ITERATING | None |" in report


def test_open_problem_gate_checks_review_excerpt_and_latest_checked_doi():
    problem, review, latest, gap = _problem_and_sources()
    report = verify_open_problem(problem, gap, review, [latest])
    assert report.passed

    fabricated = OpenProblem(
        problem_id=problem.problem_id,
        statement=problem.statement,
        field_context=problem.field_context,
        review_doi=problem.review_doi,
        review_year=problem.review_year,
        provenance=problem.provenance,
        source_excerpt="This fabricated review sentence is not in the source.",
    )
    rejected = verify_open_problem(fabricated, gap, review, [latest])
    assert not rejected.passed
    assert any(item.code == "REVIEW_EXCERPT_NOT_VERIFIED" for item in rejected.violations)


def test_hypothesis_evidence_gate_requires_all_four_verified_source_vectors():
    doi = "10.1000/hypothesis"
    paper = ExtractedPaper(
        doi=doi,
        sections=[PaperSection(
            "Results", "The measured response increases under the tested condition.",
            Provenance(doi, "Results", "Figure 1"),
        )],
    )
    quote = "The measured response increases under the tested condition."
    provenance = {"doi": doi, "section": "Results", "figure_table": "Figure 1"}
    findings = {
        key: {
            "status": "REVIEWED", "search_date": "2026-12-12",
            "sources": ["Crossref"], "inspected_records": [doi],
            "access_status": "OK", "decision": "NO_KILL",
            "counter_evidence_checked": "Compared the closest prior-art source with this mechanism and scope.",
            "evidence": [{"claim": quote, "source_excerpt": quote, "provenance": provenance}],
            "provenance": [provenance],
        }
        for key in (
            "direct_counterexamples",
            "blank_controls_and_extreme_limits",
            "adjacent_field_prior_art",
            "recent_theoretical_scoops",
        )
    }
    assert verify_hypothesis_evidence(findings, [paper]).passed
    del findings["blank_controls_and_extreme_limits"]
    assert not verify_hypothesis_evidence(findings, [paper]).passed



def test_load_loop_state_accepts_utf8_bom_json(tmp_path):
    problem, _, _, _ = _problem_and_sources()
    path = tmp_path / "bom-state.json"
    state = init_loop(problem, state_path=path)
    path.write_text("\ufeff" + json.dumps(state.to_dict()), encoding="utf-8")
    restored = load_loop_state(path)
    assert restored.problem_id == problem.problem_id


def test_finalist_provenance_excludes_unused_corpus_coordinates(tmp_path):
    problem, _, _, _ = _problem_and_sources()
    state = init_loop(problem, state_path=tmp_path / "compact-report.json")
    state._pending_attempt_details = {"hypothesis_id": "H-compact"}
    state = record_attempt(
        state,
        statement="A verifiable mechanism.",
        mechanism_summary="A source-backed causal mechanism.",
        target_system="the test system",
        audit_result=_surviving_audit(),
        provenance_passed=True,
    )
    state._gap_check_result = {
        "status": "UNRESOLVED",
        "search_window": "2022-2026",
        "checked_dois": ["10.1000/gap-summary"],
        "answer_summary": "The checked later papers do not resolve the review question.",
        "provenance": [{
            "doi": "10.1000/gap-summary",
            "section": "Results",
            "figure_table": "Table 3",
        }],
    }
    state._recent_papers = [
        ExtractedPaper(
            doi=f"10.9999/unused-{index}",
            sections=[PaperSection(
                "Supplementary Results",
                "A coordinate that was not cited by the finalist.",
                Provenance(f"10.9999/unused-{index}", "Supplementary Results", "Figure S1"),
            )],
        ).to_dict()
        for index in range(80)
    ]

    report = render_final_report([state])
    assert "DOI 10.1000/review-loop" in report
    assert "DOI 10.1000/hypothesis" in report
    assert "DOI 10.1000/gap-summary" in report
    assert "Gap-check summary:" in report
    assert "10.9999/unused-" not in report
    assert len(report) < 6000


def test_review_doi_only_adversarial_vectors_are_rejected_as_self_citation():
    problem, review, _, _ = _problem_and_sources()
    external_doi = "10.1000/independent-adversarial"
    external_one = Provenance(external_doi, "Results", "Figure 1")
    external_two = Provenance(external_doi, "Discussion", "Figure 2")
    external = ExtractedPaper(
        doi=external_doi,
        sections=[
            PaperSection("Results", "An independent control shows no matching effect.", external_one),
            PaperSection("Discussion", "The adjacent method has a distinct operating regime.", external_two),
        ],
    )
    review_excerpt = review.sections[0].text
    findings = {}
    for vector in (
        "direct_counterexamples",
        "blank_controls_and_extreme_limits",
        "adjacent_field_prior_art",
        "recent_theoretical_scoops",
    ):
        if vector in {"direct_counterexamples", "recent_theoretical_scoops"}:
            source, excerpt = problem.provenance, review_excerpt
        elif vector == "blank_controls_and_extreme_limits":
            source, excerpt = external_one, "An independent control shows no matching effect."
        else:
            source, excerpt = external_two, "The adjacent method has a distinct operating regime."
        findings[vector] = {
            "status": "REVIEWED",
            "search_date": "2026-12-12",
            "sources": ["OpenAlex"],
            "inspected_records": [source.doi],
            "access_status": "OK",
            "decision": "NO_KILL",
            "findings": f"Reviewed {vector}; no kill result was recorded.",
            "counter_evidence_checked": "Compared the nearest inspected record with the proposed mechanism and scope.",
            "evidence": [{
                "claim": excerpt,
                "source_excerpt": excerpt,
                "provenance": source.to_dict(),
            }],
            "provenance": [source.to_dict()],
        }

    # An unrelated external DOI in the parallel provenance array must not count as
    # a cited independent source when the evidence item itself cites only the review.
    for vector in ("direct_counterexamples", "recent_theoretical_scoops"):
        findings[vector]["provenance"].append(external_one.to_dict())

    report = verify_hypothesis_evidence(
        findings, [review, external], review_doi=problem.review_doi,
    )
    assert not report.passed
    assert "SELF_CITATION_ONLY_ADVERSARIAL" in {
        item.code for item in report.violations
    }


def test_no_kill_requires_counter_evidence_checked_or_explicit_prior_art_reason():
    problem, _, _, _ = _problem_and_sources()
    external_doi = "10.1000/no-kill-check"
    source = Provenance(external_doi, "Results", "Figure 1")
    excerpt = "The independent study measures a distinct degradation pathway."
    paper = ExtractedPaper(
        doi=external_doi, sections=[PaperSection("Results", excerpt, source)]
    )
    findings = {}
    for vector in (
        "direct_counterexamples",
        "blank_controls_and_extreme_limits",
        "adjacent_field_prior_art",
        "recent_theoretical_scoops",
    ):
        findings[vector] = {
            "status": "REVIEWED",
            "search_date": "2026-12-12",
            "sources": ["OpenAlex"],
            "inspected_records": [external_doi],
            "access_status": "OK",
            "decision": "NO_KILL",
            "findings": "No disqualifying evidence found.",
            "evidence": [{
                "claim": excerpt,
                "source_excerpt": excerpt,
                "provenance": source.to_dict(),
            }],
            "provenance": [source.to_dict()],
        }
    report = verify_hypothesis_evidence(
        findings, [paper], review_doi=problem.review_doi,
    )
    assert not report.passed
    assert "NO_KILL_WITHOUT_COUNTER_EVIDENCE" in {
        item.code for item in report.violations
    }

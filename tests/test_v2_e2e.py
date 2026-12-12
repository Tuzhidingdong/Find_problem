import json
from pathlib import Path

from find_problem.cli import main
from find_problem.schemas import (
    ExtractedPaper, GapCheckResult, OpenProblem, PaperSection, Provenance,
    ResolutionStatus,
)


VECTORS = (
    "direct_counterexamples",
    "blank_controls_and_extreme_limits",
    "adjacent_field_prior_art",
    "recent_theoretical_scoops",
)


def _write(path: Path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _fixtures(tmp_path):
    review_doi = "10.2000/review"
    latest_doi = "10.2000/latest"
    review_source = Provenance(review_doi, "Outlook", "Figure 2")
    review_excerpt = "The cause of long-term degradation under practical cycling remains unknown."
    problem = OpenProblem(
        problem_id="OP-e2e",
        statement=review_excerpt,
        field_context="electrochemical energy storage",
        review_doi=review_doi,
        review_year=2022,
        provenance=review_source,
        source_excerpt=review_excerpt,
    )
    review_paper = ExtractedPaper(
        doi=review_doi,
        sections=[PaperSection("Outlook", "Open question: " + review_excerpt, review_source)],
    )
    latest_source = Provenance(latest_doi, "Results", "Figure 1")
    latest_paper = ExtractedPaper(
        doi=latest_doi,
        sections=[PaperSection(
            "Results", "A recent study reports capacity loss but does not identify the causal pathway.",
            latest_source,
        )],
    )
    gap = GapCheckResult(
        problem_id=problem.problem_id,
        status=ResolutionStatus.UNRESOLVED,
        search_window="2022-2026",
        checked_dois=[latest_doi],
        answer_summary="No verified post-review paper resolves the original question.",
        provenance=[],
    )

    hypothesis_doi = "10.2000/hypothesis"
    evidence_rows = []
    hypothesis_sections = []
    for index, vector in enumerate(VECTORS, start=1):
        quote = f"Source-backed observation {index}: the measured response is reproducible."
        source = Provenance(hypothesis_doi, "Results", f"Figure {index}")
        hypothesis_sections.append(PaperSection("Results", quote, source))
        evidence_rows.append({
            "claim": quote,
            "source_excerpt": quote,
            "provenance": source.to_dict(),
        })
    hypothesis_paper = ExtractedPaper(doi=hypothesis_doi, sections=hypothesis_sections)

    findings = {
        vector: {
            "status": "REVIEWED",
            "search_date": "2026-12-12",
            "sources": ["Crossref", "OpenAlex"],
            "inspected_records": [hypothesis_doi],
            "findings": f"Inspected evidence for {vector}; no contradictory mechanism found.",
            "evidence": [evidence_rows[index]],
            "provenance": [evidence_rows[index]["provenance"]],
            "access_status": "OK",
            "decision": "NO_KILL",
            "counter_evidence_checked": (
                "Inspected the closest prior-art record and compared its mechanism, "
                "conditions, and predictions with this hypothesis."
            ),
        }
        for index, vector in enumerate(VECTORS)
    }
    scores = {
        "scores": {
            "Explanatory Power": 4,
            "Paradigm Shift": 4,
            "Falsifiable Prediction": 5,
        },
        "rationales": {
            "Explanatory Power": "One causal model explains the observed trend.",
            "Paradigm Shift": "The mechanism supplies a distinct causal account.",
            "Falsifiable Prediction": "A quantitative isotope-control prediction is testable.",
        },
        "evidence": {
            "Explanatory Power": ["Reconciles the observed trend and limits."],
            "Paradigm Shift": ["Distinguishes the mechanism from prior models."],
            "Falsifiable Prediction": ["Predicts a measurable isotope-control response."],
        },
        "physical_precheck": {
            "passed": True,
            "summary": "The proposed defect-mediated pathway is energetically plausible.",
        },
        "falsifiable_experimental_prediction": (
            "An isotope-labelled blank control will reduce the normalized rate by 20%."
        ),
    }
    return problem, review_paper, latest_paper, gap, hypothesis_paper, findings, scores


def test_e2e_blank_control_kills_v1_and_v2_is_the_only_finalist(tmp_path, capsys):
    (problem, review, latest, gap, hypothesis_paper, findings, scores) = _fixtures(tmp_path)
    gap_report = _write(tmp_path / "gap_report.json", {
        "mode": "evaluation",
        "problems": [problem.to_dict()],
        "results": [gap.to_dict()],
        "review_paper": review.to_dict(),
        "recent_papers": [latest.to_dict()],
        "fetch_results": [],
    })
    loops_dir = tmp_path / "runs" / "e2e" / "loops"

    assert main([
        "loop", "init", "--gap-report", str(gap_report),
        "--output-dir", str(loops_dir), "--max-attempts", "3",
    ]) == 0
    loop_state = loops_dir / "OP-e2e.loop.json"
    assert loop_state.is_file()

    extracted_path = _write(tmp_path / "hypothesis_paper.json", hypothesis_paper.to_dict())
    v1_findings = json.loads(json.dumps(findings))
    v1_findings["blank_controls_and_extreme_limits"]["decision"] = "FALSIFIED"
    v1_findings["blank_controls_and_extreme_limits"]["findings"] = (
        "The blank control reproduces the measured effect, disproving the causal role."
    )
    findings_path = _write(tmp_path / "v1_findings.json", {
        "findings": v1_findings,
        "physical_precheck": {"passed": True, "summary": "Basic thermodynamic plausibility passed."},
    })
    scores_path = _write(tmp_path / "gate_scores.json", scores)

    result_v1 = main([
        "loop", "submit", "--state", str(loop_state),
        "--hypothesis-id", "H1_v1",
        "--claim", "Surface adsorption is the dominant cause of the observed degradation.",
        "--mechanism", "Surface adsorption controls the degradation pathway.",
        "--target-system", "electrode under practical cycling",
        "--extracted-paper", str(extracted_path),
        "--findings", str(findings_path),
        "--gate-scores", str(scores_path),
    ])
    assert result_v1 == 1
    capsys.readouterr()
    state_after_v1 = json.loads(loop_state.read_text(encoding="utf-8"))
    assert state_after_v1["status"] == "ITERATING"
    assert len(state_after_v1["banned_directions"]) == 1
    assert "blank_controls_and_extreme_limits" in state_after_v1["banned_directions"][0]
    assert "blank control reproduces" in state_after_v1["banned_directions"][0].lower()

    v2_findings = json.loads(json.dumps(findings))
    findings_v2_path = _write(tmp_path / "v2_findings.json", {
        "findings": v2_findings,
        "physical_precheck": scores["physical_precheck"],
        "falsifiable_experimental_prediction": scores["falsifiable_experimental_prediction"],
    })
    result_v2 = main([
        "loop", "submit", "--state", str(loop_state),
        "--hypothesis-id", "H1_v2",
        "--claim", "Bulk defect-mediated transport controls the degradation pathway.",
        "--mechanism", "Bulk defect-mediated transport, distinct from surface adsorption.",
        "--target-system", "electrode under practical cycling",
        "--extracted-paper", str(extracted_path),
        "--findings", str(findings_v2_path),
        "--gate-scores", str(scores_path),
    ])
    assert result_v2 == 0
    capsys.readouterr()
    state_after_v2 = json.loads(loop_state.read_text(encoding="utf-8"))
    assert state_after_v2["status"] == "SURVIVED"
    assert state_after_v2["finalist_hypothesis_id"] == "H1_v2"
    assert len(state_after_v2["attempts"]) == 2

    report_path = tmp_path / "runs" / "e2e" / "final_hypotheses_report.md"
    assert main([
        "report", "--loops-dir", str(loops_dir), "--output", str(report_path),
    ]) == 0
    report = report_path.read_text(encoding="utf-8")
    assert "## Finalist: H1_v2" in report
    assert "## Finalist: H1_v1" not in report
    assert "Bulk defect-mediated transport" in report
    assert "Bulk defect-mediated transport controls" in report
    assert "blank control reproduces" in report.lower()
    assert "10.2000/hypothesis" in report
    assert "Figure 4" in report


def test_e2e_loop_init_rejects_blocked_access_gap(tmp_path, capsys):
    problem, review, latest, gap, *_ = _fixtures(tmp_path)
    blocked = GapCheckResult(
        problem_id=problem.problem_id,
        status=ResolutionStatus.BLOCKED_ACCESS,
        search_window="2022-2026",
        checked_dois=[latest.doi],
        answer_summary="All later full-text records were inaccessible.",
        provenance=[],
    )
    gap_report = _write(tmp_path / "blocked.json", {
        "mode": "evaluation",
        "problems": [problem.to_dict()],
        "results": [blocked.to_dict()],
        "review_paper": review.to_dict(),
        "recent_papers": [latest.to_dict()],
        "fetch_results": [],
    })
    result = main([
        "loop", "init", "--gap-report", str(gap_report),
        "--output-dir", str(tmp_path / "loops"),
    ])
    assert result == 1
    assert not list((tmp_path / "loops").glob("*.loop.json")) if (tmp_path / "loops").exists() else True
    capsys.readouterr()



def test_loop_submit_verifies_findings_against_multicorpus_inputs(tmp_path, capsys):
    problem, review, latest, gap, _, _, scores = _fixtures(tmp_path)
    gap_report = _write(tmp_path / "multicorpus-gap.json", {
        "mode": "evaluation",
        "problems": [problem.to_dict()],
        "results": [gap.to_dict()],
        "review_paper": review.to_dict(),
        "recent_papers": [latest.to_dict()],
        "fetch_results": [],
    })
    loops_dir = tmp_path / "multicorpus-loops"
    assert main([
        "loop", "init", "--gap-report", str(gap_report),
        "--output-dir", str(loops_dir),
    ]) == 0
    state_path = loops_dir / "OP-e2e.loop.json"

    # Each attack vector cites a different paper to prove that verification sees
    # the union, not only the first --extracted-paper argument.
    papers = []
    findings = {}
    for index, vector in enumerate(VECTORS, start=1):
        doi = f"10.3000/corpus-{index}"
        quote = f"Independent source observation {index} is reproduced under test conditions."
        provenance = Provenance(doi, "Results", f"Figure {index}")
        papers.append(ExtractedPaper(
            doi=doi,
            sections=[PaperSection("Results", quote, provenance)],
        ))
        findings[vector] = {
            "status": "REVIEWED",
            "search_date": "2026-12-12",
            "sources": ["Crossref"],
            "inspected_records": [doi],
            "findings": f"Inspected independent source for {vector}.",
            "evidence": [{
                "claim": quote,
                "source_excerpt": quote,
                "provenance": provenance.to_dict(),
            }],
            "provenance": [provenance.to_dict()],
            "access_status": "OK",
            "decision": "NO_KILL",
            "counter_evidence_checked": (
                "Inspected the closest prior-art record and compared its mechanism, "
                "conditions, and predictions with this hypothesis."
            ),
        }

    paper_a = _write(tmp_path / "paper-a.json", papers[0].to_dict())
    paper_b = _write(tmp_path / "paper-b.json", papers[1].to_dict())
    corpus_dir = tmp_path / "paper-corpus"
    _write(corpus_dir / "paper-c.json", papers[2].to_dict())
    corpus_json = _write(tmp_path / "recent_extracted_papers.json", {
        "papers": [papers[3].to_dict()],
    })
    findings_path = _write(tmp_path / "multicorpus-findings.json", {"findings": findings})
    scores_path = _write(tmp_path / "multicorpus-scores.json", scores)

    result = main([
        "loop", "submit",
        "--state", str(state_path),
        "--hypothesis-id", "H-multicorpus",
        "--claim", "Four independent source-backed findings support this mechanism.",
        "--mechanism", "A multi-source mechanism.",
        "--target-system", "the e2e test system",
        "--extracted-paper", str(paper_a),
        "--extracted-paper", str(paper_b),
        "--corpus-dir", str(corpus_dir),
        "--corpus-json", str(corpus_json),
        "--findings", str(findings_path),
        "--gate-scores", str(scores_path),
    ])
    assert result == 0
    capsys.readouterr()
    state_after = json.loads(state_path.read_text(encoding="utf-8"))
    assert state_after["status"] == "SURVIVED"
    assert state_after["finalist_hypothesis_id"] == "H-multicorpus"


def test_e2e_loop_submit_rejects_review_doi_as_only_scoop_counterexample_source(tmp_path, capsys):
    problem, review, latest, gap, hypothesis_paper, findings, scores = _fixtures(tmp_path)
    gap_report = _write(tmp_path / "gap_report.json", {
        "mode": "evaluation",
        "problems": [problem.to_dict()],
        "results": [gap.to_dict()],
        "review_paper": review.to_dict(),
        "recent_papers": [latest.to_dict()],
        "fetch_results": [],
    })
    loops_dir = tmp_path / "runs" / "self-citation" / "loops"
    assert main([
        "loop", "init", "--gap-report", str(gap_report),
        "--output-dir", str(loops_dir), "--max-attempts", "2",
    ]) == 0
    loop_state = loops_dir / "OP-e2e.loop.json"

    # The two sensitive vectors cite only the original review DOI. The other vectors
    # retain independent hypothesis-paper evidence so this isolates the self-citation rule.
    review_source = review.sections[0].provenance
    review_excerpt = review.sections[0].text
    mixed_candidate = ExtractedPaper(
        doi=hypothesis_paper.doi,
        sections=[*review.sections, *hypothesis_paper.sections],
    )
    candidate_path = _write(tmp_path / "mixed_candidate.json", mixed_candidate.to_dict())
    findings_payload = json.loads(json.dumps(findings))
    for vector in ("direct_counterexamples", "recent_theoretical_scoops"):
        findings_payload[vector]["inspected_records"] = [problem.review_doi]
        findings_payload[vector]["evidence"] = [{
            "claim": review_excerpt,
            "source_excerpt": review_excerpt,
            "provenance": review_source.to_dict(),
        }]
        findings_payload[vector]["provenance"] = [review_source.to_dict()]
    findings_path = _write(tmp_path / "self_citation_findings.json", {
        "findings": findings_payload,
        "physical_precheck": scores["physical_precheck"],
        "falsifiable_experimental_prediction": scores["falsifiable_experimental_prediction"],
    })
    scores_path = _write(tmp_path / "gate_scores.json", scores)

    result = main([
        "loop", "submit", "--state", str(loop_state),
        "--hypothesis-id", "H1_v1",
        "--claim", "Bulk defect-mediated transport controls the degradation pathway.",
        "--mechanism", "Bulk defect-mediated transport controls the degradation pathway.",
        "--target-system", "electrode under practical cycling",
        "--extracted-paper", str(candidate_path),
        "--findings", str(findings_path),
        "--gate-scores", str(scores_path),
    ])
    assert result == 1
    capsys.readouterr()
    state = json.loads(loop_state.read_text(encoding="utf-8"))
    assert "SELF_CITATION_ONLY_ADVERSARIAL" in state["attempts"][0]["kill_reason"]
    assert state["status"] == "ITERATING"

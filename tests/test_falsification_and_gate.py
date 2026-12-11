from datetime import date

import pytest

from find_problem.anomaly_miner import (
    extract_anomalies_from_paper,
    extract_quantitative_benchmarks_from_paper,
    mine_anomalies,
)
from find_problem.falsification_engine import (
    ATTACK_VECTOR_ORDER,
    build_white_space_audit_matrix,
    generate_adversarial_query_plan,
    score_finalist_gates,
)
from find_problem.provenance_gate import verify_claims, verify_dossier
from find_problem.schemas import (
    ExtractedPaper,
    FetchResult,
    FigureTableRecord,
    PaperSection,
    Provenance,
    QuantitativeClaim,
    SIFetchStatus,
)

DOI_A = "10.1000/example-a"
DOI_B = "10.1000/example-b"


def prov(doi=DOI_A, section="Results", figure_table="NOT_REPORTED"):
    return Provenance(doi=doi, section=section, figure_table=figure_table)


def test_anomaly_sentence_extraction_and_exact_provenance_tagging():
    source = prov(section="Results", figure_table="Figure 2")
    paper = ExtractedPaper(
        doi=DOI_A,
        sections=[PaperSection(
            "Results",
            "The catalytic response remains unclear despite repeated measurements. "
            "Unexpectedly, the response reverses at high loading.",
            source,
        )],
    )
    anomalies = extract_anomalies_from_paper(paper)
    assert len(anomalies) == 2
    assert "remains unclear" in anomalies[0].matched_terms
    assert anomalies[0].provenance == source
    assert anomalies[0].provenance.doi == DOI_A
    assert anomalies[0].provenance.figure_table == "Figure 2"


def test_anomaly_extractor_covers_required_term_families():
    phrases = [
        "This remains unclear.", "The result was unexpected.", "Contrary to the model, the rate fell.",
        "This is a paradox.", "A deviation was observed.",
        "The kinetics deviates from the expected trend.", "The response was anomalous.",
        "A threshold separates the two regimes.", "A discontinuity appears at the transition.",
        "This contradicts the proposed mechanism.",
        "The result cannot be explained by diffusion.", "Hysteresis persisted.", "An inversion occurred.",
    ]
    paper = ExtractedPaper(doi=DOI_A, sections=[PaperSection("Discussion", " ".join(phrases), prov())])
    found = extract_anomalies_from_paper(paper)
    assert len(found) == len(phrases)


def test_statistical_deviation_caption_is_not_an_anomaly_but_genuine_deviation_is():
    caption_paper = ExtractedPaper(
        doi=DOI_A,
        figures_tables=[FigureTableRecord(
            "figure",
            "Figure 1",
            "Error bars represent standard deviation of three measurements.",
            prov(figure_table="Figure 1"),
        )],
    )
    assert extract_anomalies_from_paper(caption_paper) == []

    results_paper = ExtractedPaper(
        doi=DOI_A,
        sections=[PaperSection(
            "Results",
            "A sharp deviation from Arrhenius kinetics was observed.",
            prov(),
        )],
    )
    anomalies = extract_anomalies_from_paper(results_paper)
    assert len(anomalies) == 1
    assert "deviation" in anomalies[0].matched_terms


def test_quantitative_benchmark_extraction_from_typed_claims_keeps_provenance():
    source = prov(figure_table="Table 1")
    paper = ExtractedPaper(
        doi=DOI_A,
        quantitative_claims=[QuantitativeClaim("The overpotential was 0.42", 0.42, "V", source)],
    )
    items = extract_quantitative_benchmarks_from_paper(paper)
    assert len(items) == 1
    assert items[0].metric == "potential"
    assert items[0].value == pytest.approx(0.42)
    assert items[0].provenance == source


def test_table_values_inherit_header_metric_unit_and_exact_table_location():
    source = prov(section="Results", figure_table="Table 3")
    paper = ExtractedPaper(
        doi=DOI_A,
        figures_tables=[FigureTableRecord(
            "table", "Table 3", "Material | Overpotential (V)\nNiFe | 0.31\nCoP | 0.44", source
        )],
    )
    values = extract_quantitative_benchmarks_from_paper(paper)
    assert [x.value for x in values] == [0.31, 0.44]
    assert all(x.metric == "potential" and x.unit == "V" for x in values)
    assert all(x.provenance.figure_table == "Table 3" for x in values)


def test_cross_paper_detector_flags_opposite_trends_for_same_metric_and_system():
    left = ExtractedPaper(
        doi=DOI_A,
        quantitative_claims=[QuantitativeClaim("Pt/C potential increased", 0.5, "V", prov(DOI_A))],
    )
    right = ExtractedPaper(
        doi=DOI_B,
        quantitative_claims=[QuantitativeClaim("Pt/C potential decreased", 0.4, "V", prov(DOI_B))],
    )
    result = mine_anomalies([left, right])
    assert result.contradictions
    assert result.contradictions[0].contradiction_type == "opposite_trends"


def test_llm_prompt_is_constrained_to_local_verbatim_evidence():
    paper = ExtractedPaper(doi=DOI_A, sections=[PaperSection("Abstract", "The trend remains unclear.", prov(section="Abstract"))])
    from find_problem.anomaly_miner import build_llm_extraction_prompt
    prompt = build_llm_extraction_prompt(paper)
    assert "verbatim source span" in prompt
    assert DOI_A in prompt
    assert "Abstract-only" in prompt


def test_adversarial_query_plan_contains_all_four_attack_vectors_and_recent_window():
    plan = generate_adversarial_query_plan(
        "surface proton relay controls selectivity", "hydrated oxide interface", as_of=date(2026, 12, 11)
    )
    assert tuple(x.key for x in plan.attack_vectors) == ATTACK_VECTOR_ORDER
    assert len(plan.attack_vectors) == 4
    assert "blank" in " ".join(plan.attack_vectors[1].queries).lower()
    assert "adjacent" in plan.attack_vectors[2].objective.lower()
    assert "2025-12-11" in plan.attack_vectors[3].date_filter
    assert plan.to_json().startswith("{")


def test_query_plan_rejects_missing_hypothesis_or_target():
    with pytest.raises(ValueError):
        generate_adversarial_query_plan("", "target")


def test_finalist_gates_block_when_score_or_evidence_is_missing():
    gates = score_finalist_gates(
        explanatory_power=5,
        paradigm_shift=4,
        falsifiable_prediction=None,
        evidence={"Explanatory Power": ["DOI source excerpt"], "Paradigm Shift": ["prior art comparison"]},
    )
    assert [g.status for g in gates] == ["PASS", "PASS", "BLOCKED"]


def test_audit_matrix_is_machine_readable_and_does_not_claim_unrun_searches():
    plan = generate_adversarial_query_plan("H", "S", as_of="2026-12-11")
    matrix = build_white_space_audit_matrix("H", "S", query_plan=plan)
    assert matrix.overall_survives is False
    assert all(row["status"] == "NOT_RUN" for row in matrix.to_dict()["matrix"])
    assert "NOT_RUN" in matrix.to_markdown()
    assert '"matrix"' in matrix.to_json()


def test_provenance_gate_rejects_uncited_quantitative_number():
    corpus = [ExtractedPaper(doi=DOI_A, sections=[PaperSection("Results", "The measured potential was 0.42 V.", prov())])]
    report = verify_dossier({"claims": ["The measured potential was 0.42 V."]}, corpus)
    assert not report.passed
    assert any(v.code == "MISSING_PROVENANCE" for v in report.violations)


def test_provenance_gate_rejects_fabricated_doi_even_if_text_matches():
    source = prov()
    corpus = [ExtractedPaper(doi=DOI_A, sections=[PaperSection("Results", "The rate was 12 s-1.", source)])]
    claim = {"claim": "The rate was 12 s-1.", "provenance": prov("10.9999/fabricated")}
    report = verify_claims([claim], corpus)
    assert not report.passed
    assert report.violations[0].code == "DOI_NOT_IN_CORPUS"


def test_provenance_gate_blocks_main_text_claim_from_access_failed_paper():
    source = prov()
    corpus = [ExtractedPaper(doi=DOI_A, sections=[PaperSection("Results", "The rate was 12 s-1.", source)])]
    claim = {"claim": "The rate was 12 s-1.", "provenance": source, "evidence": "The rate was 12 s-1."}
    fetch = [FetchResult(doi=DOI_A, main_status="ACCESS_FAILED", si_status="NOT_FOUND")]
    report = verify_claims([claim], corpus, fetch_results=fetch)
    assert not report.passed
    assert report.violations[0].code == "FULLTEXT_ACCESS_FAILED"


def test_abstract_only_claim_remains_allowed_when_full_text_fetch_failed():
    source = prov(section="Abstract")
    corpus = [ExtractedPaper(doi=DOI_A, sections=[PaperSection("Abstract", "An unusual transition was reported.", source)])]
    claim = {"claim": "An unusual transition was reported.", "provenance": source,
             "location": "Abstract-only", "evidence": "An unusual transition was reported."}
    fetch = [FetchResult(doi=DOI_A, main_status="AUTH_EXPIRED", si_status=SIFetchStatus.ACCESS_FAILED)]
    report = verify_claims([claim], corpus, fetch_results=fetch)
    assert report.passed


def test_provenance_gate_rejects_fabricated_claim_value_not_in_source():
    source = prov()
    corpus = [ExtractedPaper(doi=DOI_A, sections=[PaperSection("Results", "The measured potential was 0.42 V.", source)])]
    claim = {"claim": "The measured potential was 0.99 V.", "provenance": source,
             "evidence": "The measured potential was 0.42 V."}
    report = verify_claims([claim], corpus)
    assert not report.passed
    assert any(v.code == "QUANTITATIVE_VALUE_NOT_VERIFIED" for v in report.violations)


def test_si_fetch_failure_blocks_si_but_does_not_block_accessible_main_text():
    si = prov(section="Supporting Information")
    corpus = [ExtractedPaper(doi=DOI_A, sections=[PaperSection("Supporting Information", "The barrier was 0.3 eV.", si)])]
    claim = {"claim": "The barrier was 0.3 eV.", "provenance": si, "location": "SI",
             "evidence": "The barrier was 0.3 eV."}
    fetch = [FetchResult(doi=DOI_A, main_status="OK", si_status="ACCESS_FAILED")]
    report = verify_claims([claim], corpus, fetch_results=fetch)
    assert not report.passed
    assert report.violations[0].code == "SI_ACCESS_FAILED"

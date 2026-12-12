import json

import pytest

from find_problem.cli import COMMAND_NAMES, _read_json_file, build_parser, main
from find_problem.schemas import (
    ExtractedPaper,
    FetchResult,
    GapCheckResult,
    HypothesisAttempt,
    HypothesisLoopState,
    LoopStatus,
    OpenProblem,
    ResolutionStatus,
    FalsificationItem,
    FalsificationVerdict,
    FigureTableRecord,
    MainFetchStatus,
    PaperRecord,
    PaperSection,
    Provenance,
    QuantitativeClaim,
    SIFetchStatus,
    StatedLimitation,
)


def sample_provenance():
    return Provenance(doi="10.1000/example", section="Results", figure_table="Figure 2")


def test_paper_record_is_json_serializable_and_round_trips():
    paper = PaperRecord(
        doi="10.1000/example",
        title="A test paper",
        authors=["A. Author"],
        journal="Journal of Tests",
        year=2026,
        abstract="An abstract.",
        urls=["https://example.org/paper"],
        open_access_pdf="https://example.org/paper.pdf",
        si_urls=["https://example.org/si.pdf"],
        source="Crossref",
    )
    encoded = json.dumps(paper.to_dict())
    assert PaperRecord.from_dict(json.loads(encoded)) == paper


def test_fetch_result_status_contract_and_round_trip():
    result = FetchResult(
        doi="10.1000/example",
        main_status="OK",
        si_status=SIFetchStatus.ACCESS_FAILED,
        main_pdf_path="runs/fetched/paper.pdf",
        method_used="open_access_url",
        error_reason="SI host denied access",
    )
    assert result.main_status is MainFetchStatus.OK
    assert result.si_status is SIFetchStatus.ACCESS_FAILED
    assert FetchResult.from_dict(json.loads(json.dumps(result.to_dict()))) == result


def test_fetch_result_rejects_unknown_status():
    with pytest.raises(ValueError):
        FetchResult(doi="10.1000/example", main_status="SUCCESS")


def test_extracted_paper_nested_claims_keep_provenance():
    provenance = sample_provenance()
    extracted = ExtractedPaper(
        doi="10.1000/example",
        sections=[PaperSection("Results", "Observed a transition.", provenance)],
        figures_tables=[FigureTableRecord("figure", "Figure 2", "Measured response.", provenance)],
        quantitative_claims=[QuantitativeClaim("Transition temperature", 300, "K", provenance)],
        stated_limitations=[StatedLimitation("Small sample size.", provenance)],
    )
    restored = ExtractedPaper.from_dict(json.loads(json.dumps(extracted.to_dict())))
    assert restored == extracted
    assert restored.quantitative_claims[0].provenance.doi == "10.1000/example"


def test_falsification_item_requires_provenance_and_serializes_verdict():
    item = FalsificationItem(
        hypothesis_id="H1",
        claim="The proposed pathway dominates.",
        counter_evidence="A blank control shows the same signal.",
        provenance=[sample_provenance()],
        verdict="FALSIFIED",
    )
    payload = json.loads(json.dumps(item.to_dict()))
    restored = FalsificationItem.from_dict(payload)
    assert restored == item
    assert restored.verdict is FalsificationVerdict.FALSIFIED
    with pytest.raises(ValueError, match="at least one provenance"):
        FalsificationItem("H2", "claim", "counter", [], "OPEN")


def test_provenance_rejects_missing_coordinates():
    with pytest.raises(ValueError, match="provenance.figure_table"):
        Provenance("10.1000/example", "Results", "")


def test_all_required_cli_subcommands_exist():
    parser = build_parser()
    choices = parser._subparsers._group_actions[0].choices
    assert set(COMMAND_NAMES).issubset(choices)


def test_doctor_succeeds_without_network_access(capsys):
    assert main(["doctor"]) == 0
    assert "doctor: OK" in capsys.readouterr().out


def test_default_commands_have_real_handlers_and_handler_injection_still_works():
    args = build_parser().parse_args(["search", "--query", "an unexplained contradiction"])
    assert callable(args.handler)
    assert args.handler.__name__ == "_search"


def test_downstream_agent_can_inject_handler(capsys):
    def search_handler(args):
        print(f"SEARCH:{args.query}:{args.limit}")
        return 7

    assert main(
        ["search", "--query", "anomaly", "--limit", "3"],
        handlers={"search": search_handler},
    ) == 7
    assert capsys.readouterr().out.strip() == "SEARCH:anomaly:3"


def test_doctor_checks_explicit_config_path(tmp_path, capsys):
    missing = tmp_path / "missing.yaml"
    assert main(["doctor", "--config", str(missing)]) == 1
    assert "config file not found" in capsys.readouterr().err


def sample_open_problem():
    return OpenProblem(
        problem_id="P-001",
        statement="What controls the transition under the stated boundary conditions?",
        field_context="Interfacial reaction kinetics",
        review_doi="10.1000/review",
        review_year=2025,
        provenance=Provenance(
            doi="10.1000/review",
            section="6.2 Outstanding questions",
            figure_table="NOT_REPORTED",
        ),
        source_excerpt="The rate-limiting origin under these conditions remains unresolved.",
    )


def test_open_problem_json_round_trip_preserves_review_provenance():
    problem = sample_open_problem()
    payload = json.loads(json.dumps(problem.to_dict()))
    restored = OpenProblem.from_dict(payload)

    assert restored == problem
    assert restored.provenance.doi == problem.review_doi
    assert restored.review_year == 2025


def test_open_problem_rejects_provenance_from_another_review():
    with pytest.raises(ValueError, match="must match review_doi"):
        OpenProblem(
            problem_id="P-002",
            statement="An unresolved question.",
            field_context="A scientific field",
            review_doi="10.1000/review-a",
            review_year=2025,
            provenance=Provenance(
                doi="10.1000/review-b",
                section="6.2",
                figure_table="NOT_REPORTED",
            ),
            source_excerpt="An explicit unresolved statement.",
        )


def test_gap_check_result_serializes_resolution_enum_and_provenance():
    result = GapCheckResult(
        problem_id="P-001",
        status=ResolutionStatus.UNRESOLVED,
        search_window="2025-01-01 through 2026-12-12",
        checked_dois=["10.1000/latest-a", "10.1000/latest-b"],
        answer_summary="No inspected post-review paper provides a satisfactory answer.",
        provenance=[sample_provenance()],
    )
    payload = json.loads(json.dumps(result.to_dict()))
    restored = GapCheckResult.from_dict(payload)

    assert restored == result
    assert payload["status"] == "UNRESOLVED"
    assert restored.status is ResolutionStatus.UNRESOLVED


def test_gap_check_result_rejects_unknown_status_and_invalid_doi_list():
    base = {
        "problem_id": "P-001",
        "status": "NOT_A_STATUS",
        "search_window": "2025-01-01 through 2026-12-12",
        "checked_dois": [],
        "answer_summary": "Unable to classify.",
        "provenance": [],
    }
    with pytest.raises(ValueError):
        GapCheckResult.from_dict(base)

    base["status"] = "BLOCKED_ACCESS"
    base["checked_dois"] = ["", 123]
    with pytest.raises(TypeError, match="checked_dois"):
        GapCheckResult.from_dict(base)


def test_hypothesis_attempt_json_round_trip_and_optional_kill_fields():
    attempt = HypothesisAttempt(
        attempt_index=1,
        hypothesis_id="H-P001-01",
        statement="A field-driven interfacial pathway controls the transition.",
        mechanism_summary="A distinct interfacial field changes the activation barrier.",
        target_system="The review-defined interface",
        verdict="SURVIVED",
        audit_report_path="runs/P-001/H-P001-01/audit.json",
    )
    payload = json.loads(json.dumps(attempt.to_dict()))
    restored = HypothesisAttempt.from_dict(payload)

    assert restored == attempt
    assert restored.kill_stage is None
    assert restored.kill_reason is None


def test_hypothesis_loop_state_nested_round_trip_and_defaults():
    problem = sample_open_problem()
    attempt = HypothesisAttempt(
        attempt_index=1,
        hypothesis_id="H-P001-01",
        statement="A field-driven interfacial pathway controls the transition.",
        mechanism_summary="A distinct interfacial field changes the activation barrier.",
        target_system="The review-defined interface",
        verdict="SURVIVED",
    )
    state = HypothesisLoopState(
        problem_id=problem.problem_id,
        open_problem=problem,
        status=LoopStatus.SURVIVED,
        attempts=[attempt],
        banned_directions=["Bulk-only thermal explanation: failed system-irreplaceability gate."],
        finalist_hypothesis_id=attempt.hypothesis_id,
    )
    payload = json.loads(json.dumps(state.to_dict()))
    restored = HypothesisLoopState.from_dict(payload)

    assert restored == state
    assert restored.status is LoopStatus.SURVIVED
    assert restored.open_problem == problem
    assert restored.attempts[0] == attempt

    default_state = HypothesisLoopState(problem_id=problem.problem_id, open_problem=problem)
    assert default_state.max_attempts == 3
    assert default_state.status is LoopStatus.ITERATING
    assert default_state.attempts == []
    assert default_state.banned_directions == []


def test_hypothesis_loop_state_rejects_inconsistent_or_invalid_data():
    problem = sample_open_problem()
    with pytest.raises(ValueError, match="match open_problem"):
        HypothesisLoopState(problem_id="P-OTHER", open_problem=problem)
    with pytest.raises(ValueError, match="max_attempts"):
        HypothesisLoopState(problem_id=problem.problem_id, open_problem=problem, max_attempts=0)
    with pytest.raises(ValueError, match="requires finalist_hypothesis_id"):
        HypothesisLoopState(
            problem_id=problem.problem_id,
            open_problem=problem,
            status=LoopStatus.SURVIVED,
        )
    with pytest.raises(ValueError, match="attempt_index"):
        HypothesisAttempt(
            attempt_index=0,
            hypothesis_id="H0",
            statement="A hypothesis.",
            mechanism_summary="A mechanism.",
            target_system="A target.",
            verdict="FALSIFIED",
        )


def test_resolution_and_loop_enum_values_are_json_strings():
    assert json.dumps(ResolutionStatus.BLOCKED_ACCESS) == '"BLOCKED_ACCESS"'
    assert json.dumps(LoopStatus.EXHAUSTED) == '"EXHAUSTED"'



def test_fetch_and_paper_records_ignore_external_metadata_fields():
    fetch = FetchResult.from_dict({
        "doi": "10.1000/example",
        "main_status": "OK",
        "problem_ids": ["P-1"],
        "relevance": 0.92,
        "audit_annotations": {"source": "external"},
    })
    paper = PaperRecord.from_dict({
        "doi": "10.1000/example",
        "title": "A paper",
        "problem_ids": ["P-1"],
        "relevance": 0.92,
    })
    assert fetch.doi == "10.1000/example"
    assert fetch.main_status is MainFetchStatus.OK
    assert paper.title == "A paper"
    assert not hasattr(fetch, "problem_ids")
    assert not hasattr(paper, "relevance")


def test_cli_json_reader_accepts_utf8_bom(tmp_path):
    source = tmp_path / "powershell.json"
    source.write_bytes(b"\\xef\\xbb\\xbf" + b'{"answer": 42}')
    assert _read_json_file(source) == {"answer": 42}

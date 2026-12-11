import json

import pytest

from find_problem.cli import COMMAND_NAMES, build_parser, main
from find_problem.schemas import (
    ExtractedPaper,
    FetchResult,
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

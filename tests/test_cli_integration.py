from __future__ import annotations

import json
from pathlib import Path

import pytest

from find_problem.cli import main
from find_problem.schemas import (
    ExtractedPaper,
    FetchResult,
    PaperRecord,
    PaperSection,
    Provenance,
)


@pytest.mark.parametrize(
    ("manifest_payload", "expected_dois"),
    [
        (
            {"cases": [{"doi": "10.1000/case-a"}, {"doi": "10.1000/case-b"}]},
            ["10.1000/case-a", "10.1000/case-b"],
        ),
        (
            {"items": [{"doi": "10.1000/item-a"}]},
            ["10.1000/item-a"],
        ),
        (
            [{"doi": "10.1000/list-a"}, {"doi": "10.1000/list-b"}],
            ["10.1000/list-a", "10.1000/list-b"],
        ),
    ],
)
def test_fetch_cli_reads_supported_manifests_and_writes_fetch_result_summary(
    manifest_payload, expected_dois, tmp_path, monkeypatch, capsys
):
    import find_problem.fetcher as fetcher_module

    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(manifest_payload), encoding="utf-8")
    output_dir = tmp_path / "fetched"
    calls = []

    class FakeFetcher:
        def __init__(self, *, config=None):
            self.config = config

        def fetch(
            self, doi, output_dir, *, paper=None, include_si=True,
            require_pdf=False, oa_only=False, max_vpn_downloads=None,
        ):
            calls.append((doi, paper, include_si, require_pdf, oa_only, max_vpn_downloads))
            return FetchResult(
                doi=doi,
                main_status="OK",
                si_status="NOT_FOUND",
                main_pdf_path=str(Path(output_dir) / f"{doi.rsplit('/', 1)[-1]}.pdf"),
                method_used="test_fixture",
            )

    monkeypatch.setattr(fetcher_module, "LiteratureFetcher", FakeFetcher)
    exit_code = main([
        "fetch", "--manifest", str(manifest),
        "--output-dir", str(output_dir), "--no-include-si",
    ])

    assert exit_code == 0
    assert [call[0] for call in calls] == expected_dois
    assert all(call[2] is False for call in calls)
    assert all(call[3:] == (False, False, None) for call in calls)
    summary_path = output_dir / "fetch_results.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["result_count"] == len(expected_dois)
    assert summary["success_count"] == len(expected_dois)
    assert [item["doi"] for item in summary["results"]] == expected_dois
    assert "fetch_results.json" in capsys.readouterr().out


def test_search_cli_passes_year_journal_and_run_id_to_search_engine(
    tmp_path, monkeypatch, capsys
):
    import find_problem.search_engine as search_module

    observed = {}

    class FakeSearchEngine:
        def __init__(self, config=None, *, run_root="runs"):
            observed["config"] = config
            observed["run_root"] = run_root
            self.last_errors = {}

        def search(self, query, **kwargs):
            observed["query"] = query
            observed["kwargs"] = kwargs
            return [PaperRecord(doi="10.1000/found", title="A found paper")]

    monkeypatch.setattr(search_module, "SearchEngine", FakeSearchEngine)
    exit_code = main([
        "search",
        "--query", "unexpected phase transition",
        "--year-from", "2020",
        "--year-to", "2026",
        "--journal", "Journal of Tests",
        "--run-id", "cli-integration-run",
        "--output-root", str(tmp_path),
        "--limit", "7",
    ])

    assert exit_code == 0
    assert observed["query"] == "unexpected phase transition"
    assert observed["kwargs"] == {
        "year_from": 2020,
        "year_to": 2026,
        "journal": "Journal of Tests",
        "max_results": 7,
        "run_id": "cli-integration-run",
        "output_root": str(tmp_path),
    }
    result = json.loads(capsys.readouterr().out)
    assert result["result_count"] == 1
    assert result["results"][0]["doi"] == "10.1000/found"


def test_extract_cli_accepts_xml_without_a_pdf(tmp_path, capsys):
    xml = tmp_path / "article.xml"
    xml.write_text(
        """<article>
        <front><article-meta>
          <title-group><article-title>XML Integration Article</article-title></title-group>
          <abstract><p>An integration abstract.</p></abstract>
        </article-meta></front>
        <body><sec><title>Results</title><p>An unexpected transition was observed.</p></sec></body>
        </article>""",
        encoding="utf-8",
    )
    output_dir = tmp_path / "extracted"

    exit_code = main([
        "extract", "--doi", "10.1000/xml-integration",
        "--xml", str(xml), "--output", str(output_dir),
    ])

    assert exit_code == 0
    output_file = output_dir / "10.1000_xml-integration.json"
    assert output_file.is_file()
    payload = json.loads(output_file.read_text(encoding="utf-8"))
    assert payload["doi"] == "10.1000/xml-integration"
    assert any("unexpected transition" in item["text"] for item in payload["sections"])
    payload = json.loads(capsys.readouterr().out)
    assert Path(payload["output_file"]) == output_file


def test_audit_cli_runs_anomaly_falsification_and_provenance_gate(
    tmp_path, capsys
):
    doi = "10.1000/audit-integration"
    claim = "An unexpected transition was observed under matched conditions."
    provenance = Provenance(doi=doi, section="Results", figure_table="Paragraph 1")
    paper = ExtractedPaper(
        doi=doi,
        sections=[PaperSection("Results", claim, provenance)],
    )
    extracted = tmp_path / "extracted.json"
    extracted.write_text(json.dumps(paper.to_dict()), encoding="utf-8")
    output_dir = tmp_path / "audits"

    exit_code = main([
        "audit",
        "--hypothesis-id", "H-CLI-1",
        "--claim", claim,
        "--source-excerpt", claim,
        "--target-system", "test material system",
        "--evidence", "A matched blank control did not reproduce the transition.",
        "--extracted-paper", str(extracted),
        "--output-dir", str(output_dir),
    ])

    assert exit_code == 0
    report_json = output_dir / "H-CLI-1_audit_report.json"
    report_md = output_dir / "H-CLI-1_audit_report.md"
    assert report_json.is_file()
    assert report_md.is_file()
    report = json.loads(report_json.read_text(encoding="utf-8"))
    assert report["provenance_gate"]["passed"] is True
    assert report["provenance_gate"]["checked_claims"] == 1
    assert report["anomaly_mining"]["anomalies"]
    assert len(report["falsification"]["query_plan"]["attack_vectors"]) == 4
    assert "**Provenance gate:** PASS" in report_md.read_text(encoding="utf-8")
    assert "PASS" in capsys.readouterr().out


def test_audit_cli_returns_nonzero_when_provenance_gate_fails(tmp_path):
    doi = "10.1000/audit-negative"
    paper = ExtractedPaper(
        doi=doi,
        sections=[
            PaperSection(
                "Results",
                "A measured result was recorded.",
                Provenance(doi=doi, section="Results", figure_table="Paragraph 1"),
            )
        ],
    )
    extracted = tmp_path / "extracted.json"
    extracted.write_text(json.dumps(paper.to_dict()), encoding="utf-8")

    exit_code = main([
        "audit",
        "--hypothesis-id", "H-CLI-FAIL",
        "--claim", "The catalyst proves a different mechanism.",
        "--extracted-paper", str(extracted),
        "--output-dir", str(tmp_path / "audits"),
    ])

    assert exit_code == 1
    report = json.loads(
        (tmp_path / "audits" / "H-CLI-FAIL_audit_report.json").read_text(encoding="utf-8")
    )
    assert report["provenance_gate"]["passed"] is False

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from find_problem.cli import main
from find_problem.provenance_gate import GateReport
from find_problem.schemas import ExtractedPaper, OpenProblem, PaperRecord, PaperSection, Provenance
from find_problem.scoop_scanner import (
    build_hypothesis_scoop_queries, rank_nearest_competitors, run_scoop_scan,
)
from find_problem.search_engine import ARXIV_API_URL, CROSSREF_URL, SearchEngine


class MockResponse:
    def __init__(self, payload=None, content=b"", status=200):
        self.status_code, self._payload, self.content = status, payload, content
        self.text = content.decode("utf-8", errors="replace")

    def json(self):
        return self._payload


class MockSession:
    def __init__(self):
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if "api.openalex.org" in url:
            return MockResponse({"results": [{
                "doi": "10.5555/openalex.1",
                "title": "Vacancy mediated charge transfer in copper oxide",
                "publication_year": 2025,
                "abstract_inverted_index": {
                    "Vacancy": [0], "mediated": [1], "charge": [2], "transfer": [3],
                    "copper": [4], "oxide": [5],
                },
                "primary_location": {"source": {"display_name": "Journal"}},
            }]})
        if "api.crossref.org" in url:
            params = kwargs.get("params", {})
            if "type:posted-content" in params.get("filter", ""):
                return MockResponse({"message": {"items": [{
                    "DOI": "10.5555/chemrxiv.1", "type": "posted-content",
                    "publisher": "ChemRxiv",
                    "title": ["Vacancy controlled electron transfer in a copper oxide interface"],
                    "created": {"date-parts": [[2026, 2, 1]]},
                    "abstract": "A preprint tests vacancy-controlled electron transfer.",
                }]}})
            return MockResponse({"message": {"items": []}})
        if url == ARXIV_API_URL:
            feed = b'''<feed xmlns="http://www.w3.org/2005/Atom"
                xmlns:arxiv="http://arxiv.org/schemas/atom"><entry>
                <id>https://arxiv.org/abs/2601.01234</id>
                <title>Defect mediated charge transfer in oxide interfaces</title>
                <summary>We study vacancy and electron transfer pathways.</summary>
                <published>2026-01-02T00:00:00Z</published>
                <arxiv:doi>10.5555/arxiv.1</arxiv:doi>
                <author><name>Test Author</name></author></entry></feed>'''
            return MockResponse(content=feed)
        if "eutils.ncbi.nlm.nih.gov" in url:
            return MockResponse({"esearchresult": {"idlist": []}})
        if "europepmc" in url:
            return MockResponse({"resultList": {"result": []}})
        raise AssertionError(url)


def test_query_builder_covers_four_distinct_scoop_families():
    queries = build_hypothesis_scoop_queries(
        "A copper oxide interface enables vacancy-mediated charge transfer.",
        "vacancy mediated charge transfer", "copper oxide interface", as_of_year=2026,
    )
    assert len(queries) >= 4
    assert any("copper oxide interface" in query for query in queries)
    assert any("electron transfer" in query for query in queries)
    assert any("arXiv" in query or "preprint" in query for query in queries)
    assert any("operando" in query or "characterization" in query for query in queries)
    assert all("copper oxide interface" in query for query in queries)
    assert all("adjacent field" not in query and "analogous system" not in query for query in queries)


def test_search_engine_recalls_openalex_crossref_preprints_and_arxiv(tmp_path):
    session = MockSession()
    engine = SearchEngine(session=session, run_root=tmp_path)
    records = engine.search("vacancy mediated charge transfer", max_results=20, run_id="multi-db")
    sources = {record.source.split(":")[0] for record in records}
    assert {"OpenAlex", "Crossref", "arXiv"} <= sources
    assert any(record.is_preprint and record.source.startswith("Crossref:ChemRxiv") for record in records)
    assert any(record.is_preprint and record.source == "arXiv" for record in records)
    posted_calls = [
        kwargs for url, kwargs in session.calls
        if url == CROSSREF_URL and "type:posted-content" in kwargs.get("params", {}).get("filter", "")
    ]
    assert posted_calls


def test_search_engine_filters_non_research_types_and_review_attachment_dois(tmp_path):
    class ProviderFilterSession:
        def get(self, url, **kwargs):
            if url == CROSSREF_URL:
                return MockResponse({"message": {"items": [
                    {"DOI": "10.5555/crossref-peer", "type": "peer-review",
                     "title": ["Review attachment"], "created": {"date-parts": [[2025]]}},
                    {"DOI": "10.5555/paper/v2/decision1", "type": "journal-article",
                     "title": ["Editorial decision"], "created": {"date-parts": [[2025]]}},
                    {"DOI": "10.5555/paper/v1/review2", "type": "journal-article",
                     "title": ["Reviewer report"], "created": {"date-parts": [[2025]]}},
                    {"DOI": "10.5555/crossref-valid", "type": "journal-article",
                     "title": ["Valid research article"], "created": {"date-parts": [[2025]]}},
                ]}})
            if "api.openalex.org" in url:
                return MockResponse({"results": [
                    {"doi": "10.5555/openalex-editorial", "type": "editorial",
                     "title": "Editorial note", "publication_year": 2025},
                    {"doi": "10.5555/openalex/v2/decision1", "type": "article",
                     "title": "Decision attachment", "publication_year": 2025},
                    {"doi": "10.5555/openalex-valid", "type": "article",
                     "title": "Valid OpenAlex article", "publication_year": 2025},
                ]})
            if "europepmc" in url:
                return MockResponse({"resultList": {"result": [
                    {"doi": "10.5555/europepmc-letter", "pubTypeList": ["Letter"],
                     "title": "Letter to the editor", "firstPublicationDate": "2025-01-01"},
                    {"doi": "10.5555/europepmc/v1/review2", "pubTypeList": ["Article"],
                     "title": "Review attachment", "firstPublicationDate": "2025-01-01"},
                    {"doi": "10.5555/europepmc-valid", "pubTypeList": ["Research Article"],
                     "title": "Valid Europe PMC article", "firstPublicationDate": "2025-01-01"},
                ]}})
            raise AssertionError(url)

    engine = SearchEngine(session=ProviderFilterSession(), run_root=tmp_path)
    crossref = engine._crossref("test", None, None, 20)
    openalex = engine._openalex("test", None, None, 20)
    europepmc = engine._europe_pmc("test", None, None, 20)
    assert [record.doi for record in crossref] == ["10.5555/crossref-valid"]
    assert [record.doi for record in openalex] == ["10.5555/openalex-valid"]
    assert [record.doi for record in europepmc] == ["10.5555/europepmc-valid"]


def test_arxiv_query_requires_core_anchors_and_groups_remaining_terms_with_or():
    session = MockSession()
    SearchEngine(session=session)._arxiv(
        "vacancy mediated charge transfer copper oxide interface operando spectroscopy kinetics electrode",
        limit=10,
    )
    query = session.calls[0][1]["params"]["search_query"]
    assert "(all:vacancy AND all:mediated AND all:charge AND all:transfer)" in query
    assert "(all:copper OR all:oxide OR all:interface OR all:operando OR all:spectroscopy OR all:kinetics OR all:electrode)" in query


def test_ranker_weights_mechanism_overlap_and_deduplicates():
    records = [
        PaperRecord(doi="10.1/general", title="Copper oxide interface measurements",
                    abstract="An interface is measured under several conditions.", source="OpenAlex"),
        PaperRecord(doi="10.1/near", title="Vacancy mediated electron transfer at copper oxide interfaces",
                    abstract="Charge transfer follows vacancy concentration.", source="Crossref",
                    is_preprint=True),
        PaperRecord(doi="10.1/near", title="Duplicate near competitor",
                    abstract="vacancy charge transfer", source="arXiv", is_preprint=True),
    ]
    ranked = rank_nearest_competitors(
        "A copper oxide interface enables vacancy mediated charge transfer.",
        "vacancy mediated charge transfer", records, top_k=2,
    )
    assert len(ranked) == 2
    assert ranked[0]["doi"] == "10.1/near"
    assert "mechanism_terms=" in ranked[0]["overlap_summary"]


def test_target_system_anchor_excludes_cross_discipline_noise_from_topk_and_blind_spots(tmp_path):
    valid = [
        PaperRecord(
            doi=f"10.7777/oxide-{index}",
            title=f"Vacancy mediated charge transfer in copper oxide interface {index}",
            abstract="Copper oxide interfaces show vacancy controlled electron transfer.",
            source="OpenAlex",
        )
        for index in range(35)
    ]
    irrelevant = [
        PaperRecord(
            doi="10.7777/cardiology-noise",
            title="Cardiology outcomes and heart disease treatment analysis",
            abstract="A general study of effects, methods, models and clinical outcomes.",
            source="OpenAlex",
        ),
        PaperRecord(
            doi="10.7777/surgery-noise",
            title="Surgical intervention and postoperative patient outcomes",
            abstract="A general mechanism study with effects, methods and model analysis.",
            source="Crossref",
        ),
        PaperRecord(
            doi="10.7777/economics-noise",
            title="Economic policy, market prices and financial performance",
            abstract="A general research study of effects, methods, models and analysis.",
            source="EuropePMC",
        ),
    ]
    records = irrelevant + valid

    ranked = rank_nearest_competitors(
        "A copper oxide interface enables vacancy mediated charge transfer study effects.",
        "vacancy mediated charge transfer",
        records,
        target_system="copper oxide interface",
        top_k=10,
    )
    assert len(ranked) == 10
    assert all("noise" not in row["doi"] for row in ranked)

    class Searcher:
        def search(self, query, **kwargs):
            return records

    class Fetcher:
        def fetch(self, doi, output_dir, **kwargs):
            return SimpleNamespace(
                main_status="ACCESS_FAILED", main_pdf_path=None, main_xml_path=None, main_html_path=None,
            )

    summary = run_scoop_scan(
        hypothesis_id="H-domain-anchor",
        claim="A copper oxide interface enables vacancy mediated charge transfer study effects.",
        mechanism="vacancy mediated charge transfer",
        target_system="copper oxide interface",
        as_of_year=2026,
        limit_per_query=40,
        top_k=5,
        search_engine=Searcher(),
        fulltext_fetcher=Fetcher(),
        output_dir=tmp_path / "domain-anchor",
    )
    assert len(summary.nearest_competitors) == 5
    assert all("noise" not in row["doi"] for row in summary.nearest_competitors)
    assert all("noise" not in doi for doi in summary.blind_spot_dois)


def test_scan_records_topk_fulltext_and_doi_blind_spots(tmp_path):
    records = [
        PaperRecord(doi=f"10.5555/paper.{i}", title=f"Vacancy mediated charge transfer study {i}",
                    abstract="Charge transfer at copper oxide interfaces via vacancies.",
                    year=2024 + i % 3, source="OpenAlex", is_preprint=(i % 4 == 0))
        for i in range(35)
    ]

    class Searcher:
        def search(self, query, **kwargs):
            return records

    class Fetcher:
        def fetch(self, doi, output_dir, **kwargs):
            status = "ACCESS_FAILED" if doi.endswith(".0") or doi.endswith(".1") else "OK"
            return SimpleNamespace(
                main_status=status, main_pdf_path=None, main_xml_path=None, main_html_path=None,
            )

    summary = run_scoop_scan(
        hypothesis_id="H-scoop-1", claim="Vacancy mediated charge transfer at copper oxide interfaces.",
        mechanism="vacancy mediated charge transfer", target_system="copper oxide interface",
        as_of_year=2026, limit_per_query=25, top_k=5, search_engine=Searcher(),
        fulltext_fetcher=Fetcher(), output_dir=tmp_path / "fulltext",
    )
    assert len(summary.queries_executed) >= 4
    assert summary.total_candidates_screened == 35
    assert summary.preprint_candidates_screened > 0
    assert summary.coverage_sufficient is True
    assert len(summary.nearest_competitors) == 5
    assert summary.blind_spot_dois
    assert any(item["fulltext_status"] in {"ACCESS_FAILED", "EXTRACTION_FAILED"} 
               for item in summary.nearest_competitors)


def _make_loop_state(path: Path):
    from find_problem.hypothesis_loop import init_loop, save_loop_state

    doi = "10.5555/review"
    excerpt = "The origin of the interface response remains unresolved."
    problem = OpenProblem(
        problem_id="OP-scoop-test", statement=excerpt, field_context="oxide interface",
        review_doi=doi, review_year=2024,
        provenance=Provenance(doi, "Outlook", "Figure 1"), source_excerpt=excerpt,
    )
    state = init_loop(problem, state_path=path)
    state._review_paper = {"doi": doi}
    state._gap_check_result = {"status": "UNRESOLVED"}
    save_loop_state(state)
    return state


def test_loop_submit_integrates_scoop_audit_and_fails_closed(tmp_path, monkeypatch, capsys):
    import find_problem.falsification_engine as falsification_module
    import find_problem.provenance_gate as gate_module

    state_path = tmp_path / "loop.json"
    _make_loop_state(state_path)
    paper = ExtractedPaper(
        doi="10.5555/hypothesis",
        sections=[PaperSection("Results", "A measured interface response is observed.",
                               Provenance("10.5555/hypothesis", "Results", "Figure 1"))],
    )
    paper_path = tmp_path / "paper.json"
    paper_path.write_text(json.dumps(paper.to_dict()), encoding="utf-8")
    findings_path = tmp_path / "findings.json"
    findings_path.write_text(json.dumps({"findings": {}}), encoding="utf-8")
    scores_path = tmp_path / "scores.json"
    scores_path.write_text(json.dumps({"scores": {}}), encoding="utf-8")

    class Matrix:
        def to_dict(self):
            return {"overall_survives": True, "matrix": [], "finalist_gates": []}

    monkeypatch.setattr(falsification_module, "run_falsification_audit", lambda *a, **k: Matrix())
    monkeypatch.setattr(gate_module, "verify_open_problem", lambda *a, **k: GateReport(True, []))
    monkeypatch.setattr(gate_module, "verify_hypothesis_evidence", lambda *a, **k: GateReport(True, []))

    good = {
        "hypothesis_id": "H-scoop-submit",
        "queries_executed": [
            '"vacancy mediated charge transfer" "oxide interface"',
            '("electron transfer" OR "vacancy") copper oxide preprint',
        ],
        "total_candidates_screened": 36, "preprint_candidates_screened": 4,
        "nearest_competitors": [], "blind_spot_dois": [], "coverage_sufficient": True,
    }
    audit_path = tmp_path / "scoop.json"
    audit_path.write_text(json.dumps(good), encoding="utf-8")
    args = [
        "loop", "submit", "--state", str(state_path), "--hypothesis-id", "H-scoop-submit",
        "--claim", "A measured interface response is caused by vacancy mediated charge transfer.",
        "--mechanism", "vacancy mediated charge transfer", "--target-system", "copper oxide interface",
        "--extracted-paper", str(paper_path), "--findings", str(findings_path),
        "--gate-scores", str(scores_path), "--scoop-audit", str(audit_path),
    ]
    assert main(args) == 0
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["scoop_audit"]["hypothesis_id"] == "H-scoop-submit"
    assert saved["status"] == "SURVIVED"

    bad = dict(good)
    bad["hypothesis_id"] = "H-scoop-submit-2"
    bad["queries_executed"] = ["battery degradation recycling"]
    invalid_path = tmp_path / "invalid-scoop.json"
    invalid_path.write_text(json.dumps(bad), encoding="utf-8")
    _make_loop_state(state_path)
    assert main([
        "loop", "submit", "--state", str(state_path), "--hypothesis-id", "H-scoop-submit-2",
        "--claim", "A measured interface response is caused by vacancy mediated charge transfer.",
        "--mechanism", "vacancy mediated charge transfer", "--target-system", "copper oxide interface",
        "--extracted-paper", str(paper_path), "--findings", str(findings_path),
        "--gate-scores", str(scores_path), "--scoop-audit", str(invalid_path),
    ]) == 1
    rejected = json.loads(state_path.read_text(encoding="utf-8"))
    assert rejected["status"] == "ITERATING"
    assert "SCOOP_MECHANISM_QUERY_MISSING" in capsys.readouterr().out

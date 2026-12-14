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
    assert any("copper oxide interface" in query for query in queries)
    preprint_query = next(query for query in queries if "Research Square" in query)
    assert "copper oxide interface" not in preprint_query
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
    assert len(ranked) == 1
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



def test_paper_record_subject_areas_remain_backward_compatible():
    old_record = PaperRecord.from_dict({"doi": "10.1/old", "title": "Old record"})
    assert old_record.subject_areas == "NOT_REPORTED"
    newer_record = PaperRecord.from_dict({
        "doi": "10.1/new", "title": "New record",
        "subject_areas": ["Physical Sciences", "Chemistry"],
        "future_unknown_key": "ignored",
    })
    assert newer_record.subject_areas == ["Physical Sciences", "Chemistry"]


def test_search_engine_extracts_openalex_and_crossref_subject_areas():
    class SubjectSession:
        def get(self, url, **kwargs):
            if "api.openalex.org" in url:
                return MockResponse({"results": [{
                    "doi": "10.5555/openalex-subject", "title": "PMS activation on copper MOF",
                    "publication_year": 2026,
                    "primary_topic": {
                        "domain": {"display_name": "Physical Sciences"},
                        "field": {"display_name": "Chemistry"},
                    },
                }]})
            if url == CROSSREF_URL:
                return MockResponse({"message": {"items": [{
                    "DOI": "10.5555/crossref-subject", "type": "journal-article",
                    "title": ["Peroxymonosulfate activation on copper MOF"],
                    "subject": ["Materials Science", "Electrochemistry"],
                }]}})
            raise AssertionError(url)

    engine = SearchEngine(session=SubjectSession())
    openalex = engine._openalex("PMS copper MOF", None, None, 10)
    crossref = engine._crossref("PMS copper MOF", None, None, 10)
    assert openalex[0].subject_areas == ["Physical Sciences", "Chemistry"]
    assert crossref[0].subject_areas == ["Materials Science", "Electrochemistry"]


def test_non_biomedical_scoop_skips_pubmed_and_europe_pmc_and_keeps_preprints(tmp_path):
    session = MockSession()
    engine = SearchEngine(session=session, run_root=tmp_path)
    engine.search(
        "PMS activation copper MOF", max_results=20, run_id="non-biomedical",
        exclude_biomedical_providers=True,
    )
    called_urls = [url for url, _ in session.calls]
    assert not any("eutils.ncbi.nlm.nih.gov" in url for url in called_urls)
    assert not any("europepmc" in url for url in called_urls)
    assert any("api.openalex.org" in url for url in called_urls)
    assert any(url == CROSSREF_URL for url in called_urls)
    assert any(url == ARXIV_API_URL for url in called_urls)
    assert any(
        url == CROSSREF_URL and "type:posted-content" in kwargs.get("params", {}).get("filter", "")
        for url, kwargs in session.calls
    )


def test_scoop_scan_automatically_excludes_biomedical_providers_for_materials_topic(tmp_path):
    calls = []

    class Searcher:
        def search(self, query, **kwargs):
            calls.append(kwargs)
            return []

    summary = run_scoop_scan(
        hypothesis_id="H-materials-no-biomed",
        claim="PMS activation on copper MOF drives persulfate radical chemistry.",
        mechanism="peroxymonosulfate activation radical",
        target_system="PMS copper MOF catalyst",
        field_context="materials chemistry and electrochemistry",
        as_of_year=2026, search_engine=Searcher(), output_dir=tmp_path,
    )
    assert summary.queries_executed
    assert calls
    assert all(call["exclude_biomedical_providers"] is True for call in calls)


def test_ranker_blocks_cross_domain_journals_and_openalex_subjects_before_topk_and_blindspots(tmp_path):
    valid = [
        PaperRecord(
            doi=f"10.7777/pms-valid-{index}",
            title=f"Peroxymonosulfate activation on copper MOF catalyst {index}",
            abstract="PMS activates persulfate radicals on copper oxide sites with DFT kinetics.",
            source="OpenAlex",
            subject_areas=["Physical Sciences", "Chemistry"],
        )
        for index in range(35)
    ]
    noise = [
        PaperRecord(
            doi="10.7777/surgery-generic-terms",
            title="PMS water energy ratio transfer after surgical intervention",
            journal="International Journal of Surgery", source="Crossref",
        ),
        PaperRecord(
            doi="10.7777/cardiology-generic-terms",
            title="Copper MOF energy ratio transfer in heart surgery outcomes",
            journal="Journal of Cardiology", source="OpenAlex",
        ),
        PaperRecord(
            doi="10.7777/economics-generic-terms",
            title="Persulfate electrode energy transfer ratio economics",
            journal="Journal of Economics and Finance", source="Crossref",
        ),
        PaperRecord(
            doi="10.7777/law-generic-terms",
            title="PMS catalyst transfer ratio in legal policy analysis",
            journal="Journal of Law", source="Crossref",
        ),
        PaperRecord(
            doi="10.7777/openalex-health-sciences",
            title="PMS copper MOF energy transfer ratio study",
            subject_areas=["Health Sciences"], source="OpenAlex",
        ),
        PaperRecord(
            doi="10.7777/openalex-social-sciences",
            title="Persulfate radical electrode water energy ratio study",
            subject_areas=["Social Sciences"], source="OpenAlex",
        ),
    ]
    records = noise + valid

    ranked = rank_nearest_competitors(
        "PMS activation on copper MOF drives persulfate radical chemistry.",
        "peroxymonosulfate activation radical",
        records,
        target_system="PMS copper MOF catalyst",
        field_context="materials chemistry and electrochemistry",
        top_k=10,
    )
    noise_dois = {item.doi for item in noise}
    assert len(ranked) == 10
    assert not noise_dois.intersection(row["doi"] for row in ranked)

    class Searcher:
        def search(self, query, **kwargs):
            return records

    class Fetcher:
        def fetch(self, doi, output_dir, **kwargs):
            return SimpleNamespace(
                main_status="ACCESS_FAILED", main_pdf_path=None, main_xml_path=None, main_html_path=None,
            )

    summary = run_scoop_scan(
        hypothesis_id="H-domain-purity",
        claim="PMS activation on copper MOF drives persulfate radical chemistry.",
        mechanism="peroxymonosulfate activation radical",
        target_system="PMS copper MOF catalyst",
        field_context="materials chemistry and electrochemistry",
        as_of_year=2026, limit_per_query=40, top_k=5,
        search_engine=Searcher(), fulltext_fetcher=Fetcher(),
        output_dir=tmp_path / "domain-purity",
    )
    assert len(summary.nearest_competitors) == 5
    assert all(row["doi"] not in noise_dois for row in summary.nearest_competitors)
    assert not noise_dois.intersection(summary.blind_spot_dois)
    assert all(doi.startswith("10.7777/pms-valid-") for doi in summary.blind_spot_dois)


def test_preprint_query_is_short_and_recalls_arxiv_and_chemrxiv(tmp_path):
    queries = build_hypothesis_scoop_queries(
        "PMS activation on copper MOF drives peroxymonosulfate radical chemistry.",
        "peroxymonosulfate activation radical",
        "PMS copper MOF catalyst interface under aqueous conditions",
        as_of_year=2026,
    )
    preprint_query = next(query for query in queries if "Research Square" in query)
    match = __import__("re").search(r"^\(([^()]*)\)", preprint_query)
    assert match is not None
    core_terms = __import__("re").findall(r"[A-Za-z0-9]+", match.group(1))
    assert 3 <= len(core_terms) <= 5
    assert "PMS copper MOF catalyst interface" not in preprint_query
    assert "arXiv" in preprint_query and "ChemRxiv" in preprint_query

    session = MockSession()
    engine = SearchEngine(session=session, run_root=tmp_path)
    engine.search(preprint_query, max_results=20, run_id="short-preprint-query")
    urls = [url for url, _ in session.calls]
    assert ARXIV_API_URL in urls
    arxiv_call = next(kwargs for url, kwargs in session.calls if url == ARXIV_API_URL)
    arxiv_query = arxiv_call["params"]["search_query"]
    assert "all:activation" in arxiv_query and "all:peroxymonosulfate" in arxiv_query
    assert " OR " in arxiv_query
    assert any(
        url == CROSSREF_URL and "type:posted-content" in kwargs.get("params", {}).get("filter", "")
        for url, kwargs in session.calls
    )


def test_biomedical_context_classifier_uses_domain_context_not_generic_terms():
    from find_problem.scoop_scanner import _is_biomedical_context

    assert not _is_biomedical_context(
        "materials chemistry", "PMS copper MOF catalyst",
        "Peroxymonosulfate activation creates persulfate radicals.",
    )
    assert _is_biomedical_context(
        "cardiovascular medicine", "cardiac stent",
        "Clinical evaluation of patient outcomes after surgery.",
    )
    assert _is_biomedical_context("Health Sciences", "clinical biomaterial", "cell response")



def test_math_and_cross_discipline_noise_is_excluded_from_topk():
    records = [
        PaperRecord(
            doi="10.7777/math-journal",
            title="Vacancy mediated electron transfer in copper oxide interface: mathematical spectral density",
            abstract="Spectral density operators and matrix convergence bounds.",
            journal="Journal of Applied Mathematics",
            subject_areas=["Applied Mathematics", "Statistics"],
        ),
        PaperRecord(
            doi="10.7777/psychology",
            title="Vacancy mediated electron transfer in copper oxide interface: behavioral psychometrics",
            abstract="Behavioral and psychological responses.",
            subject_areas=["Psychology", "Behavioral Sciences"],
        ),
        PaperRecord(
            doi="10.7777/food-engineering",
            title="Vacancy mediated electron transfer in copper oxide interface: food process engineering",
            abstract="A food engineering process study.",
            journal="Food Engineering",
            subject_areas=["Food Science", "Agriculture"],
        ),
        PaperRecord(
            doi="10.7777/jmcms",
            title="Vacancy mediated electron transfer in copper oxide interface: JMCMS mathematics",
            abstract="Mathematical computational methods.",
            journal="JMCMS",
        ),
        PaperRecord(
            doi="10.7777/continua",
            title="Vacancy mediated electron transfer in copper oxide interface: continuum mechanics",
            journal="Mechanics of Continua",
        ),
        PaperRecord(
            doi="10.7777/humanities",
            title="Vacancy mediated electron transfer in copper oxide interface: humanities education",
            subject_areas=["Humanities", "Education", "Business"],
        ),
        PaperRecord(
            doi="10.7777/valid-chemistry",
            title="Vacancy mediated electron transfer in copper oxide interface: electrochemical kinetics",
            abstract="Electrode kinetics and solvent coordination.",
            journal="Electrochimica Acta",
            subject_areas=["Chemistry", "Materials Science"],
        ),
    ]
    ranked = rank_nearest_competitors(
        "Vacancy mediated electron transfer in copper oxide interface.",
        "vacancy mediated electron transfer",
        records,
        target_system="copper oxide interface",
        field_context="electrochemical materials",
        top_k=10,
    )
    assert [row["doi"] for row in ranked] == ["10.7777/valid-chemistry"]


def test_pure_mathematics_anchors_need_a_shared_physical_chemistry_anchor():
    pure_math = PaperRecord(
        doi="10.7777/pure-math",
        title="Spectral density operator matrix theorem and convergence bounds",
        abstract="A mathematical operator framework for matrix convergence.",
        journal="Pure Mathematics",
        subject_areas=["Mathematics", "Statistics"],
    )
    assert rank_nearest_competitors(
        "Spectral density operator matrix theorem convergence bound",
        "spectral density operator matrix theorem",
        [pure_math],
        target_system="Hilbert matrix",
        top_k=5,
    ) == []

    chemistry_context = PaperRecord(
        doi="10.7777/chem-math",
        title="Spectral density operator analysis of electron transfer at an electrode",
        abstract="DFT resolves the spectral density during catalytic electron transfer.",
        journal="Journal of Physical Chemistry",
    )
    ranked = rank_nearest_competitors(
        "Spectral density operator electron transfer at an electrode",
        "spectral density operator electron transfer",
        [chemistry_context],
        target_system="electrode",
        top_k=5,
    )
    assert [row["doi"] for row in ranked] == ["10.7777/chem-math"]


def test_resolve_blindspots_cdp_and_triage_keep_recent_direct_competitors(tmp_path, monkeypatch):
    import find_problem.fetcher as fetcher_module
    import find_problem.scoop_scanner as scanner_module

    audit = {
        "hypothesis_id": "H-resolve",
        "target_system": "copper oxide interface",
        "mechanism": "vacancy mediated electron transfer",
        "total_candidates_screened": 42,
        "nearest_competitors": [
            {
                "doi": "10.7777/cdp-success", "title": "A copper oxide methods study",
                "abstract": "A general study of electrode and electron transfer.",
                "year": 2023, "fulltext_status": "ACCESS_FAILED",
            },
            {
                "doi": "10.7777/background", "title": "A general spectral density method framework",
                "abstract": "A mathematical operator theorem and numerical convergence method.",
                "journal": "Journal of Mathematical Methods", "year": 2018,
                "fulltext_status": "ACCESS_FAILED",
            },
            {
                "doi": "10.7777/off-domain", "title": "An unrelated mathematical computation study",
                "abstract": "An unrelated numerical computation and education study.",
                "journal": "JMCMS", "year": 2026, "fulltext_status": "ACCESS_FAILED",
            },
            {
                "doi": "10.7777/recent-direct",
                "title": "Vacancy mediated electron transfer in copper oxide interfaces",
                "abstract": "The same copper oxide target system and mechanism are studied.",
                "year": 2025, "fulltext_status": "ACCESS_FAILED",
            },
        ],
        "blind_spot_dois": [
            "10.7777/cdp-success", "10.7777/background",
            "10.7777/off-domain", "10.7777/recent-direct",
        ],
    }

    monkeypatch.setattr(fetcher_module, "LiteratureFetcher", lambda **kwargs: object())
    calls = []

    def retrieve(record, fetcher, output_dir, *, cdp_html=False):
        calls.append((record.doi, cdp_html))
        return ("OK", "Full-text body with electron transfer.") if record.doi.endswith("cdp-success") else (
            "ACCESS_FAILED", ""
        )

    monkeypatch.setattr(scanner_module, "_retrieve_competitor_fulltext", retrieve)
    audit_path = tmp_path / "scoop_audit.json"
    output_path = tmp_path / "resolved.json"
    triage_path = tmp_path / "triage.json"
    audit_path.write_text(json.dumps(audit), encoding="utf-8")
    triage_path.write_text(json.dumps([
        {"doi": "10.7777/background", "category": "background_theory",
         "reason": "2018 general mathematical method paper; no copper oxide target system."},
        {"doi": "10.7777/off-domain", "category": "off_domain",
         "reason": "JMCMS journal is outside the chemistry/materials/physics scope."},
        {"doi": "10.7777/recent-direct", "category": "background_theory",
         "reason": "Reviewer claims it is background; must be rejected by direct-competitor guard."},
    ]), encoding="utf-8")

    assert main([
        "resolve-blindspots", "--scoop-audit", str(audit_path),
        "--output", str(output_path), "--cdp-html", "--triage", str(triage_path),
        "--retry-fetch", "--output-dir", str(tmp_path / "fulltext"),
    ]) == 0
    resolved = json.loads(output_path.read_text(encoding="utf-8"))
    # --cdp-html is a deprecated compatibility flag; retrieval uses isolated headless HTML.
    assert calls == [("10.7777/cdp-success", False), ("10.7777/background", False),
                     ("10.7777/off-domain", False), ("10.7777/recent-direct", False)]
    assert resolved["nearest_competitors"][0]["fulltext_status"] == "OK"
    assert resolved["blind_spot_dois"] == ["10.7777/recent-direct"]
    assert {row["doi"] for row in resolved["triaged_non_competing"]} == {
        "10.7777/background", "10.7777/off-domain",
    }

def test_scoop_scan_reads_tier2_webvpn_html_without_spending_pdf_quota(tmp_path):
    from find_problem.fetcher import LiteratureFetcher, VpnQuotaLedger

    body_text = (
        "The full text examines vacancy mediated electron transfer at copper oxide interfaces, "
        "compares charge-transfer kinetics under controlled conditions, and discusses the "
        "coordination environment, reproducibility, and limitations of the measured response. "
    )
    article_html = (
        "<html><body><article><h1>Vacancy mediated charge transfer at copper oxide interfaces</h1>"
        "<section><h2>Introduction</h2><p>" + body_text * 6 + "</p></section>"
        "<section><h2>Methods</h2><p>" + body_text * 6 + "</p></section>"
        "<section><h2>Results</h2><p>" + body_text * 6 + "</p></section>"
        "<section><h2>Discussion</h2><p>" + body_text * 6 + "</p></section>"
        "</article></body></html>"
    ).encode("utf-8")

    class OfflineResponse:
        def __init__(self, url, *, status=404, content=b"", payload=None):
            self.status_code = status
            self.url = url
            self.content = content
            self.text = content.decode("utf-8", errors="replace")
            self.headers = {
                "Content-Type": "text/html" if content.lstrip().startswith(b"<")
                else "application/octet-stream"
            }
            self._payload = payload

        def json(self):
            return self._payload if self._payload is not None else {}

    class OfflineSession:
        def __init__(self, handler=None):
            self.handler = handler
            self.calls = []

        def get(self, url, **kwargs):
            self.calls.append((url, kwargs))
            if self.handler is not None:
                return self.handler(url, kwargs)
            return OfflineResponse(url)

    def vpn_handler(url, _kwargs):
        assert "/pdf/" not in url, f"WebVPN PDF route must remain disabled: {url}"
        if "doi/full/10.1021/acs.scoop-tier2" in url:
            return OfflineResponse(url, status=200, content=article_html)
        return OfflineResponse(url)

    vpn_http = OfflineSession(vpn_handler)

    class OfflineVPN:
        def __init__(self, session):
            self.session = session
            self.calls = 0
            self.auth_state = "HEALTHY"

        def ensure_authenticated(self):
            self.calls += 1
            return True

    vpn = OfflineVPN(vpn_http)
    quota_path = tmp_path / "vpn_quota.json"
    fetch_config = {
        "vpn": {
            "cookie_file": str(tmp_path / "vpn-cookies.json"),
            "daily_limit": 7,
            "quota_file": str(quota_path),
        }
    }
    fetch_options = []

    class RecordingFetcher(LiteratureFetcher):
        def fetch(self, doi, output_dir, **kwargs):
            fetch_options.append(dict(kwargs))
            return super().fetch(doi, output_dir, **kwargs)

    fetcher = RecordingFetcher(
        config=fetch_config,
        session=OfflineSession(),
        vpn_session=vpn,
        min_pdf_bytes=32,
    )
    record = PaperRecord(
        doi="10.1021/acs.scoop-tier2",
        title="Vacancy mediated charge transfer at copper oxide interface",
        abstract="Vacancy mediated electron transfer drives charge transfer at a copper oxide interface.",
        source="Offline fixture",
    )

    class Searcher:
        def search(self, _query, **_kwargs):
            return [record]

    summary = run_scoop_scan(
        hypothesis_id="H-scoop-tier2",
        claim="Vacancy mediated charge transfer occurs at a copper oxide interface.",
        mechanism="vacancy mediated charge transfer",
        target_system="copper oxide interface",
        field_context="materials chemistry",
        as_of_year=2026,
        limit_per_query=5,
        top_k=1,
        search_engine=Searcher(),
        fulltext_fetcher=fetcher,
        output_dir=tmp_path / "scoop-fulltext",
    )

    assert len(summary.nearest_competitors) == 1
    assert summary.nearest_competitors[0]["fulltext_status"] == "OK"
    assert vpn.calls == 1
    assert any("doi/full/10.1021/acs.scoop-tier2" in url for url, _ in vpn_http.calls)
    assert not any("/pdf/" in url for url, _ in vpn_http.calls)
    assert fetch_options and fetch_options[0]["oa_only"] is False
    assert fetch_options[0]["require_pdf"] is False
    assert fetch_options[0]["allow_vpn_pdf"] is False
    assert VpnQuotaLedger(quota_path, daily_limit=7).usage()["used"] == 0
    assert not quota_path.exists()


def test_scoop_scan_cli_preserves_configured_webvpn_cookie_settings(tmp_path, monkeypatch):
    import argparse

    import find_problem.cli as cli_module
    import find_problem.fetcher as fetcher_module
    import find_problem.hypothesis_loop as loop_module
    import find_problem.search_engine as search_module
    import find_problem.scoop_scanner as scanner_module

    config = {
        "vpn": {
            "cookie_file": str(tmp_path / "configured-cookies.json"),
            "daily_limit": 9,
            "quota_file": str(tmp_path / "configured-quota.json"),
        }
    }
    captured = {}
    state = SimpleNamespace(
        status=SimpleNamespace(value="ITERATING"),
        attempts=[],
        open_problem=SimpleNamespace(field_context="materials chemistry"),
    )

    class CapturingFetcher:
        def __init__(self, *, config):
            captured["fetcher_config"] = config

    class CapturingSearchEngine:
        def __init__(self, *, config, run_root):
            captured["search_config"] = config
            captured["search_root"] = run_root

    summary = SimpleNamespace(
        queries_executed=["q1", "q2", "q3", "q4"],
        total_candidates_screened=0,
        preprint_candidates_screened=0,
        nearest_competitors=[],
        blind_spot_dois=[],
        coverage_sufficient=False,
        to_dict=lambda: {"queries_executed": ["q1", "q2", "q3", "q4"]},
    )

    monkeypatch.setattr(cli_module, "_load_config", lambda _path: config)
    monkeypatch.setattr(loop_module, "load_loop_state", lambda _path: state)
    monkeypatch.setattr(fetcher_module, "LiteratureFetcher", CapturingFetcher)
    monkeypatch.setattr(search_module, "SearchEngine", CapturingSearchEngine)

    def fake_run_scoop_scan(**kwargs):
        captured["fulltext_fetcher"] = kwargs["fulltext_fetcher"]
        return summary

    monkeypatch.setattr(scanner_module, "run_scoop_scan", fake_run_scoop_scan)
    args = argparse.Namespace(
        state=str(tmp_path / "loop.json"),
        hypothesis_id="H-config-preserved",
        claim="A test claim.",
        mechanism="test mechanism",
        target_system="test system",
        limit_per_query=5,
        top_k=1,
        config="unused-sources.yaml",
        output=str(tmp_path / "scoop_audit.json"),
        cdp_html=False,
    )

    assert cli_module._scoop_scan(args) == 0
    assert captured["fetcher_config"] == config
    assert captured["fetcher_config"]["vpn"]["cookie_file"] == config["vpn"]["cookie_file"]
    assert captured["fetcher_config"]["vpn"]["daily_limit"] == 9




def test_competitor_fulltext_uses_webvpn_html_and_explicitly_disables_pdf_quota(tmp_path):
    from find_problem.scoop_scanner import _retrieve_competitor_fulltext

    paragraph = "Full text records methods, results, controls and uncertainty in this study. "
    sections = "".join(
        f"<section><h2>{heading}</h2><p>{paragraph * 8}</p></section>"
        for heading in ("Introduction", "Methods", "Results", "Discussion")
    )
    html = "<html><body><article><h1>Full article</h1>" + sections + "</article></body></html>"
    calls = []

    class FakeFetcher:
        def fetch(self, doi, output_dir, **kwargs):
            calls.append((doi, kwargs))
            output_dir.mkdir(parents=True, exist_ok=True)
            article_path = output_dir / "paper.article.html"
            article_path.write_text(html, encoding="utf-8")
            return SimpleNamespace(
                main_status="OK",
                main_pdf_path=None,
                main_xml_path=None,
                main_html_path=str(article_path),
                method_used="Tier2_WebVPN_HTML",
            )

    status, text = _retrieve_competitor_fulltext(
        PaperRecord(doi="10.1016/j.sample"), FakeFetcher(), tmp_path / "fulltext",
    )

    assert status == "OK"
    assert "Full text records methods" in text
    assert len(calls) == 1
    assert calls[0][0] == "10.1016/j.sample"
    assert calls[0][1]["oa_only"] is False
    assert calls[0][1]["require_pdf"] is False
    assert calls[0][1]["allow_vpn_pdf"] is False
    assert calls[0][1]["include_si"] is False


def test_resolve_blindspots_reads_unread_dois_without_cdp_flag(tmp_path):
    from find_problem.scoop_scanner import resolve_blindspots

    doi = "10.5555/unread"
    paragraph = "The full article covers experimental methods, results, discussion and controls. "
    sections = "".join(
        f"<section><h2>{heading}</h2><p>{paragraph * 8}</p></section>"
        for heading in ("Introduction", "Methods", "Results", "Discussion")
    )
    html = "<html><body><article><h1>Full article</h1>" + sections + "</article></body></html>"
    calls = []

    class FakeFetcher:
        def fetch(self, requested_doi, output_dir, **kwargs):
            calls.append((requested_doi, kwargs))
            output_dir.mkdir(parents=True, exist_ok=True)
            article_path = output_dir / "paper.article.html"
            article_path.write_text(html, encoding="utf-8")
            return SimpleNamespace(
                main_status="OK",
                main_pdf_path=None,
                main_xml_path=None,
                main_html_path=str(article_path),
                method_used="Tier2_Headless_HTML",
            )

    audit = {
        "blind_spot_dois": [doi],
        "nearest_competitors": [{"doi": doi, "title": "Unread related paper"}],
        "triaged_non_competing": [],
    }
    resolved = resolve_blindspots(
        audit, fulltext_fetcher=FakeFetcher(), as_of_year=2026,
        output_dir=tmp_path / "blindspots",
    )

    assert calls
    assert calls[0][1]["oa_only"] is False
    assert calls[0][1]["allow_vpn_pdf"] is False
    assert resolved["blind_spot_dois"] == []
    assert resolved["fulltext_resolved_dois"] == [doi]
    assert resolved["headless_html_resolved_dois"] == [doi]
    assert resolved["nearest_competitors"][0]["fulltext_method"] == "Tier2_Headless_HTML"


def test_si_doi_follows_parent_already_confirmed_non_competing():
    from find_problem.scoop_scanner import resolve_blindspots

    parent = "10.1021/example.main"
    supporting = parent + ".s001"
    audit = {
        "blind_spot_dois": [supporting],
        "nearest_competitors": [{"doi": supporting, "title": "Supporting information"}],
        "triaged_non_competing": [{
            "doi": parent,
            "category": "off_domain",
            "reason": "Parent full text was reviewed and confirmed unrelated.",
        }],
    }

    resolved = resolve_blindspots(audit, as_of_year=2026)

    assert resolved["blind_spot_dois"] == []
    assert any(
        row["doi"] == supporting
        and row["parent_doi"] == parent
        and row["category"] == "si_of_non_competing_parent"
        for row in resolved["triaged_non_competing"]
    )



def test_resolve_blindspots_triage_is_local_only_by_default(tmp_path, monkeypatch):
    import find_problem.fetcher as fetcher_module
    import find_problem.scoop_scanner as scanner_module

    parent = "10.7777/off-domain"
    supporting = parent + ".s001"
    audit = {
        "hypothesis_id": "H-local-triage",
        "target_system": "copper oxide interface",
        "mechanism": "vacancy mediated electron transfer",
        "blind_spot_dois": [parent, supporting],
        "nearest_competitors": [
            {"doi": parent, "title": "An unrelated numerical computation study",
             "abstract": "A general numerical method with no material target system.",
             "journal": "JMCMS", "year": 2018},
            {"doi": supporting, "title": "Supporting information",
             "abstract": "Supplementary information for the parent study.",
             "journal": "JMCMS", "year": 2018},
        ],
        "triaged_non_competing": [],
    }
    audit_path = tmp_path / "scoop_audit.json"
    triage_path = tmp_path / "triage.json"
    output_path = tmp_path / "resolved.json"
    audit_path.write_text(json.dumps(audit), encoding="utf-8")
    triage_path.write_text(json.dumps([{
        "doi": parent, "category": "off_domain",
        "reason": "The JMCMS numerical-method article is outside the target materials domain.",
    }]), encoding="utf-8")

    def unexpected_fetcher(**_kwargs):
        raise AssertionError("local triage must not initialize a full-text fetcher")

    def unexpected_retrieval(*_args, **_kwargs):
        raise AssertionError("local triage must not start full-text retrieval")

    monkeypatch.setattr(fetcher_module, "LiteratureFetcher", unexpected_fetcher)
    monkeypatch.setattr(scanner_module, "_retrieve_competitor_fulltext", unexpected_retrieval)

    assert main([
        "resolve-blindspots", "--scoop-audit", str(audit_path),
        "--output", str(output_path), "--triage", str(triage_path),
    ]) == 0

    resolved = json.loads(output_path.read_text(encoding="utf-8"))
    assert resolved["blind_spot_dois"] == []
    assert any(row["doi"] == parent for row in resolved["triaged_non_competing"])
    assert any(
        row["doi"] == supporting and row["parent_doi"] == parent
        and row["category"] == "si_of_non_competing_parent"
        for row in resolved["triaged_non_competing"]
    )



def test_astesj_journal_and_doi_prefix_are_excluded_without_subject_metadata():
    valid = [
        PaperRecord(
            doi=f"10.7777/valid.{index}",
            title=f"Vacancy mediated charge transfer in copper oxide interface {index}",
            abstract="Copper oxide interfaces show vacancy controlled electron transfer.",
            source="OpenAlex",
        )
        for index in range(10)
    ]
    astesj_by_doi = PaperRecord(
        doi="https://doi.org/10.25046/ASTESJ.1",
        title="Vacancy mediated charge transfer in copper oxide interface",
        abstract="Copper oxide interfaces show vacancy controlled electron transfer.",
        journal="ASTESJ",
        source="OpenAlex",
    )
    astesj_by_journal = PaperRecord(
        doi="10.7777/astesj-name.1",
        title="Vacancy mediated charge transfer in copper oxide interface",
        abstract="Copper oxide interfaces show vacancy controlled electron transfer.",
        journal="Advances in Science, Technology and Engineering Systems",
        source="Crossref",
    )

    ranked = rank_nearest_competitors(
        "A copper oxide interface enables vacancy mediated charge transfer study effects.",
        "vacancy mediated charge transfer",
        [astesj_by_doi, astesj_by_journal, *valid],
        target_system="copper oxide interface",
        top_k=10,
    )

    assert len(ranked) == 10
    assert all(row["doi"].startswith("10.7777/valid.") for row in ranked)

def test_meeting_abstract_records_are_filtered_before_top_k():
    from find_problem.search_engine import _is_non_research_record

    assert _is_non_research_record("journal-article", "10.1149/ma2020-01181158mtgabs")
    assert _is_non_research_record("proceedings-abstract", "10.7777/proceedings")
    assert _is_non_research_record("meeting-abstract", "10.7777/meeting")
    assert _is_non_research_record(
        "journal-article", "10.7777/meeting-journal", "Meeting Abstracts",
    )
    assert not _is_non_research_record(
        "journal-article", "10.7777/regular-article", "Journal of Materials Research",
    )
    engine = SearchEngine()
    record = engine._openalex_record({
        "doi": "10.7777/venue-abstract",
        "title": "Vacancy mediated charge transfer in copper oxide",
        "type": "journal-article",
        "primary_location": {"source": {"display_name": "Meeting Abstracts"}},
    })
    assert record is None

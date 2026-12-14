from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from find_problem.fetcher import (
    PROXY_BASES, LiteratureFetcher, identify_publisher, is_valid_pdf,
)
from find_problem.schemas import MainFetchStatus, PaperRecord, SIFetchStatus
from find_problem.search_engine import SearchEngine, normalize_doi, normalize_title
from find_problem.vpn_session import is_webvpn_login_response
from find_problem import extractor as extractor_module
from find_problem.extractor import LiteratureExtractor


class FakeResponse:
    def __init__(self, *, status=200, content=b"", url="https://example.test/resource",
                 payload=None, headers=None, text=None):
        self.status_code = status
        self.content = content
        self.url = url
        self._payload = payload
        self.headers = headers or {}
        self.text = text if text is not None else content.decode("utf-8", errors="replace")

    def json(self):
        if self._payload is not None:
            return self._payload
        return json.loads(self.text)


class QueueSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.headers = {}

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if not self.responses:
            raise AssertionError(f"Unexpected HTTP request: {url}")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class RoutingSession:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []
        self.headers = {}

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.handler(url, kwargs)


class FakeVPN:
    def __init__(self, session, state="HEALTHY", events=None):
        self.session = session
        self.auth_state = state
        self.calls = 0
        self.events = events

    def ensure_authenticated(self):
        self.calls += 1
        if self.events is not None:
            self.events.append("vpn-auth")
        return self.auth_state == "HEALTHY"


def pdf_bytes():
    return b"%PDF-1.7\n" + b"x" * 250_000


def test_doi_and_title_normalization():
    assert normalize_doi(" https://doi.org/10.1234/ABC.Def?src=x ") == "10.1234/abc.def"
    assert normalize_doi("DOI: 10.1234/ABC.Def.") == "10.1234/abc.def"
    assert normalize_title("A Study:  Crystal-growth & Kinetics!") == "a study crystal growth kinetics"
    assert normalize_doi("NOT_REPORTED") == ""


def test_openalex_crossref_deduplicate_and_persist_results(tmp_path):
    def handler(url, kwargs):
        if "api.openalex.org/works" in url:
            return FakeResponse(payload={"results": [{
                "doi": "https://doi.org/10.1234/ABC.1",
                "title": "A Crystal Growth Study",
                "publication_year": 2025,
                "authorships": [{"author": {"display_name": "A. Researcher"}}],
                "primary_location": {"source": {"display_name": "Journal of Tests"}},
                "locations": [{"pdf_url": "https://oa.test/article.pdf"}],
                "best_oa_location": {"pdf_url": "https://oa.test/article.pdf"},
                "abstract_inverted_index": {"Kinetics": [1], "Growth": [0]},
            }]})
        if "api.crossref.org/works" in url:
            return FakeResponse(payload={"message": {"items": [{
                "DOI": "10.1234/abc.1",
                "title": ["A Crystal Growth Study"],
                "published-print": {"date-parts": [[2025, 4, 1]]},
                "container-title": ["Journal of Tests"],
                "author": [{"given": "A.", "family": "Researcher"}],
                "abstract": "<jats:p>Measured crystal growth.</jats:p>",
                "link": [{"URL": "https://publisher.test/article.pdf",
                          "content-type": "application/pdf"}],
            }]}})
        if "esearch.fcgi" in url:
            return FakeResponse(payload={"esearchresult": {"idlist": []}})
        if "europepmc" in url:
            return FakeResponse(payload={"resultList": {"result": []}})
        raise AssertionError(url)

    session = RoutingSession(handler)
    engine = SearchEngine(session=session, run_root=tmp_path)
    results = engine.search(
        "crystal growth kinetics", year_from=2024, year_to=2026,
        journal="Journal of Tests", max_results=10, run_id="run-dedup",
    )

    assert len(results) == 1
    assert results[0].doi == "10.1234/abc.1"
    assert results[0].year == 2025
    assert results[0].source == "OpenAlex;Crossref"
    assert results[0].abstract != "NOT_REPORTED"
    result_file = tmp_path / "run-dedup" / "search_results.json"
    payload = json.loads(result_file.read_text(encoding="utf-8"))
    assert payload["result_count"] == 1
    assert payload["results"][0]["doi"] == "10.1234/abc.1"


def test_search_deduplicates_by_normalized_title_when_doi_is_missing():
    records = [
        PaperRecord(title="A Study of Crystal-Growth", source="OpenAlex"),
        PaperRecord(title="A study of crystal growth!", source="Crossref", abstract="Abstract"),
    ]
    merged = SearchEngine._merge_records(records)
    assert len(merged) == 1
    assert merged[0].abstract == "Abstract"
    assert merged[0].source == "OpenAlex;Crossref"


def test_search_does_not_collapse_distinct_records_without_dois():
    merged = SearchEngine._merge_records([
        PaperRecord(title="A distinct first result"),
        PaperRecord(title="A distinct second result"),
    ])
    assert len(merged) == 2


def test_search_year_and_journal_filters_are_applied(tmp_path):
    def handler(url, kwargs):
        if "openalex" in url:
            return FakeResponse(payload={"results": [
                {"doi": "10.1/a", "title": "A", "publication_year": 2020,
                 "primary_location": {"source": {"display_name": "Other"}}},
                {"doi": "10.1/b", "title": "B", "publication_year": 2025,
                 "primary_location": {"source": {"display_name": "Target Journal"}}},
            ]})
        if "crossref" in url:
            return FakeResponse(payload={"message": {"items": []}})
        if "esearch.fcgi" in url:
            return FakeResponse(payload={"esearchresult": {"idlist": []}})
        if "europepmc" in url:
            return FakeResponse(payload={"resultList": {"result": []}})
        raise AssertionError(url)

    engine = SearchEngine(session=RoutingSession(handler), run_root=tmp_path)
    papers = engine.search("test", year_from=2024, journal="Target Journal", run_id="filtered")
    assert [paper.doi for paper in papers] == ["10.1/b"]


def test_oa_attempt_precedes_webvpn_fallback_and_only_verified_pdf_succeeds(tmp_path):
    timeline = []

    def handler(url, kwargs):
        timeline.append(url)
        if url == "https://oa.test/article.pdf":
            return FakeResponse(content=b"<html>publisher paywall</html>",
                                headers={"Content-Type": "text/html"})
        if "europepmc" in url:
            return FakeResponse(payload={"resultList": {"result": []}})
        if "esearch.fcgi" in url:
            return FakeResponse(payload={"esearchresult": {"idlist": []}})
        if "api.openalex.org" in url:
            return FakeResponse(status=404, content=b"not found")
        raise AssertionError(url)

    oa = RoutingSession(handler)
    vpn_http = QueueSession([
        FakeResponse(status=404, content=b"HTML full text unavailable"),
        FakeResponse(status=404, content=b"Alternative HTML route unavailable"),
        FakeResponse(content=pdf_bytes(), headers={"Content-Type": "application/pdf"}),
    ])
    vpn = FakeVPN(vpn_http, events=timeline)
    fetcher = LiteratureFetcher(
        config={"vpn": {"quota_file": str(tmp_path / "isolated-vpn-quota.json")}},
        session=oa, vpn_session=vpn, min_pdf_bytes=100,
    )
    paper = PaperRecord(doi="10.1021/example", open_access_pdf="https://oa.test/article.pdf")

    result = fetcher.fetch(
        "10.1021/example", tmp_path, paper=paper, include_si=False, allow_vpn_pdf=True,
    )

    assert result.main_status is MainFetchStatus.OK
    assert result.method_used == "Tier2_UCAS_WebVPN"
    assert result.main_pdf_path is not None
    assert timeline.index("https://oa.test/article.pdf") < timeline.index("vpn-auth")
    assert vpn.calls == 1
    assert vpn_http.calls[0][0] == PROXY_BASES["acs"] + "doi/full/10.1021/example"
    assert vpn_http.calls[1][0] == PROXY_BASES["acs"] + "doi/10.1021/example"
    assert vpn_http.calls[2][0] == PROXY_BASES["acs"] + "doi/pdf/10.1021/example"


def test_publisher_html_route_registry_covers_major_publishers():
    fetcher = LiteratureFetcher()
    expected = {
        "10.1063/": "aip", "10.1103/": "aps", "10.1093/": "oup",
        "10.1088/": "iop", "10.1080/": "tandf", "10.3390/": "mdpi",
        "10.3389/": "frontiers", "10.26599/": "sciopen",
        "10.2139/": "ssrn", "10.26434/": "chemrxiv",
    }
    for prefix, publisher in expected.items():
        assert identify_publisher(prefix + "example") == publisher

    acs = fetcher._build_publisher_html_candidates("10.1021/example")
    wiley = fetcher._build_publisher_html_candidates("10.1002/example")
    rsc = fetcher._build_publisher_html_candidates("10.1039/d6eb00186f")
    assert acs[0].endswith("/doi/full/10.1021/example")
    assert acs[1].endswith("/doi/10.1021/example")
    assert wiley[0].endswith("/doi/full/10.1002/example")
    assert not any("/doi/epdf/" in url for url in wiley)
    assert any("/en/content/articlehtml/2026/eb/d6eb00186f" in url for url in rsc)


def test_elsevier_pii_html_route_is_derived_from_paper_landing_urls():
    fetcher = LiteratureFetcher()
    paper = PaperRecord(
        doi="10.1016/j.jnoncrysol.2026.123456",
        urls=["https://www.sciencedirect.com/science/article/pii/S0022309326001234"],
    )
    candidates = fetcher._build_publisher_html_candidates(paper.doi, paper)

    assert candidates[0].endswith("/science/article/pii/S0022309326001234")


def test_rsc_landing_extracts_articlehtml_link_before_generic_fallback():
    from find_problem.fetcher import _response_html

    base = PROXY_BASES["rsc"]
    article = (
        "<article><h1>RSC Communication</h1>"
        + "".join(
            "<p>" + ("Substantive research text and reported experimental evidence. " * 60) + "</p>"
            for _ in range(5)
        )
        + "</article>"
    )
    landing = FakeResponse(
        url=base + "doi/10.1039/d6eb00186f",
        content=(
            '<html><body><a href="https://pubs.rsc.org/en/content/articlehtml/2026/eb/d6eb00186f">'
            "Read HTML</a></body></html>"
        ).encode(),
    )
    vpn_http = QueueSession([
        landing,
        FakeResponse(content=article.encode(), url=base + "en/content/articlehtml/2026/eb/d6eb00186f"),
    ])
    fetcher = LiteratureFetcher(vpn_session=FakeVPN(vpn_http))

    html, status, candidates = fetcher._webvpn_fetch_html("10.1039/d6eb00186f")

    assert status == "OK"
    assert html == article
    assert any("articlehtml/2026/eb/d6eb00186f" in url for url in candidates)
    assert vpn_http.calls[1][0].endswith("articlehtml/2026/eb/d6eb00186f")


def test_rsc_doi_fallback_derives_article_pdf_url_for_2026_and_2019():
    base = PROXY_BASES["rsc"]
    urls_2026 = LiteratureFetcher._build_rsc_webvpn_candidate_urls(
        base=base, clean_doi="10.1039/d6eb00186f",
        landing_url=f"{base}doi/10.1039/d6eb00186f",
    )
    urls_2019 = LiteratureFetcher._build_rsc_webvpn_candidate_urls(
        base=base, clean_doi="10.1039/c9ta01234b",
        landing_url=f"{base}doi/10.1039/c9ta01234b",
    )
    assert urls_2026 == [f"{base}en/content/articlepdf/2026/eb/d6eb00186f"]
    assert urls_2019 == [f"{base}en/content/articlepdf/2019/ta/c9ta01234b"]


def test_rsc_html_links_and_citation_meta_keep_priority_and_dedupe():
    base = PROXY_BASES["rsc"]
    html = (
        '<meta name="citation_pdf_url" content="https://pubs.rsc.org/en/content/articlepdf/2026/eb/d6eb00186f">'
        '<a href="/http/1DE1aiIwAFgOEEMKH7ntgyvONzR19UVjM/en/content/articlepdf/2026/eb/d6eb00186f?page=search">PDF</a>'
    )
    urls = LiteratureFetcher._build_rsc_webvpn_candidate_urls(
        base=base, clean_doi="10.1039/d6eb00186f",
        landing_url=f"{base}doi/10.1039/d6eb00186f",
        response_url=f"{base}en/content/articlehtml/2026/eb/d6eb00186f",
        response_html=html,
    )
    assert urls[0].endswith("articlepdf/2026/eb/d6eb00186f?page=search")
    assert urls[1].endswith("articlepdf/2026/eb/d6eb00186f")
    assert len(urls) == 2


def test_rsc_landing_login_redirect_sets_auth_expired_without_pdf_attempt():
    base = PROXY_BASES["rsc"]
    login = FakeResponse(
        status=200, url="https://sep.ucas.ac.cn/login",
        content=b"<html>Unified identity login</html>",
        headers={"Content-Type": "text/html"},
    )
    http = QueueSession([login])
    vpn = FakeVPN(http)
    fetcher = LiteratureFetcher(vpn_session=vpn, min_pdf_bytes=100)

    body, status, candidates = fetcher._webvpn_download("10.1039/d6eb00186f")

    assert body is None
    assert status == "AUTH_EXPIRED"
    assert candidates == []
    assert len(http.calls) == 1
    assert is_webvpn_login_response(login)


def test_rsc_landing_without_pdf_link_uses_derived_url():
    base = PROXY_BASES["rsc"]
    landing = FakeResponse(
        url=f"{base}en/content/articlelanding/2026/eb/d6eb00186f",
        content=b"<html><body>No PDF anchor</body></html>",
        headers={"Content-Type": "text/html"},
    )
    pdf = FakeResponse(content=pdf_bytes(), headers={"Content-Type": "application/pdf"})
    http = QueueSession([landing, pdf])
    fetcher = LiteratureFetcher(vpn_session=FakeVPN(http), min_pdf_bytes=100)

    body, status, urls = fetcher._webvpn_download("10.1039/d6eb00186f")

    assert body == pdf.content
    assert status == "OK"
    assert urls == [f"{base}en/content/articlepdf/2026/eb/d6eb00186f"]
    assert http.calls[1][0] == urls[0]


def test_http_401_and_sep_login_detection():
    assert is_webvpn_login_response(FakeResponse(status=401))
    assert is_webvpn_login_response(FakeResponse(
        status=200, url="https://sep.ucas.ac.cn/login",
        content=b"<html>Sign in</html>", headers={"Content-Type": "text/html"},
    ))
    assert not is_webvpn_login_response(FakeResponse(
        status=200, url="https://publisher.test/article",
        content=b"<html>Publisher article</html>", headers={"Content-Type": "text/html"},
    ))


def test_corrupt_or_html_payloads_are_rejected_even_after_all_tiers(tmp_path):
    def handler(url, kwargs):
        if url == "https://oa.test/paper.pdf":
            return FakeResponse(content=b"<html>login</html>", headers={"Content-Type": "text/html"})
        if "europepmc" in url:
            return FakeResponse(payload={"resultList": {"result": []}})
        if "esearch.fcgi" in url:
            return FakeResponse(payload={"esearchresult": {"idlist": []}})
        if "api.openalex.org" in url:
            return FakeResponse(status=404, content=b"not found")
        raise AssertionError(url)

    oa = RoutingSession(handler)
    vpn_http = QueueSession([FakeResponse(content=b"not a pdf" + b"x" * 300_000)])
    fetcher = LiteratureFetcher(
        session=oa, vpn_session=FakeVPN(vpn_http),
        edge_cdp_fallback=lambda _doi, _urls: b"<html>browser login</html>",
        min_pdf_bytes=100,
    )
    result = fetcher.fetch(
        "10.1021/example", tmp_path,
        paper=PaperRecord(doi="10.1021/example", open_access_pdf="https://oa.test/paper.pdf"),
        include_si=False,
    )
    assert result.main_status is MainFetchStatus.ACCESS_FAILED
    assert result.main_pdf_path is None
    assert result.method_used == "NOT_REPORTED"


def test_pdf_magic_and_minimum_size_validation():
    assert is_valid_pdf(pdf_bytes(), minimum_size=100)
    assert not is_valid_pdf(b"%PDF-1.7\nshort", minimum_size=100)
    assert not is_valid_pdf(b"<html>" + b"x" * 1000, minimum_size=100)


def test_extractor_tags_pdf_sections_captions_and_si_chunks(monkeypatch, tmp_path):
    pages = {
        "main.pdf": (
            "A Carefully Measured Paper\nAbstract\nWe report a measured anomaly.\n"
            "1. Results\nThe signal increases with temperature.\n"
            "2. Discussion\nThe mechanism remains unresolved.\n"
            "3. Methods\nSamples were measured in triplicate.\n"
            "Figure 1: Temperature dependence of the measured signal.\n"
            "Table 1: Fitted parameters and uncertainties.\n"
            "4. Limitations and Outlook\nThe sample size was limited.\n"
        ),
        "si.pdf": "Supporting Information\nAdditional controls are reported here.\n",
    }
    monkeypatch.setattr(
        extractor_module, "_pdf_pages",
        lambda path: [pages[Path(path).name]],
    )
    paper = LiteratureExtractor().extract(
        "10.1234/test", pdf_path=tmp_path / "main.pdf",
        si_pdf_paths=[tmp_path / "si.pdf"],
    )
    section_map = {section.title: section.text for section in paper.sections}
    assert "[Main Text, p.1]" in section_map["Title"]
    assert "[Main Text, p.1]" in section_map["Results"]
    assert "[Main Text, p.1]" in section_map["Discussion"]
    assert "[Main Text, p.1]" in section_map["Methods"]
    assert "[SI, p.1]" in section_map["Unclassified"]
    assert any(item.label.lower().startswith("figure") for item in paper.figures_tables)
    assert any(item.label.lower().startswith("table") for item in paper.figures_tables)
    assert paper.stated_limitations


def test_extractor_reads_pmc_xml_and_marks_unpaginated_source_as_xml(tmp_path):
    xml = tmp_path / "article.xml"
    xml.write_text(
        """<article><front><article-meta><title-group><article-title>XML Article Title</article-title></title-group>
        <abstract><p>XML abstract text.</p></abstract></article-meta></front>
        <body><sec><title>Results</title><p>XML result paragraph.</p></sec>
        <sec><title>Discussion</title><p>XML discussion paragraph.</p></sec></body>
        <fig><label>Figure 2</label><caption><p>XML figure caption.</p></caption></fig>
        <table-wrap><label>Table 1</label><caption><p>XML table caption.</p></caption></table-wrap>
        </article>""", encoding="utf-8",
    )
    paper = LiteratureExtractor().extract("10.1234/xml", xml_path=xml)
    assert any(section.title == "Title" and "XML Article Title" in section.text for section in paper.sections)
    assert any("[Main Text, p.XML]" in section.text for section in paper.sections)
    assert {item.kind for item in paper.figures_tables} == {"figure", "table"}



def test_openalex_citing_uses_publication_date_sort_without_search_parameter():
    session = QueueSession([
        FakeResponse(payload={"id": "https://openalex.org/W123"}),
        FakeResponse(payload={"results": [], "meta": {"next_cursor": None}}),
    ])
    engine = SearchEngine(session=session)

    assert engine._openalex_citing(["10.1234/seed"], limit=10) == []

    params = session.calls[1][1]["params"]
    assert params["sort"] == "publication_date:desc"
    assert "search" not in params


def test_elsevier_official_api_returns_fulltext_xml_without_pdf_quota(tmp_path, monkeypatch):
    monkeypatch.setenv("ELSEVIER_API_KEY", "test-elsevier-key")
    doi = "10.1016/j.example.2026.123456"
    full_text = " ".join(f"researchword{index}" for index in range(650))
    xml = (
        "<full-text-retrieval-response><originalText><article><body><section>"
        f"<para>{full_text}</para>"
        "</section></body></article></originalText></full-text-retrieval-response>"
    ).encode("utf-8")
    session = QueueSession([FakeResponse(content=xml)])
    quota_file = tmp_path / "vpn_quota.json"
    fetcher = LiteratureFetcher(
        session=session, vpn_session=FakeVPN(QueueSession([])),
        config={
            "retrieval": {"enable_headless_html": False},
            "vpn": {"quota_file": str(quota_file), "daily_limit": 0},
        },
        min_pdf_bytes=100,
    )

    result = fetcher.fetch(
        doi, tmp_path / "fetched", include_si=False, max_vpn_downloads=0,
    )

    assert result.main_status == MainFetchStatus.OK
    assert result.method_used == "Tier1_Elsevier_API"
    assert result.main_xml_path.endswith(".elsevier.xml")
    assert Path(result.main_xml_path).read_bytes() == xml
    assert result.main_pdf_path is None
    assert fetcher.vpn.calls == 0
    assert len(session.calls) == 1
    url, kwargs = session.calls[0]
    assert url == f"https://api.elsevier.com/content/article/doi/{doi}"
    assert kwargs["headers"] == {
        "X-ELS-APIKey": "test-elsevier-key", "Accept": "text/xml",
    }
    assert not quota_file.exists()


def test_elsevier_api_is_skipped_without_key_or_network_side_effect(tmp_path, monkeypatch):
    monkeypatch.delenv("ELSEVIER_API_KEY", raising=False)
    session = QueueSession([])
    fetcher = LiteratureFetcher(session=session, vpn_session=FakeVPN(QueueSession([])))

    assert fetcher._fetch_elsevier_api_xml(
        "10.1016/j.example.2026.123456", tmp_path,
    ) is None
    assert session.calls == []



def test_openalex_uses_page_number_pagination_without_api_key(monkeypatch):
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    first_page = [{
        "doi": f"10.7777/page-one-{index}",
        "title": f"First copper oxide result {index}",
    } for index in range(25)]
    session = QueueSession([
        FakeResponse(payload={"results": first_page}),
        FakeResponse(payload={"results": [{
            "doi": "10.7777/page-two", "title": "Second copper oxide result",
        }]}),
    ])
    engine = SearchEngine(session=session)

    results = engine._openalex("copper oxide", None, None, 26)

    assert len(results) == 26
    assert results[-1].doi == "10.7777/page-two"
    params = [call[1]["params"] for call in session.calls]
    assert [item["page"] for item in params] == [1, 2]
    assert all("cursor" not in item for item in params)


def test_openalex_retries_page_one_after_cursor_401(monkeypatch):
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    session = QueueSession([
        FakeResponse(status=401, content=b"cursor authentication required"),
        FakeResponse(payload={"results": [{
            "doi": "10.7777/fallback", "title": "Fallback copper oxide result",
        }]}),
    ])
    engine = SearchEngine(config={"openalex_api_key": "test-key"}, session=session)

    results = engine._openalex("copper oxide", None, None, 1)

    assert [record.doi for record in results] == ["10.7777/fallback"]
    cursor_params = session.calls[0][1]["params"]
    fallback_params = session.calls[1][1]["params"]
    assert cursor_params["cursor"] == "*"
    assert fallback_params["page"] == 1
    assert "cursor" not in fallback_params


def test_openalex_citing_uses_page_one_without_api_key(monkeypatch):
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    session = QueueSession([
        FakeResponse(payload={"id": "https://openalex.org/W123"}),
        FakeResponse(payload={"results": [], "meta": {"next_cursor": None}}),
    ])
    engine = SearchEngine(session=session)

    assert engine._openalex_citing(["10.1234/seed"], limit=10) == []

    params = session.calls[1][1]["params"]
    assert params["page"] == 1
    assert "cursor" not in params


def test_openalex_citing_falls_back_to_page_one_after_cursor_401(monkeypatch):
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    session = QueueSession([
        FakeResponse(payload={"id": "https://openalex.org/W123"}),
        FakeResponse(status=401, content=b"cursor authentication required"),
        FakeResponse(payload={"results": [], "meta": {"next_cursor": None}}),
    ])
    engine = SearchEngine(config={"openalex_api_key": "test-key"}, session=session)

    assert engine._openalex_citing(["10.1234/seed"], limit=10) == []

    cursor_params = session.calls[1][1]["params"]
    fallback_params = session.calls[2][1]["params"]
    assert cursor_params["cursor"] == "*"
    assert fallback_params["page"] == 1
    assert "cursor" not in fallback_params

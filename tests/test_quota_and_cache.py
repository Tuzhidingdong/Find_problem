from __future__ import annotations

import json
from pathlib import Path

import pytest

from find_problem.extractor import LiteratureExtractor
from find_problem.fetcher import LiteratureFetcher, VpnQuotaLedger
from find_problem.schemas import MainFetchStatus


PMC_XML = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<article><front><article-meta/></front><body>'
    b'<sec><title>Results</title><p>Observed result.</p></sec>'
    b'</body></article>'
)


class FakeResponse:
    def __init__(self, *, status=200, content=b"", payload=None):
        self.status_code = status
        self.content = content
        self._payload = payload
        self.url = "https://example.test/resource"
        self.text = content.decode("utf-8", errors="replace")

    def json(self):
        return self._payload


class RoutingSession:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.handler(url, kwargs)


class FakeVPN:
    def __init__(self):
        self.calls = 0
        self.auth_state = "HEALTHY"
        self.session = None

    def ensure_authenticated(self):
        self.calls += 1
        return True


def empty_metadata_handler(url, kwargs):
    if "europepmc" in url:
        return FakeResponse(payload={"resultList": {"result": []}})
    if "esearch.fcgi" in url:
        return FakeResponse(payload={"esearchresult": {"idlist": []}})
    if "api.openalex.org" in url:
        return FakeResponse(status=404, content=b"")
    raise AssertionError(f"unexpected request: {url}")


def test_pmc_xml_short_circuits_webvpn(tmp_path):
    def handler(url, kwargs):
        if url.endswith("/search"):
            assert kwargs["params"]["query"] == 'DOI:"10.1073/pnas.1234567890"'
            return FakeResponse(payload={"resultList": {"result": [{
                "pmcid": "PMC12345",
                "fullTextUrlList": {"fullTextUrl": []},
            }]}})
        if url.endswith("/PMC12345/fullTextXML"):
            return FakeResponse(content=PMC_XML)
        if "oa.fcgi" in url:
            return FakeResponse(status=404)
        if "api.openalex.org" in url:
            return FakeResponse(status=404)
        raise AssertionError(f"unexpected request: {url}")

    vpn = FakeVPN()
    fetcher = LiteratureFetcher(
        session=RoutingSession(handler), vpn_session=vpn, min_pdf_bytes=32,
        config={"vpn": {"quota_file": str(tmp_path / "quota.json")}},
    )

    result = fetcher.fetch("10.1073/pnas.1234567890", tmp_path, include_si=False)

    assert result.main_status is MainFetchStatus.OK
    assert result.method_used == "Tier1_PMC_XML"
    assert Path(result.main_xml_path).is_file()
    assert result.main_pdf_path is None
    assert vpn.calls == 0


def test_ncbi_eutils_supplies_pmc_xml_when_europe_pmc_times_out(tmp_path):
    def handler(url, kwargs):
        if "europepmc" in url:
            assert kwargs["params"]["query"] == 'DOI:"10.1021/acs.test"'
            raise TimeoutError("Europe PMC timeout")
        if "esearch.fcgi" in url:
            assert kwargs["params"]["db"] == "pmc"
            assert "10.1021/acs.test" in kwargs["params"]["term"]
            return FakeResponse(payload={"esearchresult": {"idlist": ["987654"]}})
        if "efetch.fcgi" in url:
            assert kwargs["params"] == {"db": "pmc", "id": "987654", "retmode": "xml"}
            return FakeResponse(content=PMC_XML)
        if "api.openalex.org" in url:
            return FakeResponse(status=404)
        raise AssertionError(f"unexpected request: {url}")

    vpn = FakeVPN()
    fetcher = LiteratureFetcher(
        session=RoutingSession(handler), vpn_session=vpn, min_pdf_bytes=32,
        config={"vpn": {"quota_file": str(tmp_path / "quota.json")}},
    )

    result = fetcher.fetch("10.1021/acs.test", tmp_path, include_si=False)

    assert result.main_status is MainFetchStatus.OK
    assert result.method_used == "Tier1_PMC_XML"
    assert Path(result.main_xml_path).read_bytes() == PMC_XML
    assert vpn.calls == 0



def test_ncbi_eutils_fallback_runs_when_europe_pmc_returns_empty_results(tmp_path):
    doi = "10.1073/pnas.2613985123"

    def handler(url, kwargs):
        if "europepmc" in url:
            assert kwargs["params"]["query"] == f'DOI:"{doi}"'
            return FakeResponse(payload={"resultList": {"result": []}})
        if "esearch.fcgi" in url:
            assert kwargs["params"] == {
                "db": "pmc", "term": f'"{doi}"[AID]', "retmode": "json",
            }
            return FakeResponse(payload={"esearchresult": {"idlist": ["13715810"]}})
        if "efetch.fcgi" in url:
            assert kwargs["params"] == {
                "db": "pmc", "id": "13715810", "retmode": "xml",
            }
            return FakeResponse(content=PMC_XML)
        if "api.openalex.org" in url:
            return FakeResponse(status=404)
        raise AssertionError(f"unexpected request: {url}")

    session = RoutingSession(handler)
    vpn = FakeVPN()
    fetcher = LiteratureFetcher(
        session=session, vpn_session=vpn, min_pdf_bytes=32,
        config={"vpn": {"quota_file": str(tmp_path / "quota.json")}},
    )

    result = fetcher.fetch(doi, tmp_path, include_si=False, oa_only=True)

    assert result.main_status is MainFetchStatus.OK
    assert result.method_used == "Tier1_PMC_XML"
    assert Path(result.main_xml_path).read_bytes() == PMC_XML
    assert vpn.calls == 0


@pytest.mark.parametrize("cached_kind", ["pdf", "xml"])
def test_local_cache_hit_skips_all_network_and_vpn_calls(tmp_path, cached_kind):
    output_dir = tmp_path / "fetched"
    output_dir.mkdir()
    doi = "10.1234/cache-hit"
    stem = "10_1234_cache-hit"
    if cached_kind == "pdf":
        (output_dir / f"{stem}.pdf").write_bytes(b"%PDF-1.7\n" + b"x" * 1024)
    else:
        (output_dir / f"{stem}.pmc.xml").write_bytes(PMC_XML)

    def fail_network(url, kwargs):
        raise AssertionError(f"network must not be touched: {url}")

    session = RoutingSession(fail_network)
    vpn = FakeVPN()
    fetcher = LiteratureFetcher(session=session, vpn_session=vpn, min_pdf_bytes=32)

    result = fetcher.fetch(doi, output_dir, include_si=False)

    assert result.main_status is MainFetchStatus.OK
    assert result.method_used == "Local_Cache"
    assert session.calls == []
    assert vpn.calls == 0
    if cached_kind == "pdf":
        assert result.main_pdf_path is not None
    else:
        assert result.main_xml_path is not None


def test_oa_only_never_touches_webvpn_or_edge_cdp(tmp_path):
    session = RoutingSession(empty_metadata_handler)
    vpn = FakeVPN()
    edge_calls = []
    fetcher = LiteratureFetcher(
        session=session, vpn_session=vpn,
        edge_cdp_fallback=lambda doi, urls: edge_calls.append((doi, urls)),
        min_pdf_bytes=32,
    )

    result = fetcher.fetch("10.1234/oa-only", tmp_path, include_si=False, oa_only=True)

    assert result.main_status is MainFetchStatus.ACCESS_FAILED
    assert vpn.calls == 0
    assert edge_calls == []


def test_daily_vpn_quota_cap_fails_closed_before_authentication(tmp_path):
    ledger_path = tmp_path / "vpn_quota.json"
    ledger_path.write_text(json.dumps({
        VpnQuotaLedger.today_key(): {"attempted": 2, "successful": 2, "used": 2},
    }), encoding="utf-8")
    session = RoutingSession(empty_metadata_handler)
    vpn = FakeVPN()
    fetcher = LiteratureFetcher(
        session=session, vpn_session=vpn, min_pdf_bytes=32,
        config={"vpn": {"daily_limit": 2, "quota_file": str(ledger_path)}},
    )

    result = fetcher.fetch("10.1234/quota-cap", tmp_path, include_si=False, require_pdf=True)

    assert result.main_status is MainFetchStatus.ACCESS_FAILED
    assert result.error_reason == "vpn_daily_quota_exceeded"
    assert vpn.calls == 0


def test_acs_decorated_results_and_discussion_heading_is_extracted(monkeypatch, tmp_path):
    import find_problem.extractor as extractor_module

    text = (
        "An ACS Article Title\n"
        "■ RESULTS AND DISCUSSION\n"
        "The measured signal increased with temperature.\n"
        "■ INTRODUCTION\n"
        "The phenomenon remains unexplained.\n"
        "■ ASSOCIATED CONTENT\n"
        "Supporting data are available.\n"
        "■ SUPPORTING INFORMATION\n"
        "Additional spectra are provided.\n"
    )
    monkeypatch.setattr(extractor_module, "_pdf_pages", lambda _path: [text])

    paper = LiteratureExtractor().extract("10.1021/acs.heading", pdf_path=tmp_path / "paper.pdf")
    sections = {item.title: item.text for item in paper.sections}

    assert "Results and Discussion" in sections
    assert "measured signal increased" in sections["Results and Discussion"]
    assert "Introduction" in sections
    assert "Associated Content" in sections
    assert "Supporting Information" in sections

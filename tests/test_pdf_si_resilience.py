from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from find_problem.fetcher import LiteratureFetcher


class FakeResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        content: bytes = b"",
        url: str = "",
        json_data: Any = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status
        self.content = content
        self.text = content.decode("utf-8", errors="replace")
        self.url = url
        self.headers = headers or {}
        self._json_data = json_data

    def json(self) -> Any:
        if self._json_data is not None:
            return self._json_data
        return json.loads(self.text)


class RoutingSession:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append((url, kwargs))
        return self.handler(url, kwargs)


class NoVPN:
    session = None
    auth_state = "ACCESS_FAILED"

    def ensure_authenticated(self) -> bool:
        return False


def fast_config(tmp_path: Path) -> dict[str, Any]:
    return {
        "vpn": {
            "daily_limit": 10,
            "quota_file": str(tmp_path / "vpn-quota.json"),
        },
        "retrieval": {
            "enable_headless_html": False,
            "domain_min_interval_seconds": 0,
            "domain_jitter_seconds": 0,
            "http_429_max_retries": 1,
            "http_429_backoff_base_seconds": 0.25,
            "http_429_backoff_max_seconds": 5,
        },
    }


def pdf_bytes() -> bytes:
    return b"%PDF-1.7\n" + (b"verified offline test PDF data " * 20)


def test_elsevier_429_honors_retry_after_and_retries(monkeypatch, tmp_path):
    attempts: list[str] = []
    sleeps: list[float] = []

    def handler(url: str, _kwargs: dict[str, Any]) -> FakeResponse:
        attempts.append(url)
        if len(attempts) == 1:
            return FakeResponse(status=429, headers={"Retry-After": "7"}, url=url)
        return FakeResponse(content=b"recovered", url=url)

    session = RoutingSession(handler)
    fetcher = LiteratureFetcher(
        config=fast_config(tmp_path),
        session=session,
        vpn_session=NoVPN(),
        min_pdf_bytes=32,
    )
    monkeypatch.setattr("find_problem.fetcher.time.sleep", lambda seconds: sleeps.append(seconds))
    response = fetcher._get(
        session, "https://www.sciencedirect.com/science/article/pii/S1234567890123456",
    )

    assert response.status_code == 200
    assert len(attempts) == 2
    assert sleeps and sleeps[0] >= 7


def test_pmc_pdf_js_challenge_switches_to_oa_service_pdf(tmp_path):
    challenge = (
        b"<!doctype html><html><head><script>window.challenge=true;</script></head>"
        b"<body>Checking your browser " + b"x" * 20_500 + b"</body></html>"
    )
    oa_pdf_url = "https://ftp.ncbi.nlm.nih.gov/pub/pmc/oa_pdf/PMC1234567.pdf"
    calls: list[tuple[str, dict[str, Any]]] = []

    def handler(url: str, kwargs: dict[str, Any]) -> FakeResponse:
        calls.append((url, kwargs))
        if url.endswith("/search"):
            return FakeResponse(
                url=url,
                json_data={
                    "resultList": {
                        "result": [{
                            "pmcid": "PMC1234567",
                            "fullTextUrlList": {
                                "fullTextUrl": [{"url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC1234567/pdf/"}]
                            },
                        }]
                    }
                },
            )
        if "PMC1234567/fullTextXML" in url:
            return FakeResponse(status=404, url=url)
        if "oa.fcgi" in url:
            return FakeResponse(
                url=url,
                content=(
                    b'<OA><records><record><link format="pdf" href="'
                    + oa_pdf_url.encode()
                    + b'"/></record></records></OA>'
                ),
            )
        if "PMC1234567" in url and "/pdf" in url:
            return FakeResponse(content=challenge, url=url)
        if url == oa_pdf_url:
            return FakeResponse(content=pdf_bytes(), url=url)
        if "api.openalex.org" in url:
            return FakeResponse(url=url, json_data={})
        if "semanticscholar.org" in url:
            return FakeResponse(status=404, url=url)
        return FakeResponse(status=404, url=url)

    session = RoutingSession(handler)
    fetcher = LiteratureFetcher(
        config=fast_config(tmp_path),
        session=session,
        vpn_session=NoVPN(),
        min_pdf_bytes=32,
    )
    result = fetcher.fetch(
        "10.1016/j.pmc-challenge.2026.123456",
        tmp_path,
        include_si=False,
        oa_only=True,
    )

    assert result.main_status.value == "OK"
    assert result.main_pdf_path is not None
    assert Path(result.main_pdf_path).read_bytes().startswith(b"%PDF-")
    assert any("oa.fcgi" in url for url, _ in calls)
    assert not (tmp_path / "vpn-quota.json").exists()


def test_mendeley_public_api_resolves_versioned_file_download_without_oauth(tmp_path):
    download_url = "https://download.mendeley.com/datasets/7x27pg63hd/supporting-data.zip"
    zip_bytes = b"PK\x03\x04" + b"verified zip payload " * 20
    calls: list[tuple[str, dict[str, Any]]] = []

    def handler(url: str, kwargs: dict[str, Any]) -> FakeResponse:
        calls.append((url, kwargs))
        if url == "https://data.mendeley.com/public-api/datasets/7x27pg63hd":
            return FakeResponse(url=url, json_data={"id": "7x27pg63hd", "version": 1})
        if url == "https://data.mendeley.com/public-api/datasets/7x27pg63hd/files":
            assert kwargs.get("params") == {"folder_id": "root", "version": "1"}
            return FakeResponse(
                url=url,
                json_data=[{
                    "filename": "supporting-data.zip",
                    "content_details": {"download_url": download_url},
                }],
            )
        if url == download_url:
            return FakeResponse(url=url, content=zip_bytes)
        return FakeResponse(status=404, url=url)

    session = RoutingSession(handler)
    fetcher = LiteratureFetcher(
        config=fast_config(tmp_path),
        session=session,
        vpn_session=NoVPN(),
        min_pdf_bytes=32,
    )
    fetcher._remember_mendeley_dataset_refs(
        b'<ext-link xlink:href="https://data.mendeley.com/datasets/7x27pg63hd/1">'
    )
    saved, attempted = fetcher._download_si_files(
        "10.1021/acs.mendeley-public-api",
        [],
        tmp_path,
        lambda: pytest.fail("Mendeley public download must not reserve WebVPN quota"),
        include_vpn=False,
    )

    requested = [url for url, _ in calls]
    assert "https://data.mendeley.com/public-api/datasets/7x27pg63hd" in requested
    assert "https://data.mendeley.com/public-api/datasets/7x27pg63hd/files" in requested
    assert download_url in requested
    assert not any("oauth" in url.casefold() or "api.mendeley.com" in url for url in requested)
    assert saved and Path(saved[0]).suffix == ".zip"
    assert Path(saved[0]).read_bytes().startswith(b"PK")
    assert attempted


def test_public_oa_403_uses_curl_then_openalex_and_never_uses_vpn_quota(tmp_path, monkeypatch):
    direct_url = "https://www.sciencedirect.com/science/article/pii/S1234567890123456/pdfft"
    openalex_pdf = "https://repository.example.org/accepted-manuscript.pdf"
    direct_calls: list[str] = []
    curl_calls: list[str] = []

    def direct_handler(url: str, _kwargs: dict[str, Any]) -> FakeResponse:
        direct_calls.append(url)
        if "api.openalex.org" in url:
            return FakeResponse(
                url=url,
                json_data={
                    "best_oa_location": {"pdf_url": openalex_pdf},
                    "locations": [],
                },
            )
        if "semanticscholar.org" in url:
            return FakeResponse(status=404, url=url)
        if "europepmc" in url:
            return FakeResponse(url=url, json_data={"resultList": {"result": []}})
        if url == direct_url:
            return FakeResponse(status=403, content=b"Forbidden", url=url)
        if url == openalex_pdf:
            return FakeResponse(content=pdf_bytes(), url=url)
        return FakeResponse(status=404, url=url)

    def curl_handler(url: str, _kwargs: dict[str, Any]) -> FakeResponse:
        curl_calls.append(url)
        return FakeResponse(status=403, content=b"Forbidden", url=url)

    session = RoutingSession(direct_handler)
    curl_session = RoutingSession(curl_handler)
    fetcher = LiteratureFetcher(
        config=fast_config(tmp_path),
        session=session,
        vpn_session=NoVPN(),
        min_pdf_bytes=32,
    )
    monkeypatch.setattr(fetcher, "_curl_cffi_session", lambda: curl_session)
    paper = SimpleNamespace(open_access_pdf=[direct_url], urls=[], si_urls=[])
    result = fetcher.fetch(
        "10.1016/j.isci.2026.123456",
        tmp_path,
        paper=paper,
        include_si=False,
        oa_only=True,
    )

    assert result.main_status.value == "OK"
    assert Path(result.main_pdf_path).read_bytes().startswith(b"%PDF-")
    assert direct_url in direct_calls
    assert direct_url in curl_calls
    assert openalex_pdf in direct_calls
    assert not (tmp_path / "vpn-quota.json").exists()

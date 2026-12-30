from __future__ import annotations

import io
import tarfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from find_problem.fetcher import (
    LiteratureFetcher,
    _elsevier_pdf_urls_from_html,
    _extract_si_links,
)


class FakeResponse:
    def __init__(self, status: int, content: bytes, url: str = "") -> None:
        self.status_code = status
        self.content = content
        self.text = content.decode("utf-8", errors="replace")
        self.url = url
        self.headers: dict[str, str] = {}


class RoutingSession:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[str] = []

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append(url)
        return self.handler(url, kwargs)


def _config(tmp_path: Path) -> dict[str, Any]:
    return {
        "vpn": {"daily_limit": 10, "quota_file": str(tmp_path / "quota.json")},
        "retrieval": {
            "enable_headless_html": False,
            "domain_min_interval_seconds": 0,
            "domain_jitter_seconds": 0,
            "http_429_max_retries": 0,
            "consecutive_429_max_fails": 2,
            "consecutive_429_cooldown_seconds": 0,
        },
    }


def _pdf() -> bytes:
    return b"%PDF-1.7\n" + (b"offline PMC OA archive test PDF " * 8000)


def test_pmc_oa_targz_unpacks_verified_pdf(tmp_path: Path):
    main_pdf = _pdf()
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        info = tarfile.TarInfo("oa_package/main.pdf")
        data = main_pdf
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
        si = tarfile.TarInfo("oa_package/supplementary/mmc1.pdf")
        si_data = b"%PDF-1.7\n" + (b"SI" * 200)
        si.size = len(si_data)
        archive.addfile(si, io.BytesIO(si_data))
    fetcher = LiteratureFetcher(config=_config(tmp_path))
    extracted = fetcher._extract_pdf_from_pmc_archive(buffer.getvalue())
    assert extracted == main_pdf


def test_elsevier_pdf_download_tokens_from_html():
    html = (
        '{"pdfDownload":{"isPdfFullText":true,"urlMetadata":{"queryParams":'
        '{"md5":"ffc12e2f3063564daf4f4780baf21c80","pid":"1-s2.0-S1750583612002344-main.pdf"},'
        '"pii":"S1750583612002344","pdfExtension":"/pdfft","path":"science/article/pii"}}}'
    )
    urls = _elsevier_pdf_urls_from_html(
        html, "https://libywn.ucas.ac.cn/https/TOKEN/", "S1750583612002344"
    )
    assert urls[0].startswith("https://libywn.ucas.ac.cn/https/TOKEN/science/article/pii/S1750583612002344/pdfft?")
    assert "md5=ffc12e2f3063564daf4f4780baf21c80" in urls[0]
    assert "pid=1-s2.0-S1750583612002344-main.pdf" in urls[0]


def test_si_link_discovery_includes_elsevier_mmc():
    links = _extract_si_links(
        '<a href="https://ars.els-cdn.com/content/image/1-s2.0-S1110016819301115-mmc1.pdf">SI</a>',
        "https://www.sciencedirect.com/",
    )
    assert any("mmc1.pdf" in link for link in links)


def test_dynamic_webvpn_proxy_prefix_discovery_http_only(tmp_path: Path):
    session = RoutingSession(
        lambda url, kwargs: FakeResponse(
            200, b"<html>portal</html>",
            "https://libywn.ucas.ac.cn/https/NEWTOKEN123/",
        )
    )
    fetcher = LiteratureFetcher(
        config=_config(tmp_path),
        vpn_session=SimpleNamespace(session=session, ensure_authenticated=lambda: True),
    )
    base = fetcher._discover_webvpn_proxy_base("elsevier")
    assert base == "https://libywn.ucas.ac.cn/https/NEWTOKEN123/"
    assert fetcher.proxy_bases["elsevier"] == base
    assert any("/user/resource/visit?id=100" in call for call in session.calls)

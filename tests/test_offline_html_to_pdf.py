from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from find_problem.fetcher import LiteratureFetcher, VpnQuotaLedger


class FakePage:
    def __init__(self, output: bytes) -> None:
        self.output = output
        self.set_content_calls: list[str] = []

    def goto(self, *args: Any, **kwargs: Any) -> None:
        raise AssertionError("offline HTML-to-PDF must never call page.goto")

    def set_content(self, html: str, **kwargs: Any) -> None:
        self.set_content_calls.append(html)

    def pdf(self, **kwargs: Any) -> bytes:
        assert kwargs.get("format") == "A4"
        return self.output


class FakeBrowser:
    def __init__(self, page: FakePage) -> None:
        self.page = page
        self.closed = False

    def new_page(self) -> FakePage:
        return self.page

    def close(self) -> None:
        self.closed = True


class FakePlaywright:
    def __init__(self, browser: FakeBrowser, record: dict[str, Any]) -> None:
        self.browser = browser
        self.record = record
        self.chromium = SimpleNamespace(launch=self.launch)

    def launch(self, **kwargs: Any) -> FakeBrowser:
        assert kwargs.get("headless") is True
        self.record.update(kwargs)
        return self.browser

    def __enter__(self) -> "FakePlaywright":
        return self

    def __exit__(self, *args: Any) -> None:
        return None


class FakeImageResponse:
    status_code = 200

    def __init__(self, content: bytes) -> None:
        self.content = content


class ImageSession:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def get(self, url: str, **kwargs: Any) -> FakeImageResponse:
        self.calls.append(url)
        if "broken" in url:
            return FakeImageResponse(b"<html>error</html>")
        return FakeImageResponse(b"\x89PNG\r\n\x1a\n" + b"offline-figure-bytes")


def _config(tmp_path: Path) -> dict[str, Any]:
    return {
        "vpn": {"daily_limit": 10, "quota_file": str(tmp_path / "quota.json")},
        "retrieval": {"enable_headless_print_pdf": False, "enable_offline_html_pdf": True},
    }


def test_offline_html_to_pdf_never_navigates_and_uses_zero_quota(tmp_path: Path):
    pdf_bytes = b"%PDF-1.7\n" + (b"offline HTML render " * 500)
    page = FakePage(pdf_bytes)
    browser = FakeBrowser(page)
    record: dict[str, Any] = {}
    pw = FakePlaywright(browser, record)
    fetcher = LiteratureFetcher(config=_config(tmp_path))
    out = tmp_path / "offline.pdf"
    result = fetcher._render_html_to_pdf_offline(
        "<html><body><h2>Introduction</h2><p>Carbonation kinetics text.</p></body></html>",
        out, title="Assima 2013", doi="10.1016/j.ijggc.2012.10.001",
        inline_images=False, playwright_factory=lambda: pw,
    )
    assert result == out and out.read_bytes().startswith(b"%PDF-")
    assert record["headless"] is True
    assert len(page.set_content_calls) == 1
    assert "Assima 2013" in page.set_content_calls[0]
    assert "Carbonation kinetics text." in page.set_content_calls[0]
    assert browser.closed is True
    assert VpnQuotaLedger(str(tmp_path / "quota.json"), 10).remaining() == 10


def test_offline_html_to_pdf_inlines_images_and_skips_failures(tmp_path: Path):
    pdf_bytes = b"%PDF-1.7\n" + (b"offline image render " * 500)
    page = FakePage(pdf_bytes)
    browser = FakeBrowser(page)
    pw = FakePlaywright(browser, {})
    session = ImageSession()
    fetcher = LiteratureFetcher(config=_config(tmp_path))
    html = (
        '<img src="https://ars.els-cdn.com/content/image/fig1.png">'
        '<img src="https://ars.els-cdn.com/content/image/broken.png">'
        "<p>Results and discussion</p>"
    )
    out = tmp_path / "with_images.pdf"
    fetcher._render_html_to_pdf_offline(
        html, out, doi="10.1016/j.ijggc.2012.10.001",
        inline_images=True, session=session, playwright_factory=lambda: pw,
    )
    rendered = page.set_content_calls[0]
    assert "data:image/png;base64," in rendered
    assert 'src="https://ars.els-cdn.com/content/image/broken.png"' in rendered
    assert len(session.calls) == 2


def test_jats_xml_conversion_for_cached_pmc_xml():
    xml = """<?xml version="1.0"?><article><front><article-meta>
    <title-group><article-title>Wang 2022 iScience</article-title></title-group></article-meta></front>
    <body><sec><title>Methods</title><p>Concrete carbonation curing data.</p></sec></body></article>"""
    rendered = LiteratureFetcher._clean_print_html(xml, title="Wang 2022", doi="10.1016/j.isci.2022.104261", inline_images=False)
    assert "Concrete carbonation curing data." in rendered
    assert "<h2>Methods</h2>" in rendered

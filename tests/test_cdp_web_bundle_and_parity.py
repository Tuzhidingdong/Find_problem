from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from find_problem.cdp_reader import CDPReadResult, EdgeCDPArticleReader
from find_problem.extractor import LiteratureExtractor
from find_problem.fetcher import (
    LiteratureFetcher,
    VpnQuotaLedger,
    deproxy_webvpn_url,
    is_valid_article_html,
)
from find_problem.wechat_parity import export_wechat_bundle, validate_wechat_bundle


PNG = b"\x89PNG\r\n\x1a\n" + b"mock-png-payload"
PDF = b"%PDF-1.7\n" + b"verified supplementary PDF bytes " * 20
LONG_TEXT = (
    "The complete rendered article describes reproducible experimental results, "
    "calibrated methods, controlled conditions, independent measurements, uncertainty "
    "analysis, comparisons with prior studies, and conclusions supported by source evidence. "
) * 8
ARTICLE = f"""<!doctype html><html><head>
<meta name="citation_title" content="Hydrated publisher article">
<meta name="citation_journal_title" content="Example Journal">
<meta name="citation_publication_date" content="2026-01-05">
<meta name="citation_author" content="A. Author">
</head><body><article>
<h1>Hydrated publisher article</h1>
<section><h2>Abstract</h2><p>{LONG_TEXT}</p></section>
<section><h2>Introduction</h2><p>{LONG_TEXT}</p></section>
<section><h2>Methods</h2><p>{LONG_TEXT}</p></section>
<section><h2>Results</h2><p>{LONG_TEXT}</p></section>
<section><h2>Discussion</h2><p>{LONG_TEXT}</p></section>
<figure data-fp-figure-bbox="[10,20,900,620]" data-fp-caption-bbox="[10,580,900,620]">
<img src="https://cdn.example/figure1.png">
<figcaption>Figure 1. (a) The initial response of the material. (b) The corresponding response under the second condition.</figcaption>
</figure>
<a href="https://libywn.ucas.ac.cn/https/TOKEN/pubs.acs.org/doi/suppl/10.1021/example/suppl_file.pdf">Supporting Information</a>
</article></body></html>"""


class FakeResponse:
    def __init__(
        self, status: int = 200, content: bytes = b"",
        url: str = "https://publisher.example/resource", headers=None,
    ):
        self.status_code = status
        self.status = status
        self.content = content
        self.text = content.decode("utf-8", errors="replace")
        self.url = url
        self.headers = headers or {
            "Content-Type": "text/html" if content.lstrip().startswith(b"<")
            else "application/pdf"
        }

    def json(self):
        return {"resultList": {"result": []}, "esearchresult": {"idlist": []}}


class RouteSession:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, dict]] = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.handler(url, kwargs)


class FakeVPN:
    def __init__(self, session):
        self.session = session
        self.auth_state = "HEALTHY"
        self.calls = 0

    def ensure_authenticated(self):
        self.calls += 1
        self.auth_state = "HEALTHY"
        return True


def metadata_handler(url, kwargs):
    return FakeResponse(status=404, content=b"", url=url)


class FakeCDPReader:
    def __init__(self, si_urls=None):
        self.si_urls = list(si_urls or [])
        self.calls = []

    def read_article(self, doi, candidate_urls, **kwargs):
        self.calls.append((doi, list(candidate_urls), kwargs))
        html_path = Path(kwargs["html_path"])
        html_path.parent.mkdir(parents=True, exist_ok=True)
        html_path.write_text(ARTICLE, encoding="utf-8")
        figures_dir = Path(kwargs["figures_dir"])
        figure_files = {}
        if kwargs.get("save_figures"):
            figures_dir.mkdir(parents=True, exist_ok=True)
            asset = figures_dir / "fig_1_full_pdf.png"
            asset.write_bytes(PNG)
            figure_files[1] = str(asset.resolve())
        return CDPReadResult(
            success=True,
            html_path=str(html_path.resolve()),
            figures_dir=str(figures_dir.resolve()) if kwargs.get("save_figures") else None,
            figure_files=figure_files,
            si_urls=self.si_urls,
        )


class FakeHeadlessReader:
    def __init__(self, si_urls=None):
        self.si_urls = list(si_urls or [])
        self.calls = []

    def read_article(self, candidate_urls, *, vpn_session=None, timeout=None):
        self.calls.append((list(candidate_urls), vpn_session, timeout))
        html = ARTICLE
        if self.si_urls:
            marker = 'href="https://libywn.ucas.ac.cn/https/TOKEN/pubs.acs.org/doi/suppl/10.1021/example/suppl_file.pdf"'
            html = html.replace(marker, f'href="{self.si_urls[0]}"')
        return html, (candidate_urls[0] if candidate_urls else "https://publisher.example/article")

def test_deproxy_webvpn_si_url_to_canonical_acs_host():
    from find_problem.fetcher import PROXY_BASES

    proxied = (
        PROXY_BASES["acs"]
        + "pubs.acs.org/doi/suppl/10.1021/example/suppl_file.pdf"
    )
    assert deproxy_webvpn_url(proxied, PROXY_BASES) == (
        "https://pubs.acs.org/doi/suppl/10.1021/example/suppl_file.pdf"
    )


@pytest.mark.parametrize("doi", ["10.1016/j.example.2026.01.001", "10.1021/example.2026"])
def test_isolated_headless_html_uses_zero_pdf_quota_without_edge(tmp_path, doi):
    proxy_calls = []

    def vpn_handler(url, kwargs):
        proxy_calls.append(url)
        return FakeResponse(status=404, content=b"", url=url)

    vpn_session = RouteSession(vpn_handler)
    quota_path = tmp_path / "quota.json"
    reader = FakeHeadlessReader()
    fetcher = LiteratureFetcher(
        session=RouteSession(metadata_handler),
        vpn_session=FakeVPN(vpn_session),
        headless_reader=reader,
        min_pdf_bytes=32,
        config={"vpn": {"daily_limit": 5, "quota_file": str(quota_path)}},
    )
    result = fetcher.fetch(
        doi, tmp_path, include_si=False, cdp_html=True, save_figures=True,
    )
    assert result.main_status.value == "OK"
    assert result.method_used == "Tier2_Headless_HTML"
    assert Path(result.main_html_path).is_file()
    assert Path(result.main_html_path).read_text(encoding="utf-8") == ARTICLE
    assert result.figures_dir is None
    assert not quota_path.exists()
    assert reader.calls and proxy_calls


class FakeFigure:
    def __init__(self):
        self.marked = []

    def evaluate(self, script, arg=None):
        if "getBoundingClientRect" in script:
            return {
                "caption": (
                    "Figure 1. A caption sufficiently long to be retained as a "
                    "complete standalone caption."
                ),
                "image_url": "https://cdn.example/figure1.png",
                "figure_bbox": [0, 0, 800, 600],
                "caption_bbox": [0, 560, 800, 600],
            }
        self.marked.append(arg)

    def screenshot(self, path, **kwargs):
        Path(path).write_bytes(PNG)


class FakeLocator:
    def __init__(self):
        self.figure = FakeFigure()

    def count(self):
        return 1

    def nth(self, index):
        assert index == 0
        return self.figure


class FakePage:
    def __init__(self, content=ARTICLE):
        self.url = "https://libywn.ucas.ac.cn/https/TOKEN/pubs.acs.org/doi/10.1021/example"
        self._content = content
        self.closed = False
        self.figure_locator = FakeLocator()

    def goto(self, url, **kwargs):
        self.url = url

    def wait_for_selector(self, *args, **kwargs):
        return None

    def evaluate(self, script):
        return 1

    def wait_for_timeout(self, _ms):
        return None

    def wait_for_function(self, *args, **kwargs):
        return None

    def locator(self, selector):
        assert "figure" in selector
        return self.figure_locator

    def content(self):
        return self._content

    def close(self):
        self.closed = True


class FakeContext:
    def __init__(self, page):
        self.page = page
        self.request = SimpleNamespace(get=lambda *args, **kwargs: FakeResponse(
            content=PNG, url="https://cdn.example/figure1.png",
            headers={"content-type": "image/png"},
        ))

    def new_page(self):
        return self.page


class FakeBrowser:
    def __init__(self, context):
        self.contexts = [context]


class FakePlaywright:
    def __init__(self):
        self.stopped = False

    def stop(self):
        self.stopped = True


def test_cdp_reader_attaches_existing_edge_and_saves_high_resolution_figure(tmp_path):
    page = FakePage()
    playwright = FakePlaywright()
    browser = FakeBrowser(FakeContext(page))
    reader = EdgeCDPArticleReader(
        connector=lambda: (playwright, browser), settle_ms=0,
    )
    result = reader.read_article(
        "10.1021/example",
        ["https://libywn.ucas.ac.cn/https/TOKEN/pubs.acs.org/doi/10.1021/example"],
        html_path=tmp_path / "article.html",
        figures_dir=tmp_path / "figures",
        save_figures=True,
        validator=lambda value: "Hydrated publisher article" in value,
    )
    assert result.success
    assert Path(result.html_path).is_file()
    assert Path(result.figure_files[1]).name == "fig_1_full_pdf.png"
    assert Path(result.figure_files[1]).read_bytes() == PNG
    assert page.closed
    assert playwright.stopped
    # FakeBrowser intentionally exposes no close method; Edge must remain running.


@pytest.mark.parametrize("page_html", [
    "<html><body><h1>Sign in</h1><form><input type=password></form>"
    + ("login password " * 100) + "</body></html>",
    "<html><body><article><h1>Abstract only</h1><h2>Abstract</h2>"
    + ("Only an abstract is available. " * 100) + "</article></body></html>",
    "<html><body><article><h1>Access denied</h1><p>Purchase this article</p>"
    + ("blocked content " * 100) + "</article></body></html>",
])
def test_rendered_login_paywall_or_abstract_dom_is_rejected(page_html, tmp_path):
    page = FakePage(page_html)
    playwright = FakePlaywright()
    reader = EdgeCDPArticleReader(
        connector=lambda: (playwright, FakeBrowser(FakeContext(page))), settle_ms=0,
    )
    result = reader.read_article(
        "10.1021/closed",
        ["https://libywn.ucas.ac.cn/https/TOKEN/pubs.acs.org/doi/10.1021/closed"],
        html_path=tmp_path / "rejected.html",
        figures_dir=tmp_path / "figures",
        save_figures=True,
    )
    assert not result.success
    assert result.error_code == "RENDERED_LOGIN_PAYWALL_OR_INCOMPLETE"
    assert not (tmp_path / "rejected.html").exists()
    assert page.closed
    assert not is_valid_article_html(page_html)


def test_wechat_bundle_layout_schema_figures_and_caption_contract_match(tmp_path):
    from find_problem.wechat_parity import CAPTION_START_RE, parse_subpanels_from_caption

    html_path = tmp_path / "article.article.html"
    html_path.write_text(ARTICLE, encoding="utf-8")
    images = tmp_path / "source_figures"
    images.mkdir()
    (images / "fig_1_full_pdf.png").write_bytes(PNG)
    output = tmp_path / "wechat_bundle"

    bundle = export_wechat_bundle(
        html_path, output, figures_dir=images, doi="10.1021/example",
    )
    assert set(bundle) == {
        "extractor_version", "meta", "abstract", "figures", "sections",
        "deconstruction_statistics",
    }
    assert bundle["extractor_version"] == "2.2.0"
    assert bundle["meta"]["source_format"] == "rendered_html"
    assert bundle["meta"]["total_pages"] == 0
    assert bundle["abstract"]
    assert (output / "figures" / "fig_1_full_pdf.png").read_bytes() == PNG
    assert (output / "full_text_extracted.md").is_file()
    assert (output / "full_paper_bundle.json").is_file()

    figure = bundle["figures"][0]
    assert set(figure) == {
        "fig_id", "label", "page_number", "local_path", "caption_bbox", "figure_bbox",
        "render_dpi", "full_caption", "subpanels_detected", "subpanel_clauses",
    }
    assert figure["fig_id"] == 1
    assert figure["label"] == "Fig. 1"
    assert figure["page_number"] == 0 and figure["render_dpi"] == 0
    assert figure["local_path"].endswith("fig_1_full_pdf.png")
    assert figure["caption_bbox"] == [10.0, 580.0, 900.0, 620.0]
    assert figure["figure_bbox"] == [10.0, 20.0, 900.0, 620.0]
    assert figure["full_caption"].startswith("Figure 1.")
    assert CAPTION_START_RE.match(figure["full_caption"])
    panels, clauses = parse_subpanels_from_caption(figure["full_caption"])
    assert panels == ["a", "b"]
    assert set(clauses) == {"a", "b"}
    assert figure["subpanels_detected"] == panels
    assert figure["subpanel_clauses"] == clauses
    assert bundle["deconstruction_statistics"]["all_subpanels_summary"] == {"Fig. 1": ["a", "b"]}
    validate_wechat_bundle(bundle, output)

    written = __import__("json").loads((output / "full_paper_bundle.json").read_text(encoding="utf-8"))
    assert set(written) == set(bundle)


def test_wechat_export_fails_closed_when_caption_asset_missing(tmp_path):
    html_path = tmp_path / "article.html"
    html_path.write_text(ARTICLE, encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        export_wechat_bundle(
            html_path, tmp_path / "bundle", figures_dir=tmp_path / "no_figures",
            doi="10.1021/example",
        )


def test_public_si_download_precedes_webvpn_and_spends_zero_quota(tmp_path):
    from find_problem.fetcher import PROXY_BASES

    public_url = "https://pubs.acs.org/doi/suppl/10.1021/example/suppl_file.pdf"
    proxied_url = (
        PROXY_BASES["acs"]
        + "pubs.acs.org/doi/suppl/10.1021/example/suppl_file.pdf"
    )
    events = []

    def public_handler(url, kwargs):
        if "pubs.acs.org/doi/suppl/" in url:
            events.append(("public", url))
            return FakeResponse(content=PDF, url=url, headers={"Content-Type": "application/pdf"})
        return FakeResponse(status=404, content=b"", url=url)

    def vpn_handler(url, kwargs):
        if "doi/suppl/" in url:
            events.append(("vpn", url))
            raise AssertionError("public SI succeeded; WebVPN fallback must not run")
        return FakeResponse(status=404, content=b"", url=url)

    vpn_session = RouteSession(vpn_handler)
    quota = tmp_path / "quota.json"
    fetcher = LiteratureFetcher(
        session=RouteSession(public_handler),
        vpn_session=FakeVPN(vpn_session),
        headless_reader=FakeHeadlessReader([proxied_url]),
        min_pdf_bytes=32,
        config={"vpn": {"daily_limit": 4, "quota_file": str(quota)}},
    )
    result = fetcher.fetch(
        "10.1021/example", tmp_path, include_si=True, cdp_html=True, save_figures=False,
    )
    assert result.main_status.value == "OK"
    assert result.si_status.value == "OK"
    assert len(result.si_paths) == 1
    assert events == [("public", public_url)]
    assert not quota.exists()


def test_public_si_failure_then_webvpn_si_success_is_counted_after_pdf_validation(tmp_path):
    from find_problem.fetcher import PROXY_BASES

    public_url = "https://pubs.acs.org/doi/suppl/example.pdf"
    events = []

    def public_handler(url, kwargs):
        if "pubs.acs.org/doi/suppl/" in url:
            events.append(("public", url))
        return FakeResponse(status=404, content=b"", url=url)

    def vpn_handler(url, kwargs):
        if "doi/suppl/" in url:
            events.append(("vpn", url))
            return FakeResponse(content=PDF, url=url, headers={"Content-Type": "application/pdf"})
        return FakeResponse(status=404, content=b"", url=url)

    vpn_session = RouteSession(vpn_handler)
    quota = tmp_path / "quota.json"
    fetcher = LiteratureFetcher(
        session=RouteSession(public_handler),
        vpn_session=FakeVPN(vpn_session),
        headless_reader=FakeHeadlessReader([public_url]),
        min_pdf_bytes=32,
        config={"vpn": {"daily_limit": 4, "quota_file": str(quota)}},
    )
    result = fetcher.fetch(
        "10.1021/example", tmp_path, include_si=True, cdp_html=True, save_figures=False,
        allow_vpn_pdf=True,
    )
    assert result.main_status.value == "OK"
    assert result.si_status.value == "OK"
    assert events[0][0] == "public"
    assert events[1][0] == "vpn"
    assert events[1][1].startswith(PROXY_BASES["acs"])
    usage = VpnQuotaLedger(quota, 4).usage()
    assert usage["used"] == 1
    assert usage["successful"] == 1


def test_extractor_html_figures_dir_preserves_existing_interchange_schema(tmp_path):
    html_path = tmp_path / "article.html"
    html_path.write_text(ARTICLE, encoding="utf-8")
    figures_dir = tmp_path / "figures"
    figures_dir.mkdir()
    (figures_dir / "fig_1_full_pdf.png").write_bytes(PNG)
    paper = LiteratureExtractor().extract(
        "10.1021/example", html_path=html_path, figures_dir=figures_dir,
    )
    payload = paper.to_dict()
    assert set(payload) == {
        "doi", "sections", "figures_tables", "quantitative_claims", "stated_limitations",
    }
    assert any(item["label"] == "Figure 1" for item in payload["figures_tables"])


def _export_caption_record(tmp_path: Path, caption: str) -> dict:
    html_path = tmp_path / "caption.article.html"
    html_path.write_text(
        "<html><body><article><figure><figcaption>"
        + caption
        + "</figcaption></figure></article></body></html>",
        encoding="utf-8",
    )
    figures_dir = tmp_path / "caption_figures"
    figures_dir.mkdir(exist_ok=True)
    (figures_dir / "fig_1_full_pdf.png").write_bytes(PNG)
    bundle = export_wechat_bundle(
        html_path, tmp_path / "caption_bundle", figures_dir=figures_dir,
        doi="10.1021/caption-example",
    )
    return bundle["figures"][0]


def test_single_panel_caption_article_a_is_not_a_subpanel(tmp_path):
    figure = _export_caption_record(
        tmp_path,
        "Figure 1. A schematic illustration of the catalyst without subpanels.",
    )
    assert figure["subpanels_detected"] == []
    assert figure["subpanel_clauses"] == {}


def test_title_sentence_is_removed_before_subpanel_clause_scanning(tmp_path):
    figure = _export_caption_record(
        tmp_path,
        "Figure 1. A schematic of the system. (a) SEM image. (b) TEM image.",
    )
    assert figure["subpanels_detected"] == ["a", "b"]
    assert figure["subpanel_clauses"]["a"] == "(a) SEM image"
    assert figure["subpanel_clauses"]["b"] == "(b) TEM image"


def test_consecutive_div_figure_containers_pair_captions_without_stack_leakage():
    from find_problem.wechat_parity import _RenderedHTMLParser

    html = """<html><body><article>
    <div class="figure" data-fp-figure-id="1">
      <div class="figure-caption">Figure 1. First figure caption is long enough to be retained.</div>
    </div>
    <div class="figure" data-fp-figure-id="2">
      <div class="figure-caption">Figure 2. Second figure caption is long enough to be retained.</div>
    </div>
    </article></body></html>"""
    parser = _RenderedHTMLParser("https://publisher.example/article")
    parser.feed(html)
    parser.close()

    assert len(parser.figures) == 2
    assert [item["caption"] for item in parser.figures] == [
        "Figure 1. First figure caption is long enough to be retained.",
        "Figure 2. Second figure caption is long enough to be retained.",
    ]
    assert parser._figure_stack == []
    assert parser._element_depth == 0


def test_fetch_result_figures_dir_is_optional_for_legacy_payloads(tmp_path):
    from find_problem.schemas import FetchResult

    legacy = FetchResult.from_dict({"doi": "10.1021/example"})
    assert legacy.figures_dir is None

    figures_dir = str((tmp_path / "figures").resolve())
    current = FetchResult.from_dict({
        "doi": "10.1021/example",
        "figures_dir": figures_dir,
    })
    assert current.figures_dir == figures_dir
    assert current.to_dict()["figures_dir"] == figures_dir

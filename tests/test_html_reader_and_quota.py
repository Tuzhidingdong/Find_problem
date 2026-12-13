from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from find_problem.extractor import LiteratureExtractor
from find_problem.fetcher import (
    LiteratureFetcher,
    VpnQuotaLedger,
    is_valid_article_html,
)
from find_problem.schemas import MainFetchStatus


class FakeResponse:
    def __init__(
        self, *, status: int = 200, content: bytes = b"", payload=None,
        url: str = "https://publisher.example/resource",
    ):
        self.status_code = status
        self.content = content
        self._payload = payload
        self.url = url
        self.text = content.decode("utf-8", errors="replace")
        self.headers = {"Content-Type": "text/html" if content.lstrip().startswith(b"<") else "application/octet-stream"}

    def json(self):
        return self._payload


class RoutingSession:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[tuple[str, dict]] = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.handler(url, kwargs)


class FakeVPN:
    def __init__(self, session):
        self.session = session
        self.calls = 0
        self.auth_state = "HEALTHY"

    def ensure_authenticated(self):
        self.calls += 1
        return True


def metadata_handler(url, kwargs):
    if "europepmc" in url:
        return FakeResponse(payload={"resultList": {"result": []}})
    if "esearch.fcgi" in url:
        return FakeResponse(payload={"esearchresult": {"idlist": []}})
    if "api.openalex.org" in url:
        return FakeResponse(status=404, content=b"")
    return FakeResponse(status=404, content=b"")


def article_html() -> str:
    repeated = "Detailed scientific text describes the observed results, experimental methods, uncertainty analysis, and comparison with prior work. "
    return (
        "<html><body><article>"
        "<h1>Full article title</h1>"
        "<section><h2>Introduction</h2><p>" + repeated * 9 + "</p></section>"
        "<section><h2>Methods</h2><p>" + repeated * 10 + "</p></section>"
        "<section><h2>Results</h2><p>" + repeated * 10 + "</p></section>"
        "<section><h2>Discussion</h2><p>" + repeated * 10 + "</p></section>"
        "<figure><figcaption>Figure 1. The measured response across the full range.</figcaption></figure>"
        '<a href="https://publisher.example/article/suppinfo.pdf">Supporting Information</a>'
        "</article></body></html>"
    )


def build_fetcher(tmp_path: Path, vpn_handler, *, daily_limit: int = 10):
    vpn_session = RoutingSession(vpn_handler)
    vpn = FakeVPN(vpn_session)
    quota_path = tmp_path / "vpn_quota.json"
    fetcher = LiteratureFetcher(
        session=RoutingSession(metadata_handler),
        vpn_session=vpn,
        min_pdf_bytes=32,
        config={"vpn": {"daily_limit": daily_limit, "quota_file": str(quota_path)}},
    )
    return fetcher, vpn, vpn_session, quota_path


def test_webvpn_full_text_html_precedes_pdf_and_costs_zero_quota(tmp_path):
    body = article_html().encode("utf-8")

    def vpn_handler(url, kwargs):
        assert "/doi/full/10.1021/acs.html-reader" in url
        assert "/pdf/" not in url
        return FakeResponse(content=body, url=url)

    fetcher, vpn, vpn_session, quota_path = build_fetcher(tmp_path, vpn_handler)
    result = fetcher.fetch(
        "10.1021/acs.html-reader", tmp_path, include_si=True,
    )

    assert result.main_status is MainFetchStatus.OK
    assert result.method_used == "Tier2_WebVPN_HTML"
    assert result.main_html_path is not None
    assert Path(result.main_html_path).read_bytes() == body
    assert result.main_pdf_path is None
    assert vpn.calls == 1
    assert len(vpn_session.calls) == 1
    assert not quota_path.exists()


def test_cached_article_html_is_reused_without_network(tmp_path):
    output = tmp_path / "cache"
    output.mkdir()
    doi = "10.1021/acs.cached-html"
    target = output / "10_1021_acs_cached-html.article.html"
    target.write_text(article_html(), encoding="utf-8")

    def fail_network(url, kwargs):
        raise AssertionError(f"network must not be touched: {url}")

    fetcher = LiteratureFetcher(session=RoutingSession(fail_network), min_pdf_bytes=32)
    result = fetcher.fetch(doi, output, include_si=False)

    assert result.main_status is MainFetchStatus.OK
    assert result.method_used == "Local_Cache"
    assert result.main_html_path == str(target)


@pytest.mark.parametrize(
    ("status", "body", "url"),
    [
        (404, b"", "https://publisher.example/404"),
        (401, b"unauthorized", "https://publisher.example/401"),
        (200, b"<html><body>UCAS login page</body></html>", "https://sep.ucas.ac.cn/login"),
        (200, b"not-a-pdf" + b"x" * 128, "https://publisher.example/corrupt"),
    ],
    ids=["404", "401", "login-redirect", "corrupt-bytes"],
)
def test_failed_webvpn_pdf_requests_do_not_consume_quota(tmp_path, status, body, url):
    def vpn_handler(_request_url, kwargs):
        return FakeResponse(status=status, content=body, url=url)

    fetcher, _vpn, _vpn_session, quota_path = build_fetcher(tmp_path, vpn_handler)
    result = fetcher.fetch(
        "10.1021/acs.failed-pdf", tmp_path, include_si=False, require_pdf=True,
    )

    assert result.main_status is not MainFetchStatus.OK
    ledger = VpnQuotaLedger(quota_path, daily_limit=10)
    usage = ledger.usage()
    assert usage["used"] == 0
    assert usage["successful"] == 0
    assert ledger.remaining() == 10


def test_verified_webvpn_pdf_increments_quota_once(tmp_path):
    body = b"%PDF-1.7\n" + b"verified PDF data " * 12

    def vpn_handler(_request_url, kwargs):
        return FakeResponse(content=body)

    fetcher, _vpn, _vpn_session, quota_path = build_fetcher(tmp_path, vpn_handler)
    result = fetcher.fetch(
        "10.1021/acs.valid-pdf", tmp_path, include_si=False, require_pdf=True,
    )

    assert result.main_status is MainFetchStatus.OK
    assert result.method_used == "Tier2_UCAS_WebVPN"
    assert Path(result.main_pdf_path).read_bytes() == body
    usage = VpnQuotaLedger(quota_path, daily_limit=10).usage()
    assert usage["used"] == 1
    assert usage["successful"] == 1
    assert usage["attempted"] == 1


@pytest.mark.parametrize(
    "page",
    [
        "<html><body><h1>Login</h1><form><input name='password'></form></body></html>"
        + ("password login " * 100),
        "<html><body><article><h1>Abstract only</h1><section><h2>Abstract</h2>"
        + ("Only an abstract and no full-text sections. " * 40)
        + "</section></article></body></html>",
    ],
    ids=["login", "abstract-only"],
)
def test_article_html_validator_rejects_login_and_abstract_stub(page):
    assert not is_valid_article_html(page)


def test_extractor_reads_publisher_html_sections_captions_and_si_links(tmp_path):
    html_path = tmp_path / "publisher.article.html"
    html_path.write_text(
        __ARTICLE_HTML__,
        encoding="utf-8",
    )
    paper = LiteratureExtractor().extract(
        "10.1021/acs.html-extract", html_path=html_path,
    )

    sections = {section.title: section.text for section in paper.sections}
    assert sections["Title"].startswith("[Main Text, HTML]")
    assert "Abstract" in sections and "[Main Text, HTML]" in sections["Abstract"]
    for heading in ("Introduction", "Methods", "Results", "Discussion", "Conclusions"):
        assert heading in sections
        assert "[Main Text, HTML]" in sections[heading]
    assert any(item.label == "Figure 1" and "[Main Text, HTML]" in item.caption for item in paper.figures_tables)
    assert any(
        item.title == "Supplementary Information Links"
        and "suppinfo.pdf" in item.text
        for item in paper.sections
    )
    assert "Footer navigation" not in " ".join(sections.values())


def test_default_fetch_never_attempts_webvpn_main_or_si_pdf(tmp_path, monkeypatch):
    def vpn_handler(url, kwargs):
        return FakeResponse(status=404, content=b"HTML route unavailable", url=url)

    fetcher, _vpn, _vpn_session, quota_path = build_fetcher(
        tmp_path, vpn_handler, daily_limit=10,
    )
    calls = []

    def forbidden_pdf(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("_webvpn_download must remain unreachable by default")

    monkeypatch.setattr(fetcher, "_webvpn_download", forbidden_pdf)
    result = fetcher.fetch(
        "10.1021/acs.zero-pdf-default", tmp_path, include_si=True,
    )

    assert result.main_status is MainFetchStatus.ACCESS_FAILED
    assert result.error_reason in {
        "html_paywall_or_unsupported_route", "PLAYWRIGHT_LAUNCH_FAILED",
        "VALIDATION_FAILED", "PAYWALL",
    }
    assert calls == []
    assert not quota_path.exists()


def test_allow_vpn_pdf_explicitly_enables_verified_pdf_fallback(tmp_path):
    pdf = b"%PDF-1.7\n" + b"verified article bytes " * 20

    def vpn_handler(url, kwargs):
        if "/doi/pdf/" in url:
            return FakeResponse(content=pdf, url=url)
        return FakeResponse(content=b"<html><body>Paywall or abstract only.</body></html>", url=url)

    fetcher, _vpn, _vpn_session, quota_path = build_fetcher(tmp_path, vpn_handler)
    result = fetcher.fetch(
        "10.1021/acs.explicit-pdf", tmp_path, include_si=False, allow_vpn_pdf=True,
    )

    assert result.main_status is MainFetchStatus.OK
    assert result.method_used == "Tier2_UCAS_WebVPN"
    assert Path(result.main_pdf_path).read_bytes() == pdf
    assert VpnQuotaLedger(quota_path, daily_limit=10).usage()["used"] == 1


def test_communication_html_without_standard_section_headings_is_valid():
    paragraph = (
        "The communication reports a reproducible observation, discusses the controls, "
        "compares the response with prior measurements, and identifies the uncertainty "
        "that limits interpretation of the experimental result. "
    )
    html = "<html><body><main>" + "".join(
        f"<p>{paragraph * 5}</p>" for _ in range(5)
    ) + "</main></body></html>"

    assert is_valid_article_html(html)


def test_public_full_text_html_is_saved_as_tier1_without_vpn(tmp_path):
    body = article_html().encode("utf-8")

    fetcher, vpn, _vpn_session, quota_path = build_fetcher(
        tmp_path, lambda url, kwargs: FakeResponse(status=404, url=url),
    )

    def public_handler(url, kwargs):
        if "/doi/full/10.1021/acs.public-html" in url:
            return FakeResponse(content=body, url=url)
        return metadata_handler(url, kwargs)

    fetcher.session = RoutingSession(public_handler)
    result = fetcher.fetch(
        "10.1021/acs.public-html", tmp_path, include_si=False,
    )

    assert result.main_status is MainFetchStatus.OK
    assert result.method_used == "Tier1_OA_HTML"
    assert Path(result.main_html_path).read_bytes() == body
    assert vpn.calls == 0
    assert not quota_path.exists()


def test_extractor_preserves_custom_sections_and_reads_publisher_body_containers(tmp_path):
    repeated = (
        "Detailed evidence describes the experimental observation, control measurements, "
        "uncertainty analysis, and comparison with the established mechanism. "
    )
    html_path = tmp_path / "communication.article.html"
    html_path.write_text(
        "<html><body><div class='Body'>"
        "<h1>A short communication</h1>"
        "<div class='NLM_sec'><h2>Transport pathways</h2>"
        f"<p>{repeated * 3}</p></div>"
        "<div class='article__body'><h2>Mechanistic interpretation</h2>"
        f"<p>{repeated * 3}</p></div>"
        "</div></body></html>",
        encoding="utf-8",
    )

    paper = LiteratureExtractor().extract(
        "10.1021/acs.custom-sections", html_path=html_path,
    )
    sections = {section.title: section.text for section in paper.sections}

    assert "Transport pathways" in sections
    assert "Mechanistic interpretation" in sections
    assert repeated.strip() in sections["Transport pathways"]
    assert repeated.strip() in sections["Mechanistic interpretation"]


__ARTICLE_HTML__ = """<!doctype html>
<html><head><title>Publisher masthead</title></head><body>
<header>Publisher navigation should be discarded.</header>
<article>
<h1>Real Research Article: A Full-Text Demonstration</h1>
<section id="abstract"><h2>Abstract</h2><p>We investigate a reproducible experimental observation and provide a detailed analysis. This abstract describes the motivation, approach, measured outcomes, and implications for the scientific community.</p></section>
<section><h2>Introduction</h2><p>Prior studies establish the baseline. The present work examines the origin of an anomalous response across multiple controlled conditions and compares the observation with existing models.</p></section>
<section><h2>Methods</h2><p>Samples were prepared using a calibrated protocol. Measurements were repeated across independent batches, and all reported values were checked against instrument controls and uncertainty estimates.</p></section>
<section><h2>Results</h2><p>The measured response increased systematically with temperature. The trend persisted across independent measurements and remained larger than the reported experimental uncertainty.</p></section>
<section><h2>Discussion</h2><p>The results indicate that the baseline explanation is incomplete. Alternative explanations are considered and compared with the measured response and its dependence on experimental conditions.</p></section>
<section><h2>Conclusions</h2><p>The observations establish a robust dependence and motivate additional tests under limiting conditions.</p></section>
<figure><img src="figure.png"><figcaption>Figure 1. Temperature dependence of the measured response.</figcaption></figure>
<table><caption>Table 1. Summary of measured conditions.</caption></table>
<a href="https://publisher.example/article/suppinfo.pdf">Supporting Information (PDF)</a>
</article>
<footer>Footer navigation and cookie information.</footer>
</body></html>"""



def test_configured_proxy_bases_cover_all_supported_publisher_routes():
    proxy_bases = {
        "aip": "https://vpn.example/aip/",
        "aps": "https://vpn.example/aps/",
        "oup": "https://vpn.example/oup/",
        "iop": "https://vpn.example/iop/",
        "tandf": "https://vpn.example/tandf/",
        "pnas": "https://vpn.example/pnas/",
        "sciopen": "https://vpn.example/sciopen/",
        "ssrn": "https://vpn.example/ssrn/",
    }
    dois = {
        "aip": "10.1063/aip.test",
        "aps": "10.1103/aps.test",
        "oup": "10.1093/oup.test",
        "iop": "10.1088/iop.test",
        "tandf": "10.1080/tandf.test",
        "pnas": "10.1073/pnas.test",
        "sciopen": "10.26599/sciopen.test",
        "ssrn": "10.2139/ssrn.test",
    }
    fetcher = LiteratureFetcher(
        session=RoutingSession(metadata_handler),
        config={"proxy_bases": proxy_bases},
    )

    for publisher, doi in dois.items():
        candidates = fetcher._build_publisher_html_candidates(doi)
        assert candidates
        assert candidates[0].startswith(proxy_bases[publisher])



def test_308_word_elsevier_abstract_shell_is_rejected_and_headless_tier_is_attempted(
    tmp_path, monkeypatch,
):
    from find_problem.fetcher import LiteratureFetcher

    shell = (
        "<html><body><article><h1>ScienceDirect article</h1>"
        "<section><h2>Abstract</h2><p>" + ("abstractword " * 308)
        + "</p></section></article></body></html>"
    )
    assert not is_valid_article_html(shell)

    class FakeHeadless:
        last_diagnostics = [{
            "http_status": 403,
            "page_title": "Just a moment...",
            "failure_code": "CLOUDFLARE_CHALLENGE",
        }]

        def __init__(self):
            self.called = False

        def read_article(self, _urls, **_kwargs):
            self.called = True
            return None, None

    fetcher = LiteratureFetcher(
        session=RoutingSession(metadata_handler),
        vpn_session=FakeVPN(RoutingSession(metadata_handler)),
    )
    reader = FakeHeadless()
    fetcher.headless_reader = reader
    monkeypatch.setattr(
        fetcher, "_fetch_public_article_html",
        lambda *_args, **_kwargs: (shell, "ACCESS_FAILED", ["https://www.sciencedirect.com/article"]),
    )
    monkeypatch.setattr(
        fetcher, "_webvpn_fetch_html",
        lambda *_args, **_kwargs: (None, "ACCESS_FAILED", ["https://www.sciencedirect.com/article"]),
    )

    result = fetcher.fetch("10.1016/j.example.2026.12345", tmp_path, include_si=False)
    assert reader.called is True
    assert result.main_status is MainFetchStatus.ACCESS_FAILED
    assert result.error_reason == "CLOUDFLARE_CHALLENGE(403)"
    assert not list(tmp_path.glob("*.pdf"))


def test_check_publishers_fails_below_500_words_and_prints_diagnostic(
    tmp_path, monkeypatch, capsys,
):
    import find_problem.cli as cli_module
    import find_problem.fetcher as fetcher_module
    import find_problem.extractor as extractor_module

    html_path = tmp_path / "science-direct.html"
    html_path.write_text("<html><body>fixture</body></html>", encoding="utf-8")
    observed = {}

    class FakeFetcher:
        _last_html_failure_reason = None

        def __init__(self, *, config=None):
            pass

        def fetch(self, _doi, _output_dir, **_kwargs):
            return SimpleNamespace(
                main_status="OK",
                method_used="Tier2_Headless_HTML",
                main_html_path=str(html_path),
                error_reason="CLOUDFLARE_CHALLENGE(403)",
            )

    class FakeExtractor:
        def extract(self, _doi, *, html_path):
            return SimpleNamespace(
                sections=[SimpleNamespace(title="Introduction", text=" ".join(["word"] * 308))],
                figures_tables=[],
            )

    monkeypatch.setattr(cli_module, "_publisher_sample_rows", lambda _args: [
        {"publisher": "elsevier", "doi": "10.1016/j.example.2026.12345"}
    ])
    monkeypatch.setattr(fetcher_module, "LiteratureFetcher", FakeFetcher)
    monkeypatch.setattr(fetcher_module, "is_valid_article_html", lambda _html: True)
    monkeypatch.setattr(extractor_module, "LiteratureExtractor", FakeExtractor)

    output = tmp_path / "publisher-check.json"
    exit_code = cli_module.main([
        "check-publishers", "--publishers", "elsevier", "--output", str(output),
    ])
    report = json.loads(output.read_text(encoding="utf-8"))
    assert exit_code == 1
    assert report["results"][0]["method"] == "FAILED"
    assert report["results"][0]["extracted_words"] == 308
    assert report["results"][0]["error_reason"] == (
        "extracted_words_below_500; CLOUDFLARE_CHALLENGE(403)"
    )
    rendered = capsys.readouterr().out
    assert "CLOUDFLARE_CHALLENGE(403)" in rendered

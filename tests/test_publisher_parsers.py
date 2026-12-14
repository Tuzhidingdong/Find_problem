from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from find_problem.cli import main
from find_problem.extractor import LiteratureExtractor
from find_problem.publisher_parsers import parse_publisher_html


LONG_TEXT = (
    "The measured response increased reproducibly under the selected conditions. "
    "The apparent rate constant was 12.5 ± 0.3 nm in the calibrated series, while "
    "the control remained unchanged across three independent measurements. "
    "This observation supports a quantitative comparison between the initial and "
    "final states and preserves the reported experimental context. "
) * 6


def _fixture(container_open: str, *, figure_class: str = "article_figure") -> str:
    return f"""
    <!doctype html><html><head><title>Example publisher article</title></head>
    <body>
      <nav class="site-navigation">Navigation home journals and author services</nav>
      <div class="cookie-banner">Accept all cookies to continue</div>
      <aside class="related-articles">Related articles and recommendations</aside>
      <div class="metrics-panel">Metrics: 999 citations and views</div>
      <article class="publisher-page">
        {container_open}
          <h1>Publisher Article Title</h1>
          <section><h2>Introduction</h2><p>{LONG_TEXT}</p></section>
          <section><h2>Results</h2><p>{LONG_TEXT}</p></section>
          <figure class="{figure_class}">
            <img src="figure-1.png" alt="Figure 1">
            <figcaption class="NLM_caption">Figure 1: A quantitative response across the tested conditions.</figcaption>
          </figure>
          <div class="image_table"><div class="img-tbl__caption">Table 1: Summary of measured parameters.</div></div>
          <a href="/suppl/si-file-s1.pdf">Supporting Information (PDF)</a>
        </div>
      </article>
      <section class="ref-list"><h2>References</h2><p>References noise must not leak into the extracted body.</p></section>
      <footer>Copyright and publisher navigation footer</footer>
    </body></html>
    """


CASES = [
    ("ACS", "10.1021/acscentsci.3c01173", '<div class="article_content">'),
    ("RSC", "10.1039/D4SC04519J", '<div id="pnl--content">'),
    ("Elsevier DOM", "10.1016/j.heliyon.2024.e28605", '<div id="body">'),
    ("Wiley", "10.1002/ece3.11698", '<div class="article-section__content">'),
    ("Nature", "10.1038/s41467-026-78161-0", '<div class="c-article-body">'),
    ("Springer", "10.1007/s00216-026-06781-y", '<div data-test="article-body">'),
    ("AIP", "10.1063/5.0216374", '<div class="widget-ArticleFulltext">'),
    ("OUP", "10.1093/nar/gkaf203", '<div class="article-body">'),
    ("Science", "10.1126/sciadv.adx3420", '<div id="bodymatter">'),
    ("PNAS", "10.1073/pnas.2613985123", '<div class="bodySection">'),
    ("MDPI", "10.3390/ma19245314", '<div class="html-article">'),
]


@pytest.mark.parametrize(("publisher", "doi", "container"), CASES)
def test_publisher_specific_containers_extract_body_captions_and_si(
    tmp_path, publisher, doi, container
):
    html = _fixture(container)
    result = parse_publisher_html(html, doi)

    assert result is not None, publisher
    assert result.text_chars > 450
    assert result.title == "Publisher Article Title"
    combined = "\n".join(text for _heading, text in result.sections)
    assert "12.5 ± 0.3 nm" in combined
    assert "References noise must not leak" not in combined
    assert "Related articles and recommendations" not in combined
    assert "Accept all cookies" not in combined
    assert [label for _kind, label, _caption in result.figures_tables] == [
        "Figure 1", "Table 1",
    ]
    assert any("si-file-s1.pdf" in link for link in result.si_links)


def test_elsevier_embedded_application_json_body_is_parsed():
    embedded = (
        '<section id="sec1"><h2>Introduction</h2><p>' + LONG_TEXT + '</p></section>'
        '<section id="sec2"><h2>Experimental results</h2><p>' + LONG_TEXT + '</p>'
        '<figure><figcaption>Figure 2: JSON-provided caption.</figcaption></figure></section>'
        '<a href="/suppl/elsevier-s1.pdf">Supplementary information</a>'
    )
    payload = json.dumps({"articleBody": embedded})
    html = (
        '<html><body><main id="body"><div class="loading-shell">Loading article</div></main>'
        '<script type="application/json" id="article-data">' + payload + '</script>'
        '<aside class="related">Recommended reading</aside></body></html>'
    )
    result = parse_publisher_html(html, "10.1016/j.example.2026.12345")

    assert result is not None
    assert result.publisher == "elsevier"
    assert result.text_chars > 450
    assert "Experimental results" in " ".join(title for title, _ in result.sections)
    assert any(label == "Figure 2" for _kind, label, _caption in result.figures_tables)
    assert any("elsevier-s1.pdf" in link for link in result.si_links)


def test_elsevier_sciencedirect_api_json_nested_nodes_restore_full_text():
    paragraph = LONG_TEXT * 9
    payload = {
        "article": {
            "sections": [
                {
                    "#name": "section",
                    chr(36) * 2: [
                        {"#name": "section-title", "_": "Introduction"},
                        {"#name": "para", "_": paragraph},
                        {"#name": "section-title", "_": "Experimental results"},
                        {"#name": "para", "_": paragraph},
                        {"#name": "para", "_": paragraph},
                    ],
                }
            ]
        }
    }
    html = (
        '<html><body><main id="body"><div class="loading-shell">Loading</div></main>'
        '<script type="application/json" id="article-data">'
        + json.dumps(payload)
        + "</script></body></html>"
    )

    result = parse_publisher_html(
        html, "10.1016/probe", minimum_text_chars=2500,
    )

    assert result is not None
    assert result.publisher == "elsevier"
    assert result.word_count >= 600
    headings = " ".join(title for title, _body in result.sections)
    assert "Introduction" in headings
    assert "Experimental results" in headings
    assert "Loading" not in " ".join(body for _title, body in result.sections)


@pytest.mark.parametrize(
    "container_open",
    [
        '<section class="article-section__content">',
        '<section class="article-section__full">',
        '<div id="article__content">',
    ],
    ids=["wiley-section-content", "wiley-section-full", "wiley-article-content-id"],
)
def test_wiley_full_text_containers_extract_complete_body(container_open):
    paragraph = LONG_TEXT * 8
    closing = "</section>" if container_open.startswith("<section") else "</div>"
    html = (
        "<html><body><article><h1>Wiley test article</h1>"
        + container_open
        + "<h2>Methods</h2><p>" + paragraph + "</p>"
        + "<h2>Results</h2><p>" + paragraph + "</p>"
        + closing
        + "</article></body></html>"
    )

    result = parse_publisher_html(
        html, "10.1002/probe", minimum_text_chars=2500,
    )

    assert result is not None
    assert result.publisher == "wiley"
    assert result.word_count >= 600
    assert "Methods" in " ".join(title for title, _body in result.sections)
    assert "Results" in " ".join(title for title, _body in result.sections)


def test_publisher_parser_keeps_nested_section_hierarchy_and_removes_references():
    html = """
    <html><body><article>
      <div class="article-body">
        <h1>A structured article</h1>
        <h2>Results</h2><p>First result. """ + LONG_TEXT + """</p>
        <h3>Temperature dependence</h3><p>The temperature series was 298 K. """ + LONG_TEXT + """</p>
        <h2>Discussion</h2><p>Interpretation and mechanism. """ + LONG_TEXT + """</p>
        <div class="references"><p>Reference citation noise</p></div>
      </div>
    </article></body></html>
    """
    result = parse_publisher_html(html, "10.9999/example", minimum_text_chars=300)
    assert result is not None
    headings = [heading for heading, _text in result.sections]
    assert "Results" in headings
    assert "Results > Temperature dependence" in headings
    assert "Discussion" in headings
    assert "Reference citation noise" not in str(result.sections)


def test_literature_extractor_preserves_quantitative_html_claims_and_si_links(tmp_path):
    html_path = tmp_path / "article.html"
    html_path.write_text(
        _fixture('<div class="article_content">'), encoding="utf-8"
    )
    paper = LiteratureExtractor().extract(
        "10.1021/acscentsci.3c01173", html_path=html_path,
    )
    assert paper.figures_tables
    assert any(item.kind == "table" for item in paper.figures_tables)
    assert paper.quantitative_claims
    assert any("12.5 ± 0.3 nm" in item.claim for item in paper.quantitative_claims)
    assert any(item.title == "Supplementary Information Links" for item in paper.sections)


def test_cli_check_publishers_writes_zero_quota_report_and_diagnostic_table(
    tmp_path, monkeypatch, capsys
):
    import find_problem.fetcher as fetcher_module

    html_path = tmp_path / "publisher.html"
    html_path.write_text(_fixture('<div class="article_content">'), encoding="utf-8")
    manifest = tmp_path / "samples.json"
    manifest.write_text(json.dumps({
        "samples": [{"publisher": "acs", "doi": "10.1021/acscentsci.3c01173"}]
    }), encoding="utf-8")
    output = tmp_path / "publisher_check.json"
    observed = {}

    class FakeFetcher:
        def __init__(self, *, config=None):
            observed["config"] = config

        def fetch(self, doi, output_dir, **kwargs):
            observed["doi"] = doi
            observed["kwargs"] = kwargs
            return SimpleNamespace(
                main_status="OK", method_used="Tier1_OA_HTML",
                main_html_path=str(html_path), error_reason=None,
            )

    monkeypatch.setattr(fetcher_module, "LiteratureFetcher", FakeFetcher)
    exit_code = main([
        "check-publishers", "--publishers", "acs",
        "--sample-manifest", str(manifest), "--output", str(output),
    ])

    assert exit_code == 0
    assert observed["kwargs"]["allow_vpn_pdf"] is False
    assert observed["kwargs"]["max_vpn_downloads"] == 0
    assert observed["kwargs"]["html_only"] is True
    assert observed["kwargs"]["include_si"] is False
    assert observed["kwargs"]["require_pdf"] is False
    assert observed["kwargs"]["oa_only"] is False
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["quota_policy"] == {
        "allow_vpn_pdf": False,
        "max_vpn_downloads": 0,
        "html_only": True,
        "include_si_pdf": False,
    }
    assert report["summary"]["successful_extractions"] == 1
    assert report["results"][0]["extracted_words"] > 100
    rendered = capsys.readouterr().out
    assert "Publisher | DOI | Method | Valid HTML" in rendered
    assert "Tier1_OA_HTML" in rendered


def test_fetch_html_only_never_probes_oa_pdf_or_pdf_fallback(tmp_path, monkeypatch):
    from find_problem.fetcher import LiteratureFetcher

    html = _fixture('<div class="article_content">')
    fetcher = LiteratureFetcher(config={"retrieval": {"enable_headless_html": False}})
    calls = []

    def public_html(doi, paper=None):
        calls.append((doi, paper))
        return html, "OK", []

    monkeypatch.setattr(fetcher, "_fetch_public_article_html", public_html)
    result = fetcher.fetch(
        "10.1021/acscentsci.3c01173",
        tmp_path,
        include_si=False,
        require_pdf=False,
        allow_vpn_pdf=False,
        max_vpn_downloads=0,
        html_only=True,
    )

    assert result.main_status.value == "OK"
    assert result.method_used == "Tier1_OA_HTML"
    assert result.main_html_path
    assert Path(result.main_html_path).is_file()
    assert not list(tmp_path.glob("*.pdf"))
    assert calls == [("10.1021/acscentsci.3c01173", None)]


def test_elsevier_supports_body_class_and_section_id_dom_variants():
    for wrapper in ('<div class="Body">', '<div class="outer"><div id="not-body">'):
        html = (
            "<html><body>" + wrapper
            + '<section id="sec1"><h2>Introduction</h2><p>' + LONG_TEXT + "</p></section>"
            + '<section id="sec2"><h2>Results</h2><p>' + LONG_TEXT + "</p></section>"
            + "</div></body></html>"
        )
        result = parse_publisher_html(html, "10.1016/j.example.2026.12345")
        assert result is not None
        assert result.text_chars > 450

    sections_html = (
        "<html><body><main>"
        + '<section id="sec1"><h2>Introduction</h2><p>' + LONG_TEXT + "</p></section>"
        + '<section id="sec2"><h2>Results</h2><p>' + LONG_TEXT + "</p></section>"
        + "</main></body></html>"
    )
    result = parse_publisher_html(
        sections_html, "10.1016/j.example.2026.12345", minimum_text_chars=300,
    )
    assert result is not None
    assert "Introduction" in " ".join(title for title, _ in result.sections)


@pytest.mark.parametrize(
    ("doi", "container"),
    [
        ("10.3389/fchem.2024.1234567", '<div class="JournalFullText">'),
        ("10.1088/2053-1583/ad1234", '<div class="article-text">'),
        ("10.1080/14686996.2024.1234567", '<div class="NLM_article-body">'),
        ("10.26599/aps.2024.1234567", '<div class="article-content">'),
    ],
)
def test_frontiers_iop_taylor_francis_and_sciopen_fallbacks(doi, container):
    result = parse_publisher_html(_fixture(container), doi)
    assert result is not None
    assert result.text_chars > 450
    assert any(label == "Figure 1" for _kind, label, _caption in result.figures_tables)


def test_aip_oup_silverchair_chapter_paragraph_selector():
    html = (
        '<html><body><div class="widget-ArticleFulltext">'
        '<h1>Silverchair Article</h1><h2>Methods</h2>'
        '<div class="chapter-para">' + LONG_TEXT + "</div>"
        '<h2>Results</h2><div class="chapter-para">' + LONG_TEXT + "</div>"
        "</div></body></html>"
    )
    result = parse_publisher_html(html, "10.1093/nar/gkaf203")
    assert result is not None
    assert result.text_chars > 450
    assert "12.5 ± 0.3 nm" in " ".join(text for _heading, text in result.sections)



def test_elsevier_window_preloaded_state_and_section_class_are_parsed():
    embedded = (
        '<section class="section" id="sec-introduction">'
        '<h2>Introduction</h2><p>' + LONG_TEXT + '</p></section>'
        '<section class="section" id="sec-results">'
        '<h2>Results</h2><p>' + LONG_TEXT + '</p>'
        '<figure><figcaption>Figure 3: Hydrated ScienceDirect caption.</figcaption></figure>'
        '</section>'
        '<a href="/suppl/elsevier-state-s1.pdf">Supporting Information</a>'
    )
    state = {"article": {"articleBody": embedded}}
    script = "window.__PRELOADED_STATE__ = " + json.dumps(state) + ";"
    html = (
        '<html><head><link rel="canonical" '
        'href="https://www.sciencedirect.com/science/article/pii/S123456789"></head>'
        '<body><main id="body"><div class="loading-shell">Loading article</div></main>'
        '<script>' + script + '</script></body></html>'
    )
    result = parse_publisher_html(html, "10.1016/j.example.2026.12345")

    assert result is not None
    assert result.publisher == "elsevier"
    headings = " ".join(title for title, _body in result.sections)
    assert "Introduction" in headings
    assert "Results" in headings
    assert any(label == "Figure 3" for _kind, label, _caption in result.figures_tables)
    assert any("elsevier-state-s1.pdf" in link for link in result.si_links)

def test_sdfe_body_envelope_content_list_is_converted_to_article_html():
    from find_problem.publisher_parsers import _json_to_html

    paragraph = LONG_TEXT * 14
    payload = {
        "content": [{
            "#name": "body",
            "$$": [{
                "#name": "section",
                "$$": [
                    {"#name": "section-title", "_": "Introduction"},
                    {"#name": "para", "_": paragraph},
                    {"#name": "section-title", "_": "Results"},
                    {"#name": "para", "_": paragraph},
                ],
            }],
        }],
    }
    converted = _json_to_html(payload)
    assert "<h2>Introduction</h2>" in converted
    assert "<h2>Results</h2>" in converted
    assert len(converted.split()) >= 600

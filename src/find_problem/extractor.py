"""Structured PDF / PMC XML extraction with explicit main-text and SI page tags."""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable

from .schemas import (
    ExtractedPaper, FigureTableRecord, PaperSection, Provenance,
    QuantitativeClaim, StatedLimitation,
)
from .publisher_parsers import parse_publisher_html


HEADING_ALIASES = {
    "abstract": "Abstract",
    "introduction": "Introduction",
    "results": "Results",
    "result": "Results",
    "results and discussion": "Results and Discussion",
    "results & discussion": "Results and Discussion",
    "discussion": "Discussion",
    "associated content": "Associated Content",
    "supporting information": "Supporting Information",
    "methods": "Methods",
    "materials and methods": "Methods",
    "materials & methods": "Methods",
    "experimental section": "Methods",
    "experimental": "Methods",
    "limitations": "Limitations/Outlook",
    "limitations and outlook": "Limitations/Outlook",
    "outlook": "Limitations/Outlook",
    "future directions": "Limitations/Outlook",
    "future perspectives": "Limitations/Outlook",
    "conclusions": "Conclusions",
    "conclusion": "Conclusions",
}
HEADING_RE = re.compile(
    r"^\s*[■●•▪◆]?\s*(?:(?:\d+(?:\.\d+)*\.?\s+)?)"
    r"(Abstract|Introduction|Results?\s+(?:and|&)\s+Discussion|Results?|Discussion|"
    r"Associated\s+Content|Supporting\s+Information|Materials\s+(?:and|&)\s+Methods|Methods|"
    r"Experimental(?:\s+Section)?|Limitations(?:\s+and\s+Outlook)?|Outlook|"
    r"Future\s+(?:Directions|Perspectives)|Conclusions?)\s*$",
    re.I,
)
CAPTION_RE = re.compile(
    r"^\s*((?:Figure|Fig\.?|Table|Scheme)\s*\d+[A-Za-z]?)\s*[:.\-|–]?\s*(.*)$",
    re.I,
)
DOI_RE = re.compile(r"10\.\d{4,9}/[^\s<>\]]+", re.I)
QUANTITATIVE_VALUE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?P<value>[+-]?\d+(?:\.\d+)?"
    r"(?:\s*(?:±|\+/-)\s*\d+(?:\.\d+)?)?)\s*"
    r"(?P<unit>%|°C|K|nm|µm|μm|mm|cm|mL|µL|μL|mg|g|kg|mol|mmol|"
    r"MPa|GPa|kPa|Pa|V|mV|A|mA|eV|meV|s|min|h|d|wt%|at%|"
    r"[A-Za-zµμÅ°]+(?:[·⋅/][A-Za-zµμÅ°0-9^-]+)*)"
    r"(?![A-Za-z])",
    re.I,
)


def _norm_space(text: str) -> str:
    return " ".join((text or "").replace("\u00a0", " ").split())


def _tag(source: str, page: int | str) -> str:
    return f"[{source}, p.{page}]"


def _pdf_pages(path: Path) -> list[str]:
    """Prefer PyMuPDF; fall back to pypdf. Both are optional runtime integrations."""
    try:
        import pymupdf  # type: ignore
        with pymupdf.open(str(path)) as document:
            return [page.get_text("text") or "" for page in document]
    except ImportError:
        pass
    try:
        from pypdf import PdfReader  # type: ignore
        return [(page.extract_text() or "") for page in PdfReader(str(path)).pages]
    except ImportError as exc:
        raise RuntimeError("PDF extraction requires PyMuPDF or pypdf to be installed") from exc


def _strip_xml_namespace(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _iter_xml(element: ET.Element, name: str) -> Iterable[ET.Element]:
    target = name.lower()
    for node in element.iter():
        if _strip_xml_namespace(node.tag) == target:
            yield node


def _xml_text(element: ET.Element | None) -> str:
    if element is None:
        return ""
    return _norm_space(" ".join(element.itertext()))


class _PublisherHTMLParser(HTMLParser):
    """Small stdlib parser that retains article blocks while excluding page chrome."""

    _SKIP_TAGS = {"script", "style", "noscript", "nav", "header", "footer", "aside"}
    _VOID_TAGS = {
        "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
        "meta", "param", "source", "track", "wbr",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[tuple[str, str, str]] = []
        self.si_links: list[str] = []
        self.current_heading = "Unclassified"
        self._skip_stack: list[str] = []
        self._context_stack: list[tuple[str, str]] = []
        self._capture: dict[str, Any] | None = None

    @staticmethod
    def _attrs(attrs: list[tuple[str, str | None]]) -> dict[str, str]:
        return {key.lower(): str(value or "") for key, value in attrs}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        values = self._attrs(attrs)
        if self._skip_stack:
            if tag not in self._VOID_TAGS:
                self._skip_stack.append(tag)
            return
        marker = (values.get("id", "") + " " + values.get("class", "")).casefold()
        if tag in self._SKIP_TAGS or any(
            term in marker for term in (
                "ref-list", "references", "bibliography", "footnotes",
                "site-header", "site-footer", "cookie", "consent", "metrics",
                "related", "recommend", "sidebar", "side-bar", "citation-list",
                "social-share", "share-tools", "advert", "article-tools",
                "purchase-panel", "access-panel", "login-panel", "breadcrumb",
            )
        ):
            if tag not in self._VOID_TAGS:
                self._skip_stack.append(tag)
            return
        if tag == "a":
            href = values.get("href", "").strip()
            lowered = href.casefold()
            if href and any(term in lowered for term in (
                "suppinfo", "supporting", "supplement", "si.pdf", "supplementary",
            )):
                if href not in self.si_links:
                    self.si_links.append(href)
        if any(term in marker for term in ("abstract", "abstract-content")) and tag in (
            "section", "div", "article",
        ):
            self._context_stack.append((tag, self.current_heading))
            self.current_heading = "Abstract"
        is_heading = tag in {"h1", "h2", "h3", "h4", "h5", "h6"}
        is_named_heading = tag == "div" and any(
            term in marker for term in (
                "section-title", "sec-title", "nlm_sec_title",
                "article-section__title", "heading",
            )
        )
        is_named_paragraph = tag == "div" and any(
            term in marker for term in (
                "nlm_para", "paragraph", "body-paragraph", "article__para",
            )
        )
        is_caption_container = "caption" in marker
        if self._capture is None and (
            tag in {"title", "p", "li", "figcaption", "caption"}
            or is_heading or is_named_heading or is_named_paragraph or is_caption_container
        ):
            kind = "heading" if is_heading or is_named_heading else (
                "title" if tag == "title" else
                "caption" if tag in {"figcaption", "caption"} or is_caption_container else
                "paragraph"
            )
            self._capture = {
                "tag": tag,
                "kind": kind,
                "text": [],
                "heading": self.current_heading,
            }

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self._skip_stack:
            for index in range(len(self._skip_stack) - 1, -1, -1):
                if self._skip_stack[index] == tag:
                    del self._skip_stack[index:]
                    break
            return
        if self._capture is not None and self._capture["tag"] == tag:
            captured = " ".join("".join(self._capture["text"]).split())
            kind = str(self._capture["kind"])
            heading = str(self._capture["heading"])
            if captured:
                if kind == "heading":
                    self.current_heading = captured
                    self.blocks.append((kind, captured, captured))
                else:
                    self.blocks.append((kind, captured, heading))
            self._capture = None
        if self._context_stack and self._context_stack[-1][0] == tag:
            _context_tag, previous_heading = self._context_stack.pop()
            self.current_heading = previous_heading

    def handle_data(self, data: str) -> None:
        if not self._skip_stack and self._capture is not None:
            self._capture["text"].append(data)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)


class LiteratureExtractor:
    """Create the canonical ExtractedPaper interchange object from PDF and/or PMC XML."""

    def __init__(self, *, include_other_sections: bool = True) -> None:
        self.include_other_sections = include_other_sections

    @staticmethod
    def _heading(line: str) -> str | None:
        match = HEADING_RE.match(_norm_space(line).strip(" ."))
        if not match:
            return None
        key = _norm_space(match.group(1)).lower()
        return HEADING_ALIASES.get(key, "Methods" if key.startswith("experimental") else None)

    @staticmethod
    def _classify_heading(heading: str) -> str:
        lowered = heading.casefold()
        if "result" in lowered and "discussion" in lowered:
            return "Results and Discussion"
        if "result" in lowered:
            return "Results"
        if "discussion" in lowered:
            return "Discussion"
        if "method" in lowered or "experimental" in lowered:
            return "Methods"
        if any(word in lowered for word in ("limitation", "outlook", "future")):
            return "Limitations/Outlook"
        return heading

    def _extract_pdf(
        self, path: Path, doi: str, source_label: str,
        sections: list[PaperSection], figures: list[FigureTableRecord],
        limitations: list[StatedLimitation],
    ) -> str:
        pages = _pdf_pages(path)
        title = ""
        current_heading = "Unclassified"
        section_chunks: dict[str, list[str]] = {}
        abstract_chunks: list[str] = []
        caption_records: list[FigureTableRecord] = []
        for page_num, page_text in enumerate(pages, start=1):
            lines = [line.strip() for line in (page_text or "").splitlines() if line.strip()]
            # The first plausible line is a conservative title fallback, not an inferred citation.
            if not title and source_label == "Main Text" and page_num == 1:
                for line in lines[:16]:
                    clean = _norm_space(line)
                    if len(clean) >= 12 and not clean.lower().startswith(("doi:", "https://doi.org", "www.")):
                        title = clean
                        break
            caption_buffer: tuple[str, str, int] | None = None

            def flush_caption() -> None:
                nonlocal caption_buffer
                if caption_buffer:
                    label, caption, cap_page = caption_buffer
                    kind = "table" if label.lower().startswith("table") else "figure"
                    caption_records.append(FigureTableRecord(
                        kind=kind, label=label,
                        caption=f"{_tag(source_label, cap_page)} {caption}".strip(),
                        provenance=Provenance(doi, "Figure/Table captions", label),
                    ))
                    caption_buffer = None

            for line in lines:
                clean = _norm_space(line)
                cap = CAPTION_RE.match(clean)
                if cap:
                    flush_caption()
                    caption_buffer = (cap.group(1), cap.group(2), page_num)
                    continue
                if caption_buffer:
                    if len(clean) < 180 and not self._heading(clean):
                        label, previous, cap_page = caption_buffer
                        caption_buffer = (label, (previous + " " + clean).strip(), cap_page)
                        continue
                    flush_caption()
                heading = self._heading(clean)
                if heading:
                    # A standalone SI PDF's cover label identifies the file, not a body section.
                    if source_label != "Main Text" and heading == "Supporting Information":
                        continue
                    current_heading = heading
                    continue
                if clean.lower().startswith("doi:"):
                    continue
                chunk = f"{_tag(source_label, page_num)} {clean}"
                if current_heading == "Abstract":
                    abstract_chunks.append(chunk)
                else:
                    section_chunks.setdefault(self._classify_heading(current_heading), []).append(chunk)
            flush_caption()

        if title:
            title_section = "Title" if source_label == "Main Text" else f"{source_label} Title"
            sections.append(PaperSection(
                title_section, f"{_tag(source_label, 1)} {title}",
                Provenance(doi, title_section, "NOT_REPORTED"),
            ))
        if abstract_chunks:
            sections.append(PaperSection(
                "Abstract", "\n".join(abstract_chunks),
                Provenance(doi, "Abstract", "NOT_REPORTED"),
            ))
        for heading, chunks in section_chunks.items():
            text = "\n".join(chunks).strip()
            if not text:
                continue
            sections.append(PaperSection(
                heading, text, Provenance(doi, heading, "NOT_REPORTED"),
            ))
            if heading == "Limitations/Outlook":
                limitations.append(StatedLimitation(
                    text, Provenance(doi, heading, "NOT_REPORTED"),
                ))
        figures.extend(caption_records)
        return title

    def _extract_pmc_xml(
        self, path: Path, doi: str, source_label: str,
        sections: list[PaperSection], figures: list[FigureTableRecord],
        limitations: list[StatedLimitation],
    ) -> str:
        root = ET.parse(path).getroot()
        title = ""
        article_title = next(_iter_xml(root, "article-title"), None)
        if article_title is not None:
            title = _xml_text(article_title)
            sections.append(PaperSection(
                "Title", f"[{source_label}, p.XML] {title}",
                Provenance(doi, "Title", "NOT_REPORTED"),
            ))
        abstract_node = next(_iter_xml(root, "abstract"), None)
        if abstract_node is not None:
            abstract = _xml_text(abstract_node)
            if abstract:
                sections.append(PaperSection(
                    "Abstract", f"[{source_label}, p.XML] {abstract}",
                    Provenance(doi, "Abstract", "NOT_REPORTED"),
                ))
        body = next(_iter_xml(root, "body"), None)
        if body is not None:
            for sec in _iter_xml(body, "sec"):
                heading_node = next(_iter_xml(sec, "title"), None)
                heading = _xml_text(heading_node) or "Unclassified"
                heading = self._classify_heading(heading)
                paragraphs = [
                    _xml_text(node) for node in _iter_xml(sec, "p")
                    if _xml_text(node)
                ]
                if paragraphs:
                    text = "\n".join(f"[{source_label}, p.XML] {para}" for para in paragraphs)
                    sections.append(PaperSection(
                        heading, text, Provenance(doi, heading, "NOT_REPORTED"),
                    ))
                    if heading == "Limitations/Outlook":
                        limitations.append(StatedLimitation(
                            text, Provenance(doi, heading, "NOT_REPORTED"),
                        ))
        for kind, element_name in (("figure", "fig"), ("table", "table-wrap")):
            for node in _iter_xml(root, element_name):
                label_node = next(_iter_xml(node, "label"), None)
                caption_node = next(_iter_xml(node, "caption"), None)
                label = _xml_text(label_node) or ("Figure" if kind == "figure" else "Table")
                caption = _xml_text(caption_node)
                if caption:
                    figures.append(FigureTableRecord(
                        kind=kind, label=label, caption=f"[{source_label}, p.XML] {caption}",
                        provenance=Provenance(doi, "Figure/Table captions", label),
                    ))
        return title

    def _extract_article_html(
        self,
        path: Path,
        doi: str,
        sections: list[PaperSection],
        figures: list[FigureTableRecord],
        limitations: list[StatedLimitation],
    ) -> str:
        """Extract all substantive publisher HTML sections, captions, and SI links."""
        html = path.read_text(encoding="utf-8", errors="replace")

        # Prefer a publisher-specific DOM boundary. Short/failed parses fall through
        # to the established generic parser below, preserving backward compatibility.
        try:
            publisher_article = parse_publisher_html(
                html, doi, minimum_text_chars=450,
            )
        except Exception:
            publisher_article = None
        if publisher_article is not None:
            title = publisher_article.title
            if title:
                sections.append(PaperSection(
                    "Title", f"[Main Text, HTML] {title}",
                    Provenance(doi, "Title", "NOT_REPORTED"),
                ))
            for heading, body in publisher_article.sections:
                clean_heading = _norm_space(heading) or "Unclassified"
                tagged_text = "\n".join(
                    f"[Main Text, HTML] {paragraph}"
                    for paragraph in body.splitlines() if paragraph.strip()
                )
                if not tagged_text:
                    continue
                sections.append(PaperSection(
                    clean_heading, tagged_text,
                    Provenance(doi, clean_heading, "NOT_REPORTED"),
                ))
                if any(term in clean_heading.casefold() for term in (
                    "limitation", "outlook", "future direction",
                )):
                    limitations.append(StatedLimitation(
                        tagged_text, Provenance(doi, clean_heading, "NOT_REPORTED"),
                    ))
            for kind, label, caption in publisher_article.figures_tables:
                figures.append(FigureTableRecord(
                    kind=kind, label=label,
                    caption=f"[Main Text, HTML] {caption}",
                    provenance=Provenance(doi, "Figure/Table captions", label),
                ))
            if publisher_article.si_links:
                links_text = "\n".join(
                    f"[Main Text, HTML] {url}" for url in publisher_article.si_links
                )
                sections.append(PaperSection(
                    "Supplementary Information Links", links_text,
                    Provenance(doi, "Supplementary Information Links", "NOT_REPORTED"),
                ))
            return title

        parser = _PublisherHTMLParser()
        parser.feed(html)
        parser.close()

        # Some ScienceDirect responses embed their article body in JSON instead of
        # exposing it in the first HTML response. Only inspect explicit full-text keys.
        captured_chars = sum(
            len(text) for kind, text, _heading in parser.blocks if kind == "paragraph"
        )
        if captured_chars < 1800:
            script_payloads = re.findall(
                r"<script\b[^>]*>(.*?)</script\s*>", html, flags=re.I | re.S,
            )
            wanted_keys = {
                "articlebody", "article_body", "bodyhtml", "body_html",
                "fulltext", "full_text", "contenthtml", "content_html",
                "originaltext", "original_text",
            }
            embedded_fragments: list[str] = []

            def collect_json_body(node: Any, key: str = "") -> None:
                normalized_key = re.sub(r"[^a-z0-9_]", "", str(key).casefold())
                if isinstance(node, str):
                    if normalized_key in wanted_keys and len(node.strip()) >= 500:
                        embedded_fragments.append(node.strip())
                    return
                if isinstance(node, dict):
                    for child_key, child_value in node.items():
                        collect_json_body(child_value, str(child_key))
                elif isinstance(node, list):
                    for child_value in node:
                        collect_json_body(child_value, key)

            for payload in script_payloads:
                candidate = payload.strip()
                if not candidate or not (candidate.startswith("{") or candidate.startswith("[")):
                    continue
                try:
                    collect_json_body(json.loads(candidate))
                except (json.JSONDecodeError, TypeError, ValueError):
                    continue

            for fragment in embedded_fragments:
                if re.search(r"<(?:p|div|section|article)\b", fragment, re.I):
                    embedded_parser = _PublisherHTMLParser()
                    embedded_parser.feed(fragment)
                    embedded_parser.close()
                    parser.blocks.extend(embedded_parser.blocks)
                    for link in embedded_parser.si_links:
                        if link not in parser.si_links:
                            parser.si_links.append(link)
                else:
                    parser.blocks.append(("paragraph", fragment, "Unclassified"))

        title = next(
            (text for kind, text, _heading in parser.blocks
             if kind == "heading" and text and not self._heading(text)),
            "",
        )
        if not title:
            title = next(
                (text for kind, text, _heading in parser.blocks if kind == "title" and text),
                "",
            )
        if title:
            sections.append(PaperSection(
                "Title", f"[Main Text, HTML] {title}",
                Provenance(doi, "Title", "NOT_REPORTED"),
            ))

        section_chunks: dict[str, list[str]] = {}
        for kind, text, heading in parser.blocks:
            if kind != "paragraph" or not text:
                continue
            raw_heading = _norm_space(heading or "Unclassified").strip()
            normalized_heading = self._heading(raw_heading) or raw_heading or "Unclassified"
            normalized_heading = self._classify_heading(normalized_heading)
            section_chunks.setdefault(normalized_heading, []).append(text)

        for heading, chunks in section_chunks.items():
            text = "\n".join(f"[Main Text, HTML] {chunk}" for chunk in chunks).strip()
            if not text:
                continue
            sections.append(PaperSection(
                heading, text, Provenance(doi, heading, "NOT_REPORTED"),
            ))
            if heading == "Limitations/Outlook":
                limitations.append(StatedLimitation(
                    text, Provenance(doi, heading, "NOT_REPORTED"),
                ))

        figure_number = 0
        table_number = 0
        for _kind, caption, _heading in parser.blocks:
            if _kind != "caption":
                continue
            match = CAPTION_RE.match(caption)
            if match:
                label = match.group(1)
                body = match.group(2) or caption
            else:
                if caption.casefold().startswith("table"):
                    table_number += 1
                    label = f"Table {table_number}"
                else:
                    figure_number += 1
                    label = f"Figure {figure_number}"
                body = caption
            kind = "table" if label.casefold().startswith("table") else "figure"
            figures.append(FigureTableRecord(
                kind=kind,
                label=label,
                caption=f"[Main Text, HTML] {body}".strip(),
                provenance=Provenance(doi, "Figure/Table captions", label),
            ))

        if parser.si_links:
            links_text = "\n".join(f"[Main Text, HTML] {url}" for url in parser.si_links)
            sections.append(PaperSection(
                "Supplementary Information Links", links_text,
                Provenance(doi, "Supplementary Information Links", "NOT_REPORTED"),
            ))
        return title

    def extract(
        self,
        doi: str,
        *,
        pdf_path: str | Path | None = None,
        si_pdf_paths: list[str | Path] | None = None,
        xml_path: str | Path | None = None,
        html_path: str | Path | None = None,
        figures_dir: str | Path | None = None,
        output_json: str | Path | None = None,
    ) -> ExtractedPaper:
        """Extract main text, SI, abstract, named sections and figure/table captions.

        PDF page numbers are one-based. PMC XML and publisher HTML are tagged with
        their source type rather than inventing PDF page numbers.
        """
        clean_doi = str(doi or "").strip()
        if not clean_doi:
            raise ValueError("doi must be provided for provenance")
        sections: list[PaperSection] = []
        figures: list[FigureTableRecord] = []
        limitations: list[StatedLimitation] = []
        title = ""
        if xml_path is not None:
            title = self._extract_pmc_xml(Path(xml_path), clean_doi, "Main Text",
                                          sections, figures, limitations) or title
        if pdf_path is not None:
            title = self._extract_pdf(Path(pdf_path), clean_doi, "Main Text",
                                      sections, figures, limitations) or title
        if html_path is not None:
            title = self._extract_article_html(Path(html_path), clean_doi,
                                               sections, figures, limitations) or title
            if figures_dir is not None:
                asset_root = Path(figures_dir).expanduser()
                if not asset_root.is_dir():
                    raise FileNotFoundError(f"figure asset directory not found: {asset_root}")
                for item in figures:
                    match = re.match(r"^(?:Figure|Fig\.?|Scheme)\s*(\d+)\b", item.label, re.I)
                    if item.kind == "figure" and match:
                        asset = asset_root / f"fig_{int(match.group(1))}_full_pdf.png"
                        if not asset.is_file():
                            raise FileNotFoundError(
                                f"local rendered figure asset missing for {item.label}: {asset}"
                            )
        for si_path in si_pdf_paths or []:
            self._extract_pdf(Path(si_path), clean_doi, "SI", sections, figures, limitations)
        # Prefer the XML title if the PDF's first page starts with a journal masthead.
        if title:
            doi_match = DOI_RE.search(title)
            if doi_match:
                title = title[:doi_match.start()].strip()
        quantitative_claims: list[QuantitativeClaim] = []
        seen_quantities: set[tuple[str, str, str]] = set()
        for section in sections:
            if "[Main Text, HTML]" not in section.text:
                continue
            for line in section.text.splitlines():
                clean_line = _norm_space(re.sub(r"^\[Main Text, HTML\]\s*", "", line))
                for match in QUANTITATIVE_VALUE_RE.finditer(clean_line):
                    raw_value = _norm_space(match.group("value"))
                    unit = match.group("unit").strip()
                    key = (section.title, raw_value, unit.casefold())
                    if key in seen_quantities:
                        continue
                    seen_quantities.add(key)
                    value: int | float | str = (
                        float(raw_value)
                        if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", raw_value)
                        else raw_value
                    )
                    quantitative_claims.append(QuantitativeClaim(
                        claim=clean_line, value=value, unit=unit,
                        provenance=Provenance(doi, section.title, "NOT_REPORTED"),
                    ))
        paper = ExtractedPaper(
            doi=clean_doi, sections=sections, figures_tables=figures,
            quantitative_claims=quantitative_claims,
            stated_limitations=limitations,
        )
        if output_json is not None:
            target = Path(output_json)
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_suffix(target.suffix + ".tmp")
            temporary.write_text(json.dumps(paper.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(target)
        return paper


def extract_paper(doi: str, **kwargs: Any) -> ExtractedPaper:
    """Convenience wrapper around LiteratureExtractor.extract()."""
    options = kwargs.pop("extractor_options", {})
    return LiteratureExtractor(**options).extract(doi, **kwargs)

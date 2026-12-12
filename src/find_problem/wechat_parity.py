"""WeChat_bat-compatible bundle export for rendered publisher HTML.

The exported filenames, top-level JSON keys, per-figure fields, section fields and
statistics mirror scripts/literature_pdf_extractor.py (EXTRACTOR_VERSION 2.2.0).
Rendered HTML has no PDF pagination or PDF render DPI, so the documented value 0 is
used for page_number, total_pages and render_dpi; meta records that these do not apply.
"""
from __future__ import annotations

import json
import re
import shutil
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

EXTRACTOR_VERSION = "2.2.0"
CAPTION_START_RE = re.compile(
    r"^\s*((?:Figure|FIGURE|Fig\.?|FIG\.?|Scheme|SCHEME)\s+(\d+))"
    r"\s*(?:[|｜:：.]|\s+[A-Z(（])"
)
_SKIP_TAGS = {"script", "style", "noscript", "nav", "header", "footer", "aside"}
_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}
_SECTION_RE = re.compile(
    r"^(abstract|introduction|results?|discussion|methods?|materials and methods|"
    r"experimental(?: section)?|conclusions?|limitations(?: and outlook)?|outlook|"
    r"supporting information)$",
    re.I,
)


def _expand_subpanel_token(raw_token: str) -> list[str]:
    token = raw_token.strip().strip("().,;:").lower()
    if not token:
        return []
    match = re.match(r"^([a-z])\s*(?:[-–—]|to)\s*([a-z])$", token)
    if match:
        start, end = ord(match.group(1)), ord(match.group(2))
        if start <= end and end - start <= 12:
            return [chr(code) for code in range(start, end + 1)]
    match = re.match(r"^([a-z])\s+and\s+([a-z])$", token)
    if match:
        return [match.group(1), match.group(2)]
    if "," in token:
        return [
            part.strip() for part in token.split(",")
            if len(part.strip()) == 1 and part.strip().isalpha()
        ]
    if len(token) == 1 and token.isalpha():
        return [token]
    return []


def parse_subpanels_from_caption(
    caption_text: str,
) -> tuple[list[str], dict[str, str]]:
    """Use the source extractor's caption marker grammar (bold-font hints are PDF-only)."""
    clean = " ".join((caption_text or "").split())
    body = clean
    header = CAPTION_START_RE.match(clean)
    if header:
        body = clean[header.end():].lstrip(" |｜:：.")
        title_sentence = re.match(
            r"^(?:Figure|Fig\\.?|Scheme)\\s+\\d+\\s*[|｜:：.]\\s*[^.]+?\\.\\s*(.*)$",
            clean,
            flags=re.IGNORECASE,
        )
        if title_sentence:
            # A caption that begins "(a) ..." has no title sentence before its
            # first panel; retain the complete post-header body in that case.
            title_prefix = clean[:title_sentence.start(1)]
            if not re.search(r"\\(\\s*a\\s*\\)", title_prefix, flags=re.IGNORECASE):
                body = title_sentence.group(1).lstrip()

    subpanels: list[str] = []
    clauses: dict[str, str] = {}
    marker = re.compile(
        r"(?:"
        r"(?:(?<=^)|(?<=[\s,;:\.]))"
        r"\(([a-zA-Z](?:\s*(?:[-–—,]|to|and)\s*[a-zA-Z])*)\)"
        r"|"
        r"(?:(?<=^)|(?<=[\.\;\:])\s+)(?:"
        r"\b([a-zA-Z](?:\s*[-–—,]\s*[a-zA-Z])+)\b[,]?"
        r"|"
        r"\b([a-z])\b(?:[,:]|\s+(?=[A-Z0-9]))"
        r"|"
        r"\b([A-Z])\b[,:]"
        r")"
        r")"
    )
    matches = list(marker.finditer(body))
    for index, match in enumerate(matches):
        raw = match.group(1) or match.group(2) or match.group(3) or match.group(4) or ""
        if raw == "I" and re.match(r"^\s*II\b", body[match.end():]):
            continue
        expanded = _expand_subpanel_token(raw)
        valid: list[str] = []
        for letter in expanded:
            if not subpanels:
                if letter in ("a", "b"):
                    valid.append(letter)
                    subpanels.append(letter)
            elif ord(letter) <= max(ord(item) for item in subpanels) + 3:
                valid.append(letter)
                if letter not in subpanels:
                    subpanels.append(letter)
        if valid:
            end = matches[index + 1].start() if index + 1 < len(matches) else len(body)
            clause = body[match.start():end].strip().rstrip(".;")
            key = "-".join((valid[0], valid[-1])) if len(valid) > 1 else valid[0]
            clauses[key] = clause

    if subpanels:
        ordered = sorted(set(subpanels))
        contiguous = [ordered[0]]
        for letter in ordered[1:]:
            if ord(letter) - ord(contiguous[-1]) == 1:
                contiguous.append(letter)
        subpanels = sorted(set(contiguous))
    return sorted(subpanels), clauses


def _bbox(value: Any) -> list[float]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            value = None
    if isinstance(value, (list, tuple)) and len(value) == 4:
        try:
            return [round(float(item), 2) for item in value]
        except (TypeError, ValueError):
            pass
    return [0.0, 0.0, 0.0, 0.0]


def _meta_first(meta: dict[str, list[str]], *keys: str) -> str:
    for key in keys:
        values = meta.get(key)
        if values:
            return str(values[0]).strip()
    return ""


def _year(value: str) -> int | str:
    match = re.search(r"\b(?:19|20)\d{2}\b", value or "")
    return int(match.group(0)) if match else "NOT_REPORTED"


class _RenderedHTMLParser(HTMLParser):
    """Capture article paragraphs, publisher metadata, SI hrefs and figure/caption assets."""

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.blocks: list[tuple[str, str, str]] = []
        self.figures: list[dict[str, Any]] = []
        self.meta: dict[str, list[str]] = {}
        self.si_links: list[str] = []
        self.heading = "Unclassified"
        self._context: list[tuple[str, str]] = []
        self._capture: dict[str, Any] | None = None
        self._skip: list[str] = []
        self._figure_stack: list[tuple[str, int, int]] = []
        self._element_stack: list[tuple[str, int]] = []
        self._element_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        values = {key.lower(): str(value or "") for key, value in attrs}
        if tag not in _VOID_TAGS:
            self._element_depth += 1
            depth = self._element_depth
            self._element_stack.append((tag, depth))
        else:
            depth = self._element_depth
        if tag == "meta":
            key = (values.get("name") or values.get("property") or "").strip().casefold()
            content = values.get("content", "").strip()
            if key and content:
                self.meta.setdefault(key, []).append(content)
            return
        if self._skip:
            if tag not in _VOID_TAGS:
                self._skip.append(tag)
            return
        marker = (values.get("id", "") + " " + values.get("class", "")).casefold()
        class_tokens = {item.casefold() for item in values.get("class", "").split()}
        if tag in _SKIP_TAGS or any(
            word in marker for word in ("ref-list", "references", "bibliography", "footnotes")
        ):
            if tag not in _VOID_TAGS:
                self._skip.append(tag)
            return
        if tag == "a":
            href = values.get("href", "").strip()
            if href and re.search(r"suppinfo|supporting|supplement|si(?:\.|%2e)pdf", href, re.I):
                link = urljoin(self.base_url, href)
                if link not in self.si_links:
                    self.si_links.append(link)
        is_figure = (
            tag == "figure"
            or bool(values.get("data-fp-figure-id", "").strip())
            or values.get("data-component", "").strip().casefold() == "figure"
            or bool(class_tokens.intersection({
                "figure", "fig", "nlm_fig", "article-figure", "figure-container",
            }))
        )
        if is_figure:
            self.figures.append({
                "caption": "",
                "figure_bbox": _bbox(values.get("data-fp-figure-bbox")),
                "caption_bbox": _bbox(values.get("data-fp-caption-bbox")),
                "asset": values.get("data-fp-image-file", ""),
            })
            self._figure_stack.append((tag, depth, len(self.figures) - 1))
        if tag in {"section", "div", "article"} and any(
            word in marker for word in ("abstract", "abstract-content")
        ):
            self._context.append((tag, self.heading))
            self.heading = "Abstract"

        is_heading = tag in {"h1", "h2", "h3", "h4", "h5", "h6"}
        is_caption = tag in {"figcaption", "caption"} or "caption" in marker
        if self._capture is None and (
            tag in {"title", "p", "li"} or is_heading or is_caption
        ):
            kind = "heading" if is_heading else (
                "title" if tag == "title" else "caption" if is_caption else "paragraph"
            )
            self._capture = {
                "tag": tag,
                "kind": kind,
                "text": [],
                "heading": self.heading,
                "figure_index": self._figure_stack[-1][2] if is_caption and self._figure_stack else None,
            }

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        closing_depth = None
        for open_index in range(len(self._element_stack) - 1, -1, -1):
            open_tag, open_depth = self._element_stack[open_index]
            if open_tag == tag:
                closing_depth = open_depth
                del self._element_stack[open_index:]
                self._element_depth = closing_depth - 1
                break
        if closing_depth is not None:
            while self._figure_stack and self._figure_stack[-1][1] >= closing_depth:
                self._figure_stack.pop()
        if self._skip:
            for index in range(len(self._skip) - 1, -1, -1):
                if self._skip[index] == tag:
                    del self._skip[index:]
                    break
            return
        if self._capture is not None and self._capture["tag"] == tag:
            value = " ".join("".join(self._capture["text"]).split())
            kind = self._capture["kind"]
            if value:
                if kind == "heading":
                    self.heading = value
                    self.blocks.append((kind, value, value))
                else:
                    self.blocks.append((kind, value, str(self._capture["heading"])))
                    figure_index = self._capture.get("figure_index")
                    if kind == "caption" and figure_index is not None:
                        self.figures[figure_index]["caption"] = value
            self._capture = None
        if self._context and self._context[-1][0] == tag:
            _context_tag, old_heading = self._context.pop()
            self.heading = old_heading

    def handle_data(self, data: str) -> None:
        if not self._skip and self._capture is not None:
            self._capture["text"].append(data)


def validate_wechat_bundle(bundle: dict[str, Any], output_dir: str | Path) -> None:
    """Fail closed on every source bundle key, figure/section type, asset and invariant."""
    required = {
        "extractor_version", "meta", "abstract", "figures", "sections",
        "deconstruction_statistics",
    }
    if not isinstance(bundle, dict) or set(bundle) != required:
        raise ValueError("WeChat bundle top-level keys differ from PDF extractor contract")
    if bundle.get("extractor_version") != EXTRACTOR_VERSION:
        raise ValueError("WeChat extractor_version must match 2.2.0")
    if not isinstance(bundle["meta"], dict) or not isinstance(bundle["abstract"], str):
        raise TypeError("WeChat meta and abstract must be dict and string")
    if not isinstance(bundle["figures"], list) or not isinstance(bundle["sections"], list):
        raise TypeError("WeChat figures and sections must be lists")

    root = Path(output_dir)
    figure_keys = {
        "fig_id", "label", "page_number", "local_path", "caption_bbox", "figure_bbox",
        "render_dpi", "full_caption", "subpanels_detected", "subpanel_clauses",
    }
    previous = 0
    for figure in bundle["figures"]:
        if not isinstance(figure, dict) or set(figure) != figure_keys:
            raise ValueError("A figure record differs from WeChat's exact field contract")
        fid = figure["fig_id"]
        if not isinstance(fid, int) or isinstance(fid, bool) or fid <= previous:
            raise ValueError("Figure IDs must be positive, unique, and in ascending order")
        previous = fid
        if figure["label"] != f"Fig. {fid}" or not isinstance(figure["full_caption"], str):
            raise ValueError(f"Figure {fid} has an invalid label or caption")
        caption_match = CAPTION_START_RE.match(figure["full_caption"])
        if len(figure["full_caption"]) < 35 or not caption_match:
            raise ValueError(f"Figure {fid} caption is not a standalone source-contract caption")
        if int(caption_match.group(2)) != fid:
            raise ValueError(f"Figure {fid} caption is paired with a different figure number")
        if figure["page_number"] != 0 or figure["render_dpi"] != 0:
            raise ValueError("HTML page_number and render_dpi must use the documented 0 sentinel")
        for key in ("caption_bbox", "figure_bbox"):
            value = figure[key]
            if not isinstance(value, list) or len(value) != 4 or not all(
                isinstance(number, (int, float)) and not isinstance(number, bool) for number in value
            ):
                raise TypeError(f"Figure {fid} {key} must be a four-number array")
        if not isinstance(figure["subpanels_detected"], list) or not all(
            isinstance(item, str) for item in figure["subpanels_detected"]
        ):
            raise TypeError(f"Figure {fid} subpanels_detected must be a string list")
        if not isinstance(figure["subpanel_clauses"], dict) or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in figure["subpanel_clauses"].items()
        ):
            raise TypeError(f"Figure {fid} subpanel_clauses must be a string mapping")
        local_path = Path(str(figure["local_path"]))
        if local_path.name != f"fig_{fid}_full_pdf.png":
            raise ValueError(f"Figure {fid} filename differs from WeChat's figure filename")
        if not local_path.is_absolute():
            local_path = root / local_path
        if not local_path.is_file():
            raise FileNotFoundError(f"Figure {fid} PNG asset is missing: {local_path}")

    section_keys = {"title", "paragraphs"}
    for section in bundle["sections"]:
        if not isinstance(section, dict) or set(section) != section_keys:
            raise ValueError("A section record differs from WeChat's exact section field contract")
        if not isinstance(section["title"], str) or not isinstance(section["paragraphs"], list):
            raise TypeError("WeChat section title/paragraphs must be string/list")
        if not all(isinstance(item, str) for item in section["paragraphs"]):
            raise TypeError("WeChat section paragraphs must contain strings")

    stats = bundle["deconstruction_statistics"]
    stat_keys = {
        "total_pages", "total_words_extracted", "total_figures_extracted",
        "all_subpanels_summary",
    }
    if not isinstance(stats, dict) or set(stats) != stat_keys:
        raise ValueError("WeChat deconstruction_statistics keys differ from source contract")
    if (
        isinstance(stats["total_pages"], bool) or stats["total_pages"] != 0
        or not isinstance(stats["total_words_extracted"], int)
        or isinstance(stats["total_words_extracted"], bool)
        or not isinstance(stats["total_figures_extracted"], int)
        or isinstance(stats["total_figures_extracted"], bool)
        or stats["total_figures_extracted"] != len(bundle["figures"])
        or not isinstance(stats["all_subpanels_summary"], dict)
    ):
        raise ValueError("Rendered HTML pagination or figure count statistics are inconsistent")
    summary = {figure["label"]: figure["subpanels_detected"] for figure in bundle["figures"]}
    if stats["all_subpanels_summary"] != summary:
        raise ValueError("WeChat all_subpanels_summary differs from figure inventory")


def export_wechat_bundle(
    html_path: str | Path,
    output_dir: str | Path,
    *,
    figures_dir: str | Path | None = None,
    doi: str = "",
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write figures/, full_text_extracted.md and full_paper_bundle.json."""
    source = Path(html_path).expanduser()
    if not source.is_file():
        raise FileNotFoundError(f"rendered article HTML not found: {source}")
    output = Path(output_dir).expanduser()
    output.mkdir(parents=True, exist_ok=True)
    images = Path(figures_dir).expanduser() if figures_dir else source.parent / "figures"
    target_figures = output / "figures"
    target_figures.mkdir(parents=True, exist_ok=True)
    for stale in target_figures.glob("*.png"):
        try:
            stale.unlink()
        except OSError:
            pass

    html = source.read_text(encoding="utf-8", errors="replace")
    parser = _RenderedHTMLParser(source.resolve().as_uri())
    parser.feed(html)
    parser.close()

    title = _meta_first(parser.meta, "citation_title", "dc.title", "og:title")
    if not title:
        title = next((text for kind, text, _heading in parser.blocks
                      if kind == "heading" and text and not _SECTION_RE.match(text)), "")
    if not title:
        title = next((text for kind, text, _heading in parser.blocks if kind == "title"), "")
    journal = _meta_first(parser.meta, "citation_journal_title", "prism.publicationname")
    year = _year(_meta_first(
        parser.meta, "citation_publication_date", "citation_date", "dc.date"
    ))
    authors = parser.meta.get("citation_author") or parser.meta.get("dc.creator") or []
    institutions = parser.meta.get("citation_author_institution") or []
    resolved_meta: dict[str, Any] = {
        "pdf_name": source.name,
        "doi": doi or _meta_first(parser.meta, "citation_doi", "dc.identifier") or "NOT_REPORTED",
        "title": title or "NOT_REPORTED",
        "journal": journal or "NOT_REPORTED",
        "publication_year": year,
        "year": year,
        "authors": [str(item) for item in authors],
        "institutions": [str(item) for item in institutions],
        "total_pages": 0,
        "source_format": "rendered_html",
        "pagination": "NOT_APPLICABLE",
        "figure_geometry_units": "CSS pixels",
        "render_dpi": 0,
    }
    if meta:
        resolved_meta.update(meta)

    sections: list[dict[str, Any]] = [{"title": "Title & Front Matter", "paragraphs": []}]
    current = sections[0]
    markdown_blocks: list[str] = []
    abstract_parts: list[str] = []
    for kind, text, heading in parser.blocks:
        if kind == "heading":
            markdown_blocks.append(text)
            if _SECTION_RE.match(text):
                current = {"title": text, "paragraphs": []}
                sections.append(current)
            else:
                current["paragraphs"].append(text)
            continue
        if kind == "paragraph":
            markdown_blocks.append(text)
            normalized = _SECTION_RE.match(heading.strip())
            heading_name = normalized.group(1).casefold() if normalized else heading.casefold()
            if heading_name == "abstract":
                abstract_parts.append(text)
            current["paragraphs"].append(text)

    figure_records: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for raw in parser.figures:
        caption = str(raw.get("caption") or "").strip()
        match = CAPTION_START_RE.match(caption)
        if not match or len(caption) < 35:
            continue
        fid = int(match.group(2))
        if fid <= 0 or fid in seen_ids:
            continue
        seen_ids.add(fid)
        expected = images / f"fig_{fid}_full_pdf.png"
        if not expected.is_file():
            raise FileNotFoundError(
                f"Figure {fid} has a source caption but no fig_{fid}_full_pdf.png asset"
            )
        destination = target_figures / expected.name
        if expected.resolve() != destination.resolve():
            shutil.copy2(expected, destination)
        panels, clauses = parse_subpanels_from_caption(caption)
        figure_records.append({
            "fig_id": fid,
            "label": f"Fig. {fid}",
            "page_number": 0,
            "local_path": str(destination.resolve()),
            "caption_bbox": _bbox(raw.get("caption_bbox")),
            "figure_bbox": _bbox(raw.get("figure_bbox")),
            "render_dpi": 0,
            "full_caption": caption,
            "subpanels_detected": panels,
            "subpanel_clauses": clauses,
        })
    figure_records.sort(key=lambda item: item["fig_id"])

    if parser.si_links:
        sections.append({
            "title": "Supplementary Information Links",
            "paragraphs": list(dict.fromkeys(parser.si_links)),
        })
        markdown_blocks.extend(parser.si_links)

    word_count = sum(len(block.split()) for block in markdown_blocks)
    resolved_meta["title"] = title or resolved_meta["title"]
    resolved_meta["total_words"] = word_count
    bundle = {
        "extractor_version": EXTRACTOR_VERSION,
        "meta": resolved_meta,
        "abstract": "\n".join(abstract_parts),
        "figures": figure_records,
        "sections": sections,
        "deconstruction_statistics": {
            "total_pages": 0,
            "total_words_extracted": word_count,
            "total_figures_extracted": len(figure_records),
            "all_subpanels_summary": {
                figure["label"]: figure["subpanels_detected"] for figure in figure_records
            },
        },
    }
    markdown = (
        f"# Full Text Deconstructed: {source.name}\n\n"
        f"> **Total Pages**: 0 | **Total Figures**: {len(figure_records)} | "
        f"**Total Words Extracted**: {word_count}\n\n"
        "## --- Rendered HTML (pagination not applicable) ---\n\n"
        + "\n\n".join(markdown_blocks) + "\n"
    )
    (output / "full_text_extracted.md").write_text(markdown, encoding="utf-8")
    (output / "full_paper_bundle.json").write_text(
        json.dumps(bundle, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    validate_wechat_bundle(bundle, output)
    return bundle

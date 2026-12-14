"""Publisher-aware full-text HTML parsing with clean DOM boundaries.

The parser intentionally uses the Python standard library so offline fixture tests do
not require a browser or a third-party DOM package.  Selectors cover the stable article
containers used by the major scholarly platforms; unknown publishers use an article/main
fallback with the same noise, caption and supplementary-link rules.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from html import escape, unescape
from html.parser import HTMLParser
from typing import Any, Iterable


_DOI_PUBLISHERS = (
    ("10.1039/", "rsc"), ("10.1021/", "acs"), ("10.1002/", "wiley"),
    ("10.1007/", "springer"), ("10.1038/", "nature"), ("10.1016/", "elsevier"),
    ("10.1126/", "science"), ("10.1073/", "pnas"), ("10.1063/", "aip"),
    ("10.1103/", "aps"), ("10.1093/", "oup"), ("10.1088/", "iop"),
    ("10.1080/", "tandf"), ("10.3390/", "mdpi"), ("10.3389/", "frontiers"),
    ("10.26599/", "sciopen"), ("10.2139/", "ssrn"), ("10.26434/", "chemrxiv"),
)

_HOST_PUBLISHERS = (
    ("pubs.acs.org", "acs"), ("pubs.rsc.org", "rsc"),
    ("sciencedirect.com", "elsevier"), ("onlinelibrary.wiley.com", "wiley"),
    ("nature.com", "nature"), ("link.springer.com", "springer"),
    ("pubs.aip.org", "aip"), ("academic.oup.com", "oup"),
    ("science.org", "science"), ("pnas.org", "pnas"),
    ("mdpi.com", "mdpi"), ("frontiersin.org", "frontiers"),
    ("iopscience.iop.org", "iop"), ("tandfonline.com", "tandf"),
    ("sciopen.com", "sciopen"),
)

CONTAINER_SELECTORS: dict[str, tuple[str, ...]] = {
    "acs": (".article_content", ".hlFld-Fulltext", ".NLM_sec_level_1", "article"),
    "rsc": ("#pnl--content", ".article__body", ".article-body", "article"),
    "elsevier": ("#body", "div.Body", ".Body", "section.section", 'section[id^="sec"]', "article"),
    "wiley": (
        "section.article-section__content", ".article-section__content",
        ".article-section__full", "#article__content", "article",
    ),
    "nature": (".c-article-body", 'div[data-test="article-body"]', "article"),
    "springer": (".c-article-body", 'div[data-test="article-body"]', "article"),
    "aip": (".article-body", ".widget-ArticleFulltext", ".chapter-para", "article"),
    "oup": (".article-body", ".widget-ArticleFulltext", ".chapter-para", "article"),
    "science": ("#bodymatter", 'section[role="doc-part"]', ".bodySection", "article"),
    "pnas": ("#bodymatter", 'section[role="doc-part"]', ".bodySection", "article"),
    "mdpi": (".html-body", "#html-article-body", ".art-body", ".html-article", ".article-content", "article"),
    "frontiers": (".JournalFullText", ".fulltext", ".article-body", "article"),
    "iop": (".article-text", ".article-body", ".article-content", "article"),
    "tandf": (".NLM_article-body", ".article-body", ".article-content", "article"),
    "sciopen": (".article-body", ".article-content", ".article__body", "article"),
    "aps": (".article-body", ".article-content", "article"),
    "ssrn": ("#abstract本文", ".article-body", "article"),
    "chemrxiv": (".article-body", ".article-content", "article"),
    "other": ("article", "main", '[role="main"]', "body"),
}

_NOISE_TAGS = {
    "script", "style", "noscript", "nav", "header", "footer", "aside", "form",
    "button", "svg", "iframe",
}
_NOISE_MARKERS = (
    "cookie", "consent", "metrics", "metric-panel", "citation-list", "citationlist",
    "references", "ref-list", "bibliography", "related", "recommend", "sidebar",
    "side-bar", "site-navigation", "navbar", "navigation", "page-header",
    "page-footer", "social-share", "share-tools", "advert", "ad-container",
    "article-tools", "purchase-panel", "access-panel", "login-panel", "breadcrumb",
    "breadcrumbs", "altmetric", "plumx", "usage-panel",
)
_PARAGRAPH_CLASSES = (
    "chapter-para", "nlm_para", "article-paragraph", "article__para",
    "paragraph", "para", "body-paragraph", "article-body-text",
    "html-p", "html-paragraph",
)
_HEADING_CLASSES = (
    "nlm_sec_title", "section-title", "sec-title", "article-section__title",
    "c-article-section__title", "chapter-title", "section_heading",
)
_CAPTION_CLASSES = ("caption", "nlm_caption", "img-tbl__caption", "figure-caption")
_SI_RE = re.compile(
    r"(?:supp(?:lement(?:ary)?)?|supporting[-_/]?information|"
    r"si[-_/]?(?:file|data|pdf)?|additional[-_/]file|extended[-_/]?data|"
    r"s\d{3,}\.(?:pdf|docx?|xlsx?|zip))",
    re.I,
)
_CAPTION_LABEL_RE = re.compile(
    r"^\s*((?:Figure|Fig\.?|Table|Scheme|Chart)\s*\d+[A-Za-z]?)"
    r"\s*[:.\-|–—]?\s*(.*)$",
    re.I,
)


@dataclass
class _Node:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    parent: "_Node | None" = None
    children: list["_Node | str"] = field(default_factory=list)

    def text(self) -> str:
        raw = " ".join(
            child.text() if isinstance(child, _Node) else child
            for child in self.children
        )
        return re.sub(r"\s+", " ", unescape(raw)).strip()

    def walk(self) -> Iterable["_Node"]:
        yield self
        for child in self.children:
            if isinstance(child, _Node):
                yield from child.walk()


class _TreeBuilder(HTMLParser):
    VOID = {
        "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
        "meta", "param", "source", "track", "wbr",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("__root__")
        self.stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _Node(
            tag.lower(),
            {str(key).lower(): str(value or "") for key, value in attrs},
            self.stack[-1],
        )
        self.stack[-1].children.append(node)
        if tag.lower() not in self.VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag.lower() not in self.VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        target = tag.lower()
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == target:
                del self.stack[index:]
                break

    def handle_data(self, data: str) -> None:
        if data:
            self.stack[-1].children.append(data)


def _marker(node: _Node) -> str:
    return " ".join((
        node.attrs.get("id", ""), node.attrs.get("class", ""),
        node.attrs.get("role", ""), node.attrs.get("aria-label", ""),
        node.attrs.get("data-testid", ""), node.attrs.get("data-test", ""),
    )).casefold()


def _is_noise(node: _Node) -> bool:
    if node.tag in _NOISE_TAGS:
        return True
    marker = _marker(node)
    return any(term in marker for term in _NOISE_MARKERS)


def _clean_tree(node: _Node) -> None:
    kept: list[_Node | str] = []
    for child in node.children:
        if isinstance(child, _Node):
            if _is_noise(child):
                continue
            _clean_tree(child)
        kept.append(child)
    node.children = kept


def _simple_selector_match(node: _Node, selector: str) -> bool:
    selector = selector.strip()
    if not selector:
        return False
    tag_match = re.match(r"^[A-Za-z][A-Za-z0-9:_-]*", selector)
    if tag_match and node.tag != tag_match.group(0).lower():
        return False
    ident = re.search(r"#([A-Za-z0-9_-]+)", selector)
    if ident and node.attrs.get("id") != ident.group(1):
        return False
    classes = re.findall(r"\.([A-Za-z0-9_-]+)", selector)
    node_classes = set(node.attrs.get("class", "").split())
    if any(name not in node_classes for name in classes):
        return False
    for name, operator, value in re.findall(
        r"\[\s*([A-Za-z0-9_:-]+)\s*(\^=|\$=|\*=|=)?\s*[\"']?([^\"'\]]*)[\"']?\s*\]",
        selector,
    ):
        actual = node.attrs.get(name.lower())
        if actual is None:
            return False
        if operator == "=" and actual != value:
            return False
        if operator == "^=" and not actual.startswith(value):
            return False
        if operator == "$=" and not actual.endswith(value):
            return False
        if operator == "*=" and value not in actual:
            return False
    return True


def _select(root: _Node, selector: str) -> list[_Node]:
    selectors = [part.strip() for part in selector.split(",") if part.strip()]
    return [
        node for node in root.walk()
        if node is not root and any(_simple_selector_match(node, part) for part in selectors)
    ]


def _common_ancestor(nodes: list[_Node]) -> _Node | None:
    if not nodes:
        return None
    ancestors: list[_Node] = []
    cursor: _Node | None = nodes[0]
    while cursor is not None:
        ancestors.append(cursor)
        cursor = cursor.parent
    for candidate in ancestors:
        if all(_is_descendant(node, candidate) for node in nodes):
            return candidate
    return None


def _is_descendant(node: _Node, ancestor: _Node) -> bool:
    cursor: _Node | None = node
    while cursor is not None:
        if cursor is ancestor:
            return True
        cursor = cursor.parent
    return False


def _cleaned_node_text(node: _Node) -> str:
    """Return text after ignoring navigation and other known non-article nodes."""
    if _is_noise(node):
        return ""
    parts: list[str] = []
    for child in node.children:
        if isinstance(child, _Node):
            value = _cleaned_node_text(child)
        else:
            value = child
        if value:
            parts.append(value)
    return re.sub(r"\s+", " ", " ".join(parts)).strip()


def _container_candidate(matches: list[_Node], root: _Node) -> tuple[_Node | None, int]:
    if len(matches) == 1:
        candidate = matches[0]
        return candidate, len(_cleaned_node_text(candidate))
    common = _common_ancestor(matches)
    if common is not None and common is not root:
        return common, len(_cleaned_node_text(common))
    return None, sum(len(_cleaned_node_text(match)) for match in matches)


def _choose_container(root: _Node, publisher: str) -> _Node:
    """Choose the fullest cleaned article container, ignoring short selector shells."""
    best_node: _Node | None = None
    best_matches: list[_Node] | None = None
    best_length = 0

    selectors = CONTAINER_SELECTORS.get(publisher, CONTAINER_SELECTORS["other"])
    for selector in selectors:
        matches = _select(root, selector)
        if not matches:
            continue
        candidate, text_length = _container_candidate(matches, root)
        if text_length < 500:
            continue
        if text_length > best_length:
            best_node = candidate
            best_matches = matches if candidate is None else None
            best_length = text_length

    if best_node is not None:
        return best_node
    if best_matches is not None:
        fragment = _Node("__fragment__")
        fragment.children = best_matches
        for match in best_matches:
            match.parent = fragment
        return fragment

    # Generic fallbacks are also measured after noise pruning, not by first match.
    for selector in CONTAINER_SELECTORS["other"]:
        matches = _select(root, selector)
        if not matches:
            continue
        candidate, text_length = _container_candidate(matches, root)
        if text_length < 500:
            continue
        if text_length > best_length:
            best_node = candidate
            best_matches = matches if candidate is None else None
            best_length = text_length

    if best_node is not None:
        return best_node
    if best_matches is not None:
        fragment = _Node("__fragment__")
        fragment.children = best_matches
        for match in best_matches:
            match.parent = fragment
        return fragment
    return root


def _host_publisher(root: _Node) -> str | None:
    for node in root.walk():
        if node.tag == "link" and node.attrs.get("rel", "").casefold() == "canonical":
            candidate = node.attrs.get("href", "").casefold()
        elif node.tag == "meta" and node.attrs.get("property", "").casefold() in (
            "og:url", "al:ios:url",
        ):
            candidate = node.attrs.get("content", "").casefold()
        else:
            continue
        host = re.sub(r"^https?://", "", candidate).split("/", 1)[0].split(":", 1)[0]
        for domain, publisher in _HOST_PUBLISHERS:
            if host == domain or host.endswith("." + domain):
                return publisher
    return None


def identify_html_publisher(doi: str, root: _Node | None = None) -> str:
    """Identify a publisher from canonical host first, then a DOI-prefix registry."""
    if root is not None:
        by_host = _host_publisher(root)
        if by_host:
            return by_host
    clean = str(doi or "").strip().lower()
    clean = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", clean)
    clean = re.sub(r"^doi\s*:\s*", "", clean)
    for prefix, publisher in _DOI_PUBLISHERS:
        if clean.startswith(prefix):
            return publisher
    return "other"


def _heading_level(node: _Node) -> int | None:
    match = re.fullmatch(r"h([1-6])", node.tag)
    if match:
        return int(match.group(1))
    marker = _marker(node)
    if any(token in marker for token in _HEADING_CLASSES):
        return 2
    return None


def _is_paragraph(node: _Node) -> bool:
    if node.tag == "p":
        return True
    marker = _marker(node)
    return any(token in marker for token in _PARAGRAPH_CLASSES)


def _paragraph_records(container: _Node, title: str) -> list[tuple[str, str]]:
    grouped: dict[str, list[str]] = {}
    heading_stack: list[tuple[int, str]] = []

    def visit(node: _Node) -> None:
        if _is_noise(node):
            return
        if node.tag in {"figure", "table", "table-wrap"}:
            return
        level = _heading_level(node)
        if level is not None:
            heading = node.text()
            if heading:
                if node.tag == "h1" and title and heading.casefold() == title.casefold():
                    return
                while heading_stack and heading_stack[-1][0] >= level:
                    heading_stack.pop()
                heading_stack.append((level, heading))
            return
        if _is_paragraph(node):
            paragraph = node.text()
            if len(paragraph) >= 2:
                heading = " > ".join(item[1] for item in heading_stack) or "Unclassified"
                grouped.setdefault(heading, []).append(paragraph)
            return
        for child in node.children:
            if isinstance(child, _Node):
                visit(child)

    visit(container)
    return [(heading, "\n".join(paragraphs)) for heading, paragraphs in grouped.items()]


def _caption_nodes(container: _Node) -> list[_Node]:
    result: list[_Node] = []
    seen: set[int] = set()
    for node in container.walk():
        if node.tag in {"figure", "fig", "table-wrap", "table"} or any(
            token in _marker(node) for token in ("article_figure", "image_table", "article-section__figure")
        ):
            for candidate in node.walk():
                marker = _marker(candidate)
                if candidate.tag in {"figcaption", "caption"} or any(
                    token in marker for token in _CAPTION_CLASSES
                ):
                    if id(candidate) not in seen:
                        result.append(candidate)
                        seen.add(id(candidate))
    for node in container.walk():
        marker = _marker(node)
        if any(token in marker for token in _CAPTION_CLASSES):
            if id(node) not in seen:
                result.append(node)
                seen.add(id(node))
    return result


def _figure_table_records(container: _Node) -> list[tuple[str, str, str]]:
    records: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    figure_number = 0
    table_number = 0
    for caption_node in _caption_nodes(container):
        text = caption_node.text()
        if not text or text.casefold() in seen:
            continue
        seen.add(text.casefold())
        match = _CAPTION_LABEL_RE.match(text)
        if match:
            label = match.group(1)
            body = match.group(2).strip() or text
        else:
            parent = caption_node.parent
            marker = _marker(parent) if parent else ""
            is_table = bool(parent and parent.tag in {"table", "table-wrap"}) or "table" in marker
            if is_table:
                table_number += 1
                label = f"Table {table_number}"
            else:
                figure_number += 1
                label = f"Figure {figure_number}"
            body = text
        kind = "table" if label.casefold().startswith("table") else "figure"
        records.append((kind, label, body))
    return records


def _supplementary_links(root: _Node) -> list[str]:
    links: list[str] = []
    for node in root.walk():
        if node.tag != "a":
            continue
        href = node.attrs.get("href", "").strip()
        label = node.text()
        if href and _SI_RE.search(href + " " + label):
            if href not in links:
                links.append(href)
    return links


def _safe_fragment(value: str) -> str:
    value = value.strip()
    if re.search(r"<(?:p|div|section|article|h[1-6]|figure|table)\b", value, re.I):
        return value
    return f"<p>{escape(unescape(value))}</p>"


def _json_to_html(node: Any) -> str:
    """Convert HTML-bearing fields and Elsevier's nested $$ / _ node schema to HTML."""
    if isinstance(node, str):
        return _safe_fragment(node) if len(node.strip()) >= 2 else ""
    if isinstance(node, list):
        return "".join(_json_to_html(item) for item in node)
    if not isinstance(node, dict):
        return ""

    chunks: list[str] = []
    node_name = str(node.get("#name", node.get("name", ""))).casefold()
    normalized_name = re.sub(r"[^a-z0-9]+", "-", node_name).strip("-")

    heading = next(
        (
            node.get(key) for key in ("title", "heading", "sectionTitle", "section_title")
            if isinstance(node.get(key), str) and node.get(key).strip()
        ),
        None,
    )
    if heading:
        chunks.append(f"<h2>{escape(str(heading))}</h2>")

    caption = next(
        (
            node.get(key) for key in ("caption", "figureCaption", "tableCaption")
            if isinstance(node.get(key), str) and node.get(key).strip()
        ),
        None,
    )
    if caption:
        chunks.append(f"<figure><figcaption>{escape(str(caption))}</figcaption></figure>")

    scalar_text = node.get("_")
    if isinstance(scalar_text, str) and scalar_text.strip():
        if any(token in normalized_name for token in ("title", "heading")):
            chunks.append(f"<h2>{escape(scalar_text.strip())}</h2>")
        elif "caption" in normalized_name:
            chunks.append(
                f"<figure><figcaption>{escape(scalar_text.strip())}</figcaption></figure>"
            )
        elif normalized_name in {"figure", "fig"}:
            chunks.append(
                f"<figure><figcaption>{escape(scalar_text.strip())}</figcaption></figure>"
            )
        else:
            chunks.append(_safe_fragment(scalar_text))

    for key in (
        "html", "bodyHtml", "body_html", "articleBody", "article_body",
        "fullText", "full_text", "contentHtml", "content_html",
    ):
        value = node.get(key)
        if isinstance(value, str) and len(value.strip()) >= 100:
            chunks.append(_safe_fragment(value))

    # ScienceDirect's API serializer stores mixed child nodes under "$$".
    # Plain text on each node is stored in "_"; recurse in source order.
    child_keys = {
        "$$", "paragraphs", "paragraph", "text", "sections", "section",
        "body", "content", "blocks", "items", "article", "articleData",
        "article_data", "data", "payload", "state",
    }
    html_keys = {
        "html", "bodyHtml", "body_html", "articleBody", "article_body",
        "fullText", "full_text", "contentHtml", "content_html",
    }
    for key, value in node.items():
        if key in {"#", "$", "_", "name", "#name"} or key in html_keys:
            continue
        if key in child_keys and value is not None:
            chunks.append(_json_to_html(value))
    return "".join(chunks)


def _embedded_json_fragments(root: _Node) -> list[str]:
    """Extract article-bearing application/json and PRELOADED_STATE payloads."""
    fragments: list[str] = []
    for node in root.walk():
        if node.tag != "script":
            continue
        script_type = node.attrs.get("type", "").casefold()
        script_id = node.attrs.get("id", "").casefold()
        payload = "".join(
            child for child in node.children if isinstance(child, str)
        ).strip()
        if not payload:
            continue

        data: Any = None
        if "json" in script_type or script_id in {
            "article-data", "articledata", "article-json", "articlejson",
        }:
            try:
                data = json.loads(payload)
            except (TypeError, ValueError, json.JSONDecodeError):
                data = None

        if data is None and "__PRELOADED_STATE__" in payload:
            assignment = re.search(
                r"(?:window\\s*\\.\\s*)?__PRELOADED_STATE__\\s*=",
                payload,
            )
            if assignment:
                raw = payload[assignment.end():].lstrip()
                try:
                    data, _consumed = json.JSONDecoder().raw_decode(raw)
                except (TypeError, ValueError, json.JSONDecodeError):
                    data = None
        if data is None:
            continue

        structured = _json_to_html(data)
        visible_chars = len(re.sub(r"<[^>]+>", " ", unescape(structured)))
        if visible_chars >= 200:
            fragments.append(structured)
            continue

        # Some publisher wrappers place the actual articleBody one level deeper
        # under a provider-specific state object. Preserve only substantive leaves.
        def visit(value: Any, key: str = "") -> None:
            normalized = re.sub(r"[^a-z0-9_]", "", key.casefold())
            if isinstance(value, str):
                if normalized in {
                    "articlebody", "article_body", "bodyhtml", "body_html",
                    "fulltext", "full_text", "contenthtml", "content_html",
                    "originaltext", "original_text",
                } and len(value.strip()) >= 250:
                    fragments.append(_safe_fragment(value))
                return
            if isinstance(value, dict):
                for child_key, child_value in value.items():
                    visit(child_value, str(child_key))
            elif isinstance(value, list):
                for child in value:
                    visit(child, key)

        visit(data)
    return list(dict.fromkeys(fragment for fragment in fragments if fragment.strip()))


def _embedded_json_fragments(root: _Node) -> list[str]:
    wanted_html_keys = {
        "articlebody", "article_body", "bodyhtml", "body_html",
        "fulltext", "full_text", "contenthtml", "content_html",
        "originaltext", "original_text",
    }
    fragments: list[str] = []
    for node in root.walk():
        if node.tag != "script":
            continue
        script_type = node.attrs.get("type", "").casefold()
        script_id = node.attrs.get("id", "").casefold()
        payload = "".join(child for child in node.children if isinstance(child, str)).strip()
        if not payload:
            continue

        data: Any = None
        is_preloaded_state = "__PRELOADED_STATE__" in payload
        if "json" in script_type or script_id in (
            "article-data", "articledata", "article-json", "articlejson",
        ):
            try:
                data = json.loads(payload)
            except (TypeError, ValueError, json.JSONDecodeError):
                data = None
        elif is_preloaded_state:
            # ScienceDirect often embeds its hydrated article state in a JavaScript
            # assignment rather than an application/json script element.
            assignment = re.search(
                r"(?:window\s*\.\s*)?__PRELOADED_STATE__\s*=\s*", payload
            )
            if assignment:
                raw = payload[assignment.end():].lstrip()
                try:
                    data, _consumed = json.JSONDecoder().raw_decode(raw)
                except (TypeError, ValueError, json.JSONDecodeError):
                    data = None
        if data is None:
            continue

        def visit(value: Any, key: str = "") -> None:
            normalized = re.sub(r"[^a-z0-9_]", "", key.casefold())
            if isinstance(value, str):
                if normalized in wanted_html_keys and len(value.strip()) >= 250:
                    fragments.append(_safe_fragment(value))
                return
            if isinstance(value, dict):
                for child_key, child_value in value.items():
                    child_name = str(child_key)
                    child_norm = re.sub(r"[^a-z0-9_]", "", child_name.casefold())
                    if child_norm in wanted_html_keys and isinstance(child_value, str):
                        if len(child_value.strip()) >= 250:
                            fragments.append(_safe_fragment(child_value))
                    elif child_norm in {
                        "body", "sections", "section", "articlebody", "content",
                        "article", "articledata", "fulltext",
                    }:
                        structured = _json_to_html(child_value)
                        if len(re.sub(r"<[^>]+>", " ", structured)) >= 200:
                            fragments.append(structured)
                    visit(child_value, child_name)
            elif isinstance(value, list):
                for child in value:
                    visit(child, key)

        visit(data)
    return list(dict.fromkeys(fragment for fragment in fragments if fragment.strip()))


@dataclass
class PublisherExtraction:
    publisher: str
    title: str
    sections: list[tuple[str, str]]
    figures_tables: list[tuple[str, str, str]]
    si_links: list[str]

    @property
    def text_chars(self) -> int:
        return sum(len(text) for _heading, text in self.sections)

    @property
    def word_count(self) -> int:
        return sum(len(text.split()) for _heading, text in self.sections)


def parse_publisher_html(
    html: str,
    doi: str = "",
    *,
    minimum_text_chars: int = 450,
) -> PublisherExtraction | None:
    """Parse article content with a publisher-specific container and a generic fallback.

    Returns None for an empty/short extraction so callers can use their legacy parser.
    """
    if not html or not str(html).strip():
        return None
    builder = _TreeBuilder()
    try:
        builder.feed(str(html))
        builder.close()
    except Exception:
        return None
    root = builder.root
    publisher = identify_html_publisher(doi, root)
    # Capture structured content before noise pruning removes script elements.
    embedded_fragments = _embedded_json_fragments(root)
    container = _choose_container(root, publisher)
    _clean_tree(container)

    # Elsevier frequently places the full text in a script application/json payload.
    # The same controlled fallback is useful when another publisher ships a short shell.
    embedded_supplementary_links: list[str] = []
    if publisher == "elsevier" or len(container.text()) < minimum_text_chars:
        for fragment in embedded_fragments:
            embedded = _TreeBuilder()
            try:
                embedded.feed(fragment)
                embedded.close()
            except Exception:
                continue
            _clean_tree(embedded.root)
            source = _choose_container(embedded.root, "other")
            if source.text():
                container.children.extend(source.children)
                embedded_supplementary_links.extend(_supplementary_links(embedded.root))

    title = ""
    for node in container.walk():
        if node.tag == "h1" and node.text():
            title = node.text()
            break
    if not title:
        for node in root.walk():
            if node.tag == "meta" and node.attrs.get("property", "").casefold() in (
                "og:title", "twitter:title",
            ):
                title = node.attrs.get("content", "").strip()
                if title:
                    break
            if node.tag == "title" and node.text() and not title:
                title = node.text()

    sections = _paragraph_records(container, title)
    figures = _figure_table_records(container)
    links = list(dict.fromkeys(
        _supplementary_links(root) + embedded_supplementary_links
    ))
    result = PublisherExtraction(
        publisher=publisher,
        title=title,
        sections=sections,
        figures_tables=figures,
        si_links=links,
    )
    if result.text_chars < minimum_text_chars or not result.sections:
        # If a publisher container is missing, try the broad article/main boundary once.
        generic = _choose_container(root, "other")
        if generic is not container:
            _clean_tree(generic)
            generic_sections = _paragraph_records(generic, title)
            generic_result = PublisherExtraction(
                publisher=publisher, title=title, sections=generic_sections,
                figures_tables=_figure_table_records(generic),
                si_links=_supplementary_links(root),
            )
            if generic_result.text_chars > result.text_chars:
                result = generic_result
    if result.text_chars < minimum_text_chars or not result.sections:
        return None
    return result

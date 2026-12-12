"""Rendered publisher full-text and figure harvester using an existing Edge CDP session.

The browser is user-owned: this module never starts or terminates Edge, does not read
cookie values, creates only temporary pages in existing contexts, and detaches only
the Playwright client after the harvest.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin

CAPTION_START_RE = re.compile(
    r"^\s*((?:Figure|FIGURE|Fig\.?|FIG\.?|Scheme|SCHEME)\s+(\d+))"
    r"\s*(?:[|｜:：.]|\s+[A-Z(（])"
)
FIGURE_SELECTOR = "figure, .figure, .fig, .NLM_fig, [data-component='figure'], .article-figure, [class*='figure-container']"

_LAZY_IMAGE_SCRIPT = r"""
() => {
  for (const img of Array.from(document.images)) {
    const lazy = img.getAttribute('data-src') || img.getAttribute('data-original')
      || img.getAttribute('data-lazy-src') || img.getAttribute('data-zoom-image');
    if (lazy && (!img.getAttribute('src') || /placeholder|spacer|1x1/i.test(img.getAttribute('src')))) {
      img.setAttribute('src', lazy);
    }
    const srcset = img.getAttribute('data-srcset');
    if (srcset && !img.getAttribute('srcset')) img.setAttribute('srcset', srcset);
    img.loading = 'eager';
  }
  for (const node of document.querySelectorAll('[loading="lazy"]')) node.loading = 'eager';
  window.scrollTo(0, document.body ? document.body.scrollHeight : 0);
  window.scrollTo(0, 0);
  return document.images.length;
}
"""
_FIGURE_INFO_SCRIPT = r"""
(el) => {
  const cap = el.querySelector('figcaption, .figure__caption, .figure-caption, [class*="caption"]');
  const img = el.querySelector('img');
  const rect = (node) => {
    if (!node) return [0, 0, 0, 0];
    const r = node.getBoundingClientRect();
    return [r.left + window.scrollX, r.top + window.scrollY,
            r.right + window.scrollX, r.bottom + window.scrollY];
  };
  return {
    caption: cap ? (cap.innerText || cap.textContent || '').replace(/\s+/g, ' ').trim() : '',
    image_url: img ? (img.currentSrc || img.src || img.getAttribute('data-src') || '') : '',
    figure_bbox: rect(el),
    caption_bbox: rect(cap)
  };
}
"""
_MARK_FIGURE_SCRIPT = r"""
(el, data) => {
  el.setAttribute('data-fp-figure-id', String(data.fig_id));
  el.setAttribute('data-fp-caption-bbox', JSON.stringify(data.caption_bbox));
  el.setAttribute('data-fp-figure-bbox', JSON.stringify(data.figure_bbox));
  if (data.filename) el.setAttribute('data-fp-image-file', data.filename);
}
"""


@dataclass
class CDPReadResult:
    success: bool = False
    html_path: str | None = None
    figures_dir: str | None = None
    figure_files: dict[int, str] = field(default_factory=dict)
    si_urls: list[str] = field(default_factory=list)
    error_code: str | None = None


class _SILinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key.lower(): str(value or "") for key, value in attrs}
        tag = tag.lower()
        candidates = []
        if tag == "a":
            candidates.extend((values.get("href", ""), values.get("data-href", "")))
        elif tag == "meta":
            candidates.append(values.get("content", ""))
        elif tag == "link":
            candidates.append(values.get("href", ""))
        for raw in candidates:
            href = str(raw or "").strip()
            if href and re.search(r"suppinfo|supporting|supplement|si(?:\.|%2e)pdf", href, re.I):
                if href not in self.links:
                    self.links.append(href)


class EdgeCDPArticleReader:
    """Attach to an already-running Edge CDP endpoint; never launch or kill Edge."""

    def __init__(
        self,
        endpoint: str | None = None,
        *,
        timeout_ms: int = 45000,
        settle_ms: int = 900,
        connector: Callable[[], tuple[Any, Any]] | None = None,
    ) -> None:
        self.endpoint = endpoint or os.getenv(
            "FIND_PROBLEM_EDGE_CDP_ENDPOINT", "http://127.0.0.1:9222"
        )
        self.timeout_ms = int(timeout_ms)
        self.settle_ms = max(0, int(settle_ms))
        self.connector = connector

    def _attach(self) -> tuple[Any, Any]:
        if self.connector is not None:
            return self.connector()
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError(
                'Playwright is required; install find-problem[browser]'
            ) from exc
        playwright = sync_playwright().start()
        try:
            browser = playwright.chromium.connect_over_cdp(
                self.endpoint, timeout=self.timeout_ms
            )
            return playwright, browser
        except Exception:
            playwright.stop()
            raise

    @staticmethod
    def _is_valid(html: str, validator: Callable[[str], bool] | None) -> bool:
        if validator is None:
            from .fetcher import is_valid_article_html
            validator = is_valid_article_html
        try:
            return bool(validator(html))
        except Exception:
            return False

    @staticmethod
    def _response_body(response: Any) -> bytes:
        body = response.body() if callable(getattr(response, "body", None)) else getattr(
            response, "content", b""
        )
        return bytes(body or b"")

    @staticmethod
    def _write_png(body: bytes, destination: Path) -> bool:
        if body.startswith(b"\x89PNG\r\n\x1a\n"):
            destination.write_bytes(body)
            return True
        try:
            from io import BytesIO
            from PIL import Image
            with Image.open(BytesIO(body)) as image:
                image.convert("RGB").save(destination, format="PNG")
            return destination.is_file() and destination.stat().st_size > 0
        except Exception:
            return False

    def _save_figure(
        self, context: Any, page: Any, locator: Any, image_url: str, destination: Path
    ) -> bool:
        if image_url and not image_url.startswith("data:"):
            try:
                response = context.request.get(
                    urljoin(str(getattr(page, "url", "") or ""), image_url),
                    timeout=self.timeout_ms,
                )
                status = int(getattr(response, "status", getattr(response, "status_code", 0)) or 0)
                headers = getattr(response, "headers", {}) or {}
                content_type = str(
                    headers.get("content-type", headers.get("Content-Type", ""))
                ).lower()
                body = self._response_body(response)
                if status == 200 and content_type.startswith("image/") and self._write_png(
                    body, destination
                ):
                    return True
            except Exception:
                pass
        try:
            locator.screenshot(
                path=str(destination), animations="disabled", timeout=self.timeout_ms
            )
            return destination.is_file() and destination.stat().st_size > 0
        except Exception:
            return False

    def read_article(
        self,
        doi: str,
        candidate_urls: list[str],
        *,
        html_path: str | Path,
        figures_dir: str | Path,
        save_figures: bool = True,
        validator: Callable[[str], bool] | None = None,
    ) -> CDPReadResult:
        """Save validated rendered HTML, figure PNGs and SI link hrefs without PDF requests."""
        del doi  # DOI is not used in browser diagnostics or logs.
        output_html = Path(html_path).expanduser()
        output_figures = Path(figures_dir).expanduser()
        output_html.parent.mkdir(parents=True, exist_ok=True)
        if save_figures:
            output_figures.mkdir(parents=True, exist_ok=True)
            for stale in output_figures.glob("*.png"):
                try:
                    stale.unlink()
                except OSError:
                    pass

        playwright = browser = None
        owned_pages: list[Any] = []
        last_error = "CDP_UNAVAILABLE"
        try:
            playwright, browser = self._attach()
            contexts = list(getattr(browser, "contexts", []) or [])
            if not contexts:
                return CDPReadResult(error_code="CDP_HAS_NO_EXISTING_CONTEXT")

            for context in contexts:
                try:
                    page = context.new_page()
                except Exception:
                    continue
                owned_pages.append(page)
                for url in candidate_urls:
                    try:
                        page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
                        try:
                            page.wait_for_selector(
                                "article, main, [itemprop='articleBody']",
                                timeout=min(self.timeout_ms, 12000),
                            )
                        except Exception:
                            pass
                        try:
                            page.evaluate(_LAZY_IMAGE_SCRIPT)
                        except Exception:
                            pass
                        if self.settle_ms:
                            page.wait_for_timeout(self.settle_ms)
                        try:
                            page.wait_for_function(
                                "() => Array.from(document.images).every(i => i.complete || !i.src)",
                                timeout=min(self.timeout_ms, 6000),
                            )
                        except Exception:
                            pass
                        if self.settle_ms:
                            page.wait_for_timeout(self.settle_ms)

                        html = page.content()
                        if not self._is_valid(html, validator):
                            last_error = "RENDERED_LOGIN_PAYWALL_OR_INCOMPLETE"
                            continue

                        figure_files: dict[int, str] = {}
                        figures = page.locator(FIGURE_SELECTOR)
                        try:
                            count = min(int(figures.count()), 300)
                        except Exception:
                            count = 0
                        for index in range(count):
                            locator = figures.nth(index)
                            try:
                                info = locator.evaluate(_FIGURE_INFO_SCRIPT) or {}
                            except Exception:
                                continue
                            caption = re.sub(r"\s+", " ", str(info.get("caption") or "")).strip()
                            match = CAPTION_START_RE.match(caption)
                            if not match or len(caption) < 35:
                                continue
                            fig_id = int(match.group(2))
                            if fig_id <= 0 or fig_id in figure_files:
                                continue
                            filename = f"fig_{fig_id}_full_pdf.png"
                            destination = output_figures / filename
                            saved = False
                            if save_figures:
                                saved = self._save_figure(
                                    context, page, locator, str(info.get("image_url") or ""),
                                    destination,
                                )
                                if not saved:
                                    continue
                                figure_files[fig_id] = str(destination.resolve())
                            try:
                                locator.evaluate(_MARK_FIGURE_SCRIPT, {
                                    "fig_id": fig_id,
                                    "caption_bbox": info.get("caption_bbox") or [0, 0, 0, 0],
                                    "figure_bbox": info.get("figure_bbox") or [0, 0, 0, 0],
                                    "filename": filename if saved else "",
                                })
                            except Exception:
                                pass

                        rendered_html = page.content()
                        if not self._is_valid(rendered_html, validator):
                            last_error = "RENDERED_PAGE_FAILED_FINAL_VALIDATION"
                            continue
                        output_html.write_text(rendered_html, encoding="utf-8")
                        parser = _SILinkParser()
                        parser.feed(rendered_html)
                        effective_url = str(getattr(page, "url", "") or url)
                        links = list(dict.fromkeys(urljoin(effective_url, item) for item in parser.links))
                        return CDPReadResult(
                            success=True,
                            html_path=str(output_html.resolve()),
                            figures_dir=str(output_figures.resolve()) if save_figures else None,
                            figure_files=figure_files,
                            si_urls=links,
                        )
                    except Exception as exc:
                        last_error = f"CDP_NAVIGATION_{type(exc).__name__.upper()}"
                        continue
            return CDPReadResult(error_code=last_error)
        except Exception as exc:
            return CDPReadResult(error_code=f"CDP_ATTACH_{type(exc).__name__.upper()}")
        finally:
            for page in owned_pages:
                try:
                    page.close()
                except Exception:
                    pass
            # Do not call browser.close(): Edge and its session belong to the user.
            if playwright is not None:
                try:
                    playwright.stop()
                except Exception:
                    pass

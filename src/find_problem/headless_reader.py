"""Isolated Playwright article renderer; never connects to a user's browser."""
from __future__ import annotations

import json
import re
from html import unescape
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit


_EDGE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "Chrome/159.0.0.0 Safari/537.36 Edg/159.0.4402.55"
)
_INIT_SCRIPT = "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
_BLOCKED_RESOURCE_TYPES = {"image", "font", "media"}
_AD_HOST_MARKERS = (
    "doubleclick.net", "googlesyndication.com", "googletagmanager.com",
    "google-analytics.com", "adservice.", "/ads/", "/advertisement/",
)


class HeadlessHTMLReader:
    """Render publisher pages in a fresh, non-persistent context with headless forced on."""

    def __init__(self, *, navigation_timeout_ms: int = 20_000) -> None:
        self.navigation_timeout_ms = min(20_000, max(1_000, int(navigation_timeout_ms)))
        self.last_diagnostics: list[dict[str, Any]] = []

    @staticmethod
    def _cookies_from_vpn_json(vpn_session: Any | None) -> list[dict[str, Any]]:
        """Read only the explicitly configured cookie export; never log cookie values."""
        path = getattr(vpn_session, "cookie_file", None)
        if path is None:
            return []
        try:
            payload = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError):
            return []
        if not isinstance(payload, list):
            return []

        default_domain = str(getattr(vpn_session, "default_domain", "libywn.ucas.ac.cn"))
        cookies: list[dict[str, Any]] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            name, value = item.get("name"), item.get("value")
            domain = str(item.get("domain") or default_domain).strip()
            if (
                not isinstance(name, str) or not name
                or not isinstance(value, str)
                or not (domain == "ucas.ac.cn" or domain.endswith(".ucas.ac.cn"))
            ):
                continue
            cookie: dict[str, Any] = {
                "name": name,
                "value": value,
                "domain": domain,
                "path": str(item.get("path") or "/"),
                "secure": bool(item.get("secure", False)),
                "httpOnly": bool(item.get("httpOnly", item.get("http_only", False))),
            }
            expires = item.get("expires", item.get("expirationDate"))
            try:
                expires_number = float(expires)
                if expires_number > 0:
                    cookie["expires"] = expires_number
            except (TypeError, ValueError):
                pass
            same_site = item.get("sameSite")
            if same_site in {"Strict", "Lax", "None"}:
                cookie["sameSite"] = same_site
            cookies.append(cookie)
        return cookies

    @staticmethod
    def _is_cloudflare_challenge(html: str) -> bool:
        lowered = (html or "").casefold()
        return "just a moment" in lowered or "cf-browser-verification" in lowered

    @staticmethod
    def _is_paywall(html: str) -> bool:
        lowered = (html or "").casefold()
        return any(marker in lowered for marker in (
            "purchase this article", "rent this article", "subscribe to read",
            "institutional access required", "access through your institution",
            "available to subscribers only", "sign in to access this content",
            "you do not have access to this article",
        ))

    def _record(
        self,
        *,
        url: str | None,
        http_status: int | None,
        page_title: str | None,
        failure_code: str | None,
        extracted_word_estimate: int | None = None,
        error: BaseException | None = None,
        stage: str = "page",
    ) -> None:
        safe_url = None
        if url:
            try:
                parts = urlsplit(url)
                safe_url = f"{parts.scheme}://{parts.netloc}{parts.path}"
            except ValueError:
                safe_url = None
        item: dict[str, Any] = {
            "url": safe_url,
            "http_status": http_status,
            "page_title": page_title,
            "failure_code": failure_code,
            "extracted_word_estimate": extracted_word_estimate,
            "stage": stage,
        }
        if error is not None:
            item["error_type"] = type(error).__name__
        self.last_diagnostics.append(item)

    @staticmethod
    def _estimate_extracted_words(html: str) -> int:
        """Estimate words after publisher-aware article/noise cleanup; never log page text."""
        try:
            from .publisher_parsers import parse_publisher_html

            lowered = (html or "").casefold()
            if "__preloaded_state__" in lowered or re.search(
                r"<script\b[^>]*\btype\b[^>]*application/json",
                html or "",
                flags=re.I,
            ):
                doi = "10.1016/probe"
            elif any(marker in lowered for marker in (
                "article-section__content", "article-section__full", "article__content",
            )):
                doi = "10.1002/probe"
            else:
                doi = ""
            parsed = parse_publisher_html(
                html or "", doi=doi, minimum_text_chars=0,
            )
            if parsed is not None:
                return int(parsed.word_count)
        except Exception:
            pass

        cleaned = re.sub(
            r"<(script|style|noscript|nav|header|footer|aside|dialog|menu)\b[^>]*>.*?</\1\s*>",
            " ",
            html or "",
            flags=re.I | re.S,
        )
        plain = unescape(re.sub(r"<[^>]+>", " ", cleaned))
        return len(re.sub(r"\s+", " ", plain).split())

    @staticmethod
    def _route_unneeded_resources(route: Any) -> None:
        request = getattr(route, "request", None)
        resource_type = str(getattr(request, "resource_type", "") or "").casefold()
        url = str(getattr(request, "url", "") or "").casefold()
        if resource_type in _BLOCKED_RESOURCE_TYPES or any(marker in url for marker in _AD_HOST_MARKERS):
            route.abort()
        else:
            route.continue_()

    def read_article(
        self,
        candidate_urls: Iterable[str],
        *,
        vpn_session: Any | None = None,
        timeout: float | None = None,
    ) -> tuple[str | None, str | None]:
        """Return validated rendered HTML and final URL, or (None, None) on failure.

        Each call launches a fresh browser in headless mode. It never uses CDP, the
        user's Edge process, a persistent profile, or a visible browser window.
        """
        self.last_diagnostics = []
        unique_urls = list(dict.fromkeys(
            str(url).strip()
            for url in candidate_urls
            if isinstance(url, str) and url.strip().startswith(("http://", "https://"))
        ))
        # Put authenticated UCAS proxy routes ahead of public routes, preserving order.
        urls = sorted(
            unique_urls,
            key=lambda url: (
                0 if (urlsplit(url).hostname or "").casefold().endswith("ucas.ac.cn") else 1
            ),
        )
        if not urls:
            return None, None
        try:
            from playwright.sync_api import sync_playwright
        except (ImportError, OSError) as exc:
            self._record(
                url=None, http_status=None, page_title=None,
                failure_code="PLAYWRIGHT_LAUNCH_FAILED", error=exc, stage="import",
            )
            return None, None

        timeout_ms = self.navigation_timeout_ms
        if timeout is not None:
            try:
                timeout_ms = min(timeout_ms, max(1_000, int(float(timeout) * 1000)))
            except (TypeError, ValueError):
                pass
        timeout_ms = min(timeout_ms, 20_000)
        cookies = self._cookies_from_vpn_json(vpn_session)

        try:
            with sync_playwright() as playwright:
                browser = None
                launch_args = {
                    "headless": True,
                    "args": ["--disable-blink-features=AutomationControlled"],
                }
                try:
                    browser = playwright.chromium.launch(channel="msedge", **launch_args)
                except Exception as edge_error:
                    self._record(
                        url=None, http_status=None, page_title=None,
                        failure_code="PLAYWRIGHT_LAUNCH_FAILED",
                        error=edge_error, stage="msedge_fallback",
                    )
                    try:
                        browser = playwright.chromium.launch(**launch_args)
                    except Exception as chromium_error:
                        self._record(
                            url=None, http_status=None, page_title=None,
                            failure_code="PLAYWRIGHT_LAUNCH_FAILED",
                            error=chromium_error, stage="chromium_launch",
                        )
                        return None, None

                try:
                    context = browser.new_context(
                        user_agent=_EDGE_USER_AGENT,
                        viewport={"width": 1440, "height": 900},
                        locale="en-US",
                    )
                    try:
                        context.add_init_script(_INIT_SCRIPT)
                        context.route("**/*", self._route_unneeded_resources)
                        if cookies:
                            context.add_cookies(cookies)
                        for url in urls[:6]:
                            page = context.new_page()
                            status: int | None = None
                            title: str | None = None
                            failure_code: str | None = None
                            extracted_word_estimate: int | None = None
                            try:
                                page.set_default_navigation_timeout(timeout_ms)
                                response = page.goto(
                                    url, wait_until="domcontentloaded",
                                    timeout=min(timeout_ms, 20_000),
                                )
                                raw_status = getattr(response, "status", None)
                                status = int(raw_status) if raw_status is not None else None
                                try:
                                    title = str(page.title() or "")
                                except Exception:
                                    title = None

                                html = page.content()
                                extracted_word_estimate = self._estimate_extracted_words(html)
                                if self._is_cloudflare_challenge(html) or (
                                    title and self._is_cloudflare_challenge(title)
                                ):
                                    # Detect challenge shells before spending the general DOM budget.
                                    try:
                                        page.wait_for_function(
                                            """() => {
                                                const text = (document.title || '') + ' ' +
                                                    (document.documentElement?.innerHTML || '');
                                                return !/Just a moment|cf-browser-verification/i.test(text);
                                            }""",
                                            timeout=6_000,
                                        )
                                    except Exception:
                                        pass
                                    html = page.content()
                                    extracted_word_estimate = self._estimate_extracted_words(html)
                                    try:
                                        title = str(page.title() or title or "")
                                    except Exception:
                                        pass
                                    if self._is_cloudflare_challenge(html) or (
                                        title and self._is_cloudflare_challenge(title)
                                    ):
                                        self._record(
                                            url=url, http_status=status, page_title=title,
                                            failure_code="CLOUDFLARE_CHALLENGE",
                                            extracted_word_estimate=extracted_word_estimate,
                                        )
                                        continue

                                try:
                                    page.wait_for_function(
                                        """() => {
                                            const root = document.querySelector(
                                                'article, [itemprop="articleBody"], main, #body, .Body, section.section, .article-section__content, section.article-section__full'
                                            );
                                            return !!root && (root.innerText || '').trim().length > 1200;
                                        }""",
                                        timeout=min(timeout_ms, 20_000),
                                    )
                                except Exception:
                                    # Some publishers expose article text through custom DOM nodes.
                                    pass
                                # One bounded mid-page scroll triggers lazy hydration for
                                # Wiley and ScienceDirect section bodies without long polling.
                                try:
                                    page.evaluate(
                                        "window.scrollTo(0, document.body.scrollHeight / 2)"
                                    )
                                    page.wait_for_timeout(800)
                                except Exception:
                                    pass
                                html = page.content()
                                extracted_word_estimate = self._estimate_extracted_words(html)

                                if status == 403:
                                    failure_code = "HTTP_403"
                                elif status is not None and status >= 400:
                                    failure_code = "VALIDATION_FAILED"
                                else:
                                    from .fetcher import is_valid_article_html
                                    if is_valid_article_html(html):
                                        self._record(
                                            url=url, http_status=status, page_title=title,
                                            failure_code=None,
                                            extracted_word_estimate=extracted_word_estimate,
                                        )
                                        return html, str(getattr(page, "url", "") or url)
                                    failure_code = (
                                        "PAYWALL" if self._is_paywall(html)
                                        else "VALIDATION_FAILED"
                                    )
                                self._record(
                                    url=url, http_status=status, page_title=title,
                                    failure_code=failure_code,
                                    extracted_word_estimate=extracted_word_estimate,
                                )
                            except Exception as exc:
                                message = str(exc).casefold()
                                failure_code = (
                                    "TIMEOUT" if "timeout" in message or "timed out" in message
                                    else "VALIDATION_FAILED"
                                )
                                try:
                                    if title is None:
                                        title = str(page.title() or "")
                                except Exception:
                                    pass
                                self._record(
                                    url=url, http_status=status, page_title=title,
                                    failure_code=failure_code,
                                    extracted_word_estimate=extracted_word_estimate,
                                    error=exc,
                                )
                            finally:
                                try:
                                    page.close()
                                except Exception:
                                    pass
                    finally:
                        try:
                            context.close()
                        except Exception:
                            pass
                finally:
                    try:
                        browser.close()
                    except Exception:
                        pass
        except Exception as exc:
            self._record(
                url=None, http_status=None, page_title=None,
                failure_code="PLAYWRIGHT_LAUNCH_FAILED", error=exc, stage="browser_context",
            )
        return None, None

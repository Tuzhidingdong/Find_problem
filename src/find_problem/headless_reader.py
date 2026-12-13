"""Isolated Playwright article renderer; never connects to a user's browser."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable


class HeadlessHTMLReader:
    """Render publisher pages in a fresh context with headless mode forced on."""

    def __init__(self, *, navigation_timeout_ms: int = 35_000) -> None:
        self.navigation_timeout_ms = max(1_000, int(navigation_timeout_ms))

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

    def read_article(
        self,
        candidate_urls: Iterable[str],
        *,
        vpn_session: Any | None = None,
        timeout: float | None = None,
    ) -> tuple[str | None, str | None]:
        """Return validated rendered HTML and final URL, or (None, None) on failure.

        Playwright is a lazy optional dependency. Each call launches a new Chromium
        browser with headless=True and a non-persistent context; it never uses CDP,
        the user's Edge process, or a persistent browser profile.
        """
        urls = list(dict.fromkeys(
            str(url).strip()
            for url in candidate_urls
            if isinstance(url, str) and url.strip().startswith(("http://", "https://"))
        ))
        if not urls:
            return None, None
        try:
            from playwright.sync_api import sync_playwright
        except (ImportError, OSError):
            return None, None

        timeout_ms = self.navigation_timeout_ms
        if timeout is not None:
            try:
                timeout_ms = max(1_000, int(float(timeout) * 1000))
            except (TypeError, ValueError):
                pass
        cookies = self._cookies_from_vpn_json(vpn_session)

        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    context = browser.new_context()
                    try:
                        if cookies:
                            context.add_cookies(cookies)
                        for url in urls[:30]:
                            page = context.new_page()
                            try:
                                page.set_default_navigation_timeout(timeout_ms)
                                page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                                try:
                                    page.wait_for_function(
                                        """() => {
                                            const root = document.querySelector(
                                                'article, [itemprop="articleBody"], main'
                                            );
                                            return !!root && (root.innerText || '').trim().length > 700;
                                        }""",
                                        timeout=min(timeout_ms, 12_000),
                                    )
                                except Exception:
                                    # Bespoke publishers may not expose standard article DOM.
                                    pass
                                try:
                                    page.wait_for_load_state("networkidle", timeout=2_500)
                                except Exception:
                                    pass
                                html = page.content()
                                from .fetcher import is_valid_article_html

                                if is_valid_article_html(html):
                                    return html, str(getattr(page, "url", "") or url)
                            except Exception:
                                continue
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
        except Exception:
            # Missing browser binaries, blocked launches, and rendering timeouts are optional.
            return None, None
        return None, None

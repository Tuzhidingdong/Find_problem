from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

from find_problem.headless_reader import HeadlessHTMLReader


def _rendered_article() -> str:
    paragraph = (
        "The rendered article details the experimental procedure, measured results, "
        "uncertainty analysis, and comparison with previous scientific studies. "
    )
    sections = "".join(
        f"<section><h2>{heading}</h2><p>{paragraph * 6}</p></section>"
        for heading in ("Introduction", "Methods", "Results", "Discussion")
    )
    return "<html><body><article><h1>Rendered article</h1>" + sections + "</article></body></html>"


def test_reader_forces_headless_context_and_injects_webvpn_cookie_json(tmp_path, monkeypatch):
    cookie_file = tmp_path / "webvpn-cookies.json"
    cookie_file.write_text(json.dumps([
        {
            "name": "WEBVPN_SESSION", "value": "private-fixture-value",
            "domain": ".ucas.ac.cn", "path": "/", "secure": True,
        },
        {"name": "unrelated", "value": "ignored", "domain": "example.org"},
    ]), encoding="utf-8")
    observed = {"launch": None, "cookies": None, "url": None, "closed": []}
    article = _rendered_article()

    class FakePage:
        url = "https://libywn.ucas.ac.cn/https/verified/article"

        def set_default_navigation_timeout(self, _timeout):
            pass

        def goto(self, url, **kwargs):
            observed["url"] = (url, kwargs)

        def wait_for_function(self, *_args, **_kwargs):
            pass

        def wait_for_load_state(self, *_args, **_kwargs):
            pass

        def content(self):
            return article

        def close(self):
            observed["closed"].append("page")

    class FakeContext:
        def add_cookies(self, cookies):
            observed["cookies"] = cookies

        def new_page(self):
            return FakePage()

        def close(self):
            observed["closed"].append("context")

    class FakeBrowser:
        def new_context(self):
            return FakeContext()

        def close(self):
            observed["closed"].append("browser")

    class FakeChromium:
        def launch(self, **kwargs):
            observed["launch"] = kwargs
            return FakeBrowser()

    class FakePlaywright:
        chromium = FakeChromium()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    api = types.ModuleType("playwright.sync_api")
    api.sync_playwright = lambda: FakePlaywright()
    package = types.ModuleType("playwright")
    package.__path__ = []
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", api)

    reader = HeadlessHTMLReader()
    html, url = reader.read_article(
        ["https://libywn.ucas.ac.cn/https/verified/article"],
        vpn_session=SimpleNamespace(
            cookie_file=cookie_file, default_domain="libywn.ucas.ac.cn",
        ),
        timeout=5,
    )

    assert observed["launch"] == {"headless": True}
    assert len(observed["cookies"]) == 1
    assert observed["cookies"][0]["name"] == "WEBVPN_SESSION"
    assert observed["cookies"][0]["value"] == "private-fixture-value"
    assert observed["url"][1]["wait_until"] == "domcontentloaded"
    assert html == article
    assert url.endswith("/article")
    assert observed["closed"] == ["page", "context", "browser"]


def test_reader_gracefully_degrades_when_playwright_is_not_installed(monkeypatch):
    original_import = __import__

    def import_without_playwright(name, *args, **kwargs):
        if name == "playwright.sync_api":
            raise ImportError("Playwright optional dependency missing")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", import_without_playwright)
    assert HeadlessHTMLReader().read_article(["https://publisher.example/article"]) == (None, None)

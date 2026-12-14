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
        f"<section><h2>{heading}</h2><p>{paragraph * 12}</p></section>"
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
    observed = {
        "launch": None, "context": None, "init_script": None, "route": None,
        "cookies": None, "url": None, "closed": [],
    }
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

        def evaluate(self, expression):
            observed["scroll"] = expression

        def wait_for_timeout(self, delay):
            observed["post_scroll_wait"] = delay

        def title(self):
            return "Publisher Article"

        def content(self):
            return article

        def close(self):
            observed["closed"].append("page")

    class FakeContext:
        def add_init_script(self, script):
            observed["init_script"] = script

        def route(self, pattern, handler):
            observed["route"] = pattern

        def add_cookies(self, cookies):
            observed["cookies"] = cookies

        def new_page(self):
            return FakePage()

        def close(self):
            observed["closed"].append("context")

    class FakeBrowser:
        def new_context(self, **kwargs):
            observed["context"] = kwargs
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

    assert observed["launch"] == {
        "channel": "msedge", "headless": True,
        "args": ["--disable-blink-features=AutomationControlled"],
    }
    assert observed["context"]["viewport"] == {"width": 1440, "height": 900}
    assert observed["context"]["locale"] == "en-US"
    assert "Edg/" in observed["context"]["user_agent"]
    assert "navigator, 'webdriver'" in observed["init_script"]
    assert observed["route"] == "**/*"
    assert len(observed["cookies"]) == 1
    assert observed["cookies"][0]["name"] == "WEBVPN_SESSION"
    assert observed["cookies"][0]["value"] == "private-fixture-value"
    assert observed["url"][1]["wait_until"] == "domcontentloaded"
    assert observed["scroll"] == "window.scrollTo(0, document.body.scrollHeight / 2)"
    assert observed["post_scroll_wait"] == 800
    assert reader.last_diagnostics[0]["extracted_word_estimate"] >= 600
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
    reader = HeadlessHTMLReader()
    assert reader.read_article(["https://publisher.example/article"]) == (None, None)
    assert reader.last_diagnostics[-1]["failure_code"] == "PLAYWRIGHT_LAUNCH_FAILED"



def test_reader_records_cloudflare_challenge_and_never_opens_a_visible_window(monkeypatch):
    challenge = (
        "<html><head><title>Just a moment...</title></head><body>"
        "cf-browser-verification</body></html>"
    )
    observed = {"launches": [], "waits": []}

    class FakeRoute:
        def abort(self):
            pass

        def continue_(self):
            pass

    class FakePage:
        url = "https://publisher.example/article"

        def set_default_navigation_timeout(self, timeout):
            observed["timeout"] = timeout

        def goto(self, _url, **kwargs):
            observed["goto"] = kwargs
            return SimpleNamespace(status=403)

        def title(self):
            return "Just a moment..."

        def wait_for_function(self, _expression, **kwargs):
            observed["waits"].append(kwargs.get("timeout"))
            raise TimeoutError("challenge remains")

        def content(self):
            return challenge

        def close(self):
            pass

    class FakeContext:
        def add_init_script(self, _script):
            pass

        def route(self, _pattern, _handler):
            pass

        def new_page(self):
            return FakePage()

        def close(self):
            pass

    class FakeBrowser:
        def new_context(self, **_kwargs):
            return FakeContext()

        def close(self):
            pass

    class FakeChromium:
        def launch(self, **kwargs):
            observed["launches"].append(kwargs)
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
    assert reader.read_article(["https://publisher.example/article"]) == (None, None)
    assert observed["launches"][0]["headless"] is True
    assert observed["launches"][0]["channel"] == "msedge"
    assert observed["goto"]["timeout"] == 20_000
    assert observed["waits"] == [6_000]
    assert reader.last_diagnostics[-1]["failure_code"] == "CLOUDFLARE_CHALLENGE"
    assert reader.last_diagnostics[-1]["http_status"] == 403

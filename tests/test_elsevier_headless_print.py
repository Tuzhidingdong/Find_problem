from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from find_problem.fetcher import LiteratureFetcher, VpnQuotaLedger


class FakeCookie:
    def __init__(self, name: str, value: str) -> None:
        self.name = name
        self.value = value
        self.domain = "libywn.ucas.ac.cn"
        self.path = "/"
        self.secure = True


class FakePage:
    def __init__(self, output: bytes) -> None:
        self.output = output
        self.goto_calls: list[str] = []

    def goto(self, url: str, **kwargs: Any) -> None:
        self.goto_calls.append(url)

    def wait_for_timeout(self, ms: int) -> None:
        return None

    def evaluate(self, expr: str, *args: Any) -> Any:
        if "scrollHeight" in expr:
            return 2400
        return None

    def pdf(self, **kwargs: Any) -> bytes:
        return self.output


class FakeContext:
    def __init__(self, output: bytes) -> None:
        self.injected_cookies: list[dict[str, Any]] = []
        self.page = FakePage(output)
        self.init_scripts: list[str] = []

    def add_init_script(self, script: str) -> None:
        self.init_scripts.append(script)

    def add_cookies(self, cookies: list[dict[str, Any]]) -> None:
        self.injected_cookies.extend(cookies)

    def new_page(self) -> FakePage:
        return self.page


class FakeBrowser:
    def __init__(self, output: bytes) -> None:
        self.context = FakeContext(output)
        self.closed = False

    def new_context(self, **kwargs: Any) -> FakeContext:
        return self.context

    def close(self) -> None:
        self.closed = True


class FakePlaywright:
    def __init__(self, browser: FakeBrowser, record: dict[str, Any]) -> None:
        self.browser = browser
        self.record = record
        self.chromium = SimpleNamespace(launch=self.launch)

    def launch(self, **kwargs: Any) -> FakeBrowser:
        self.record.update(kwargs)
        assert kwargs.get("headless") is True, "visible browser launch is forbidden"
        return self.browser

    def __enter__(self) -> "FakePlaywright":
        return self

    def __exit__(self, *args: Any) -> None:
        return None


def _config(tmp_path: Path) -> dict[str, Any]:
    return {
        "vpn": {"daily_limit": 10, "quota_file": str(tmp_path / "quota.json")},
        "retrieval": {
            "enable_headless_print_pdf": True,
            "domain_min_interval_seconds": 0,
            "domain_jitter_seconds": 0,
            "headless_settle_ms": 1,
            "headless_scroll_step_px": 1200,
        },
    }


def test_headless_print_enforces_headless_injects_cookies_and_uses_zero_quota(tmp_path: Path):
    pdf_body = b"%PDF-1.7\n" + (b"offline Elsevier headless print test " * 4000)
    record: dict[str, Any] = {}
    browser = FakeBrowser(pdf_body)
    pw = FakePlaywright(browser, record)
    fake_vpn = SimpleNamespace(
        session=SimpleNamespace(cookies=[FakeCookie("wras_session", "secret-value")]),
        ensure_authenticated=lambda: True,
    )
    fetcher = LiteratureFetcher(config=_config(tmp_path), vpn_session=fake_vpn)
    fetcher.proxy_bases["elsevier"] = "https://libywn.ucas.ac.cn/https/TOKEN/"
    result, si_links = fetcher._elsevier_headless_print_pdf(
        "10.1016/j.ijggc.2012.10.001",
        landing_url="https://libywn.ucas.ac.cn/https/TOKEN/science/article/pii/S1750583612002344",
        playwright_factory=lambda: pw,
        min_pdf_bytes=50_000,
    )
    assert record["headless"] is True
    assert "connect_over_cdp" not in record
    assert browser.context.injected_cookies[0]["name"] == "wras_session"
    assert browser.closed is True
    assert result == pdf_body and result.startswith(b"%PDF-")
    assert si_links == []
    assert VpnQuotaLedger(str(tmp_path / "quota.json"), 10).remaining() == 10


def test_headless_print_injects_requests_cookiejar_cookies(tmp_path: Path):
    pdf_body = b"%PDF-1.7\n" + (b"requests cookiejar headless print " * 4000)
    record: dict[str, Any] = {}
    browser = FakeBrowser(pdf_body)
    pw = FakePlaywright(browser, record)
    jar = SimpleNamespace(_cookies={
        ".libywn.ucas.ac.cn": {
            "/": {"wras_session": SimpleNamespace(value="secret", path="/", secure=True)}
        }
    })
    fake_vpn = SimpleNamespace(session=SimpleNamespace(cookies=jar), ensure_authenticated=lambda: True)
    fetcher = LiteratureFetcher(config=_config(tmp_path), vpn_session=fake_vpn)
    result, _ = fetcher._elsevier_headless_print_pdf(
        "10.1016/j.ijggc.2012.10.001",
        landing_url="https://example.org/article",
        playwright_factory=lambda: pw,
        min_pdf_bytes=50_000,
    )
    assert result == pdf_body
    assert browser.context.injected_cookies[0]["name"] == "wras_session"
    assert browser.context.injected_cookies[0]["domain"] == ".libywn.ucas.ac.cn"


def test_headless_print_injects_curl_cffi_cookie_jar(tmp_path: Path):
    pdf_body = b"%PDF-1.7\n" + (b"curl_cffi cookiejar headless print " * 4000)
    record: dict[str, Any] = {}
    browser = FakeBrowser(pdf_body)
    pw = FakePlaywright(browser, record)
    cookie = SimpleNamespace(name="wras_cas_proxy_sid", value="secret",
                             domain="libywn.ucas.ac.cn", path="/", secure=False)
    fake_vpn = SimpleNamespace(
        session=SimpleNamespace(cookies=SimpleNamespace(jar=[cookie])),
        ensure_authenticated=lambda: True,
    )
    fetcher = LiteratureFetcher(config=_config(tmp_path), vpn_session=fake_vpn)
    result, _ = fetcher._elsevier_headless_print_pdf(
        "10.1016/j.ijggc.2012.10.001",
        landing_url="https://example.org/article",
        playwright_factory=lambda: pw,
        min_pdf_bytes=50_000,
    )
    assert result == pdf_body
    assert browser.context.injected_cookies[0]["name"] == "wras_cas_proxy_sid"


def test_headless_print_rejects_unverified_short_output(tmp_path: Path):
    record: dict[str, Any] = {}
    browser = FakeBrowser(b"<html>login</html>")
    pw = FakePlaywright(browser, record)
    fetcher = LiteratureFetcher(
        config=_config(tmp_path),
        vpn_session=SimpleNamespace(session=None, ensure_authenticated=lambda: False),
    )
    result, _ = fetcher._elsevier_headless_print_pdf(
        "10.1016/j.ijggc.2012.10.001",
        landing_url="https://example.org/article",
        playwright_factory=lambda: pw,
        min_pdf_bytes=50_000,
    )
    assert result is None
    assert VpnQuotaLedger(str(tmp_path / "quota.json"), 10).remaining() == 10

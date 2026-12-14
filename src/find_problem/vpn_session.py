"""UCAS WebVPN session loading and fail-closed authentication health checks.

Cookie values are never logged. Session locations are supplied by config or environment;
this module never attempts to extract tokens from browser process memory.
"""
from __future__ import annotations

import http.cookiejar
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping


DEFAULT_HEALTH_URL = "https://libywn.ucas.ac.cn/api/authentication/getCurrentUser"
LOGIN_URL_MARKERS = ("/login", "sep.ucas.ac.cn", "authserver", "wengine-auth")


class _UrllibResponse:
    def __init__(self, response: Any, body: bytes, status: int, url: str, headers: Any):
        self.content = body
        self.status_code = status
        self.url = url
        self.headers = headers
        self.text = body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.text)


class _CookieSetter:
    def __init__(self, jar: http.cookiejar.CookieJar):
        self.jar = jar

    def set(self, name: str, value: str, domain: str = "", path: str = "/") -> None:
        cookie = http.cookiejar.Cookie(
            version=0, name=name, value=value, port=None, port_specified=False,
            domain=domain or "libywn.ucas.ac.cn", domain_specified=True,
            domain_initial_dot=(domain or "").startswith("."), path=path or "/",
            path_specified=True, secure=False, expires=None, discard=True,
            comment=None, comment_url=None, rest={}, rfc2109=False,
        )
        self.jar.set_cookie(cookie)


class _UrllibSession:
    """Small requests-like adapter used when the optional requests package is absent."""
    def __init__(self) -> None:
        self.headers: dict[str, str] = dict(DESKTOP_BROWSER_HEADERS)
        self.jar = http.cookiejar.CookieJar()
        self.cookies = _CookieSetter(self.jar)
        self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def get(self, url: str, params: Mapping[str, Any] | None = None,
            timeout: float = 20, allow_redirects: bool = True,
            headers: Mapping[str, str] | None = None, **_: Any) -> _UrllibResponse:
        del allow_redirects  # urllib follows standard HTTP redirects by default.
        if params:
            query = urllib.parse.urlencode(params, doseq=True)
            url = url + ("&" if "?" in url else "?") + query
        request_headers = {**self.headers, **dict(headers or {})}
        request = urllib.request.Request(url, headers=request_headers, method="GET")
        try:
            response = self._opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            response = exc
        body = response.read()
        return _UrllibResponse(response, body, int(response.status), response.geturl(), response.headers)


DESKTOP_BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "Chrome/159.0.0.0 Safari/537.36 Edg/159.0.4402.55"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7",
    "Cache-Control": "max-age=0",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Sec-CH-UA": '"Microsoft Edge";v="159", "Chromium";v="159", "Not_A Brand";v="24"',
    "Sec-CH-UA-Mobile": "?0",
    "Sec-CH-UA-Platform": '"Windows"',
}


def _apply_browser_headers(session: Any) -> Any:
    headers = getattr(session, "headers", None)
    if headers is not None and hasattr(headers, "update"):
        headers.update(DESKTOP_BROWSER_HEADERS)
    return session


def create_http_session() -> Any:
    """Prefer curl_cffi's Edge TLS impersonation, then requests/stdlib fallbacks."""
    try:
        from curl_cffi import requests as curl_requests  # type: ignore
    except ImportError:
        curl_requests = None

    if curl_requests is not None:
        for impersonate in ("edge", "chrome"):
            try:
                return _apply_browser_headers(
                    curl_requests.Session(impersonate=impersonate)
                )
            except TypeError:
                # Older releases and test doubles may not accept impersonate=.
                try:
                    return _apply_browser_headers(curl_requests.Session())
                except Exception:
                    break
            except Exception:
                continue

    try:
        import requests  # type: ignore
    except ImportError:
        return _apply_browser_headers(_UrllibSession())
    try:
        session = requests.Session()
    except TypeError:
        # Preserve compatibility with lightweight mocked Session factories.
        session = requests.Session()
    return _apply_browser_headers(session)



def create_api_session() -> Any:
    """Create a clean standard requests session for scholarly metadata APIs.

    This deliberately avoids curl_cffi impersonation and all browser-navigation headers.
    """
    try:
        import requests  # type: ignore
    except ImportError as exc:
        raise RuntimeError("The requests package is required for scholarly API access") from exc

    session = requests.Session()
    session.headers.update({
        "Accept": "application/json, application/xml;q=0.9, */*;q=0.8",
        "User-Agent": "Find_problem/0.1",
    })
    return session

def _response_text(response: Any) -> str:
    value = getattr(response, "text", "")
    if value:
        return str(value)
    content = getattr(response, "content", b"") or b""
    return content[:4096].decode("utf-8", errors="replace")


def is_webvpn_login_response(response: Any) -> bool:
    """Detect SEP/WebVPN login redirects and HTTP 401 without exposing response secrets."""
    status = int(getattr(response, "status_code", 0) or 0)
    if status == 401:
        return True
    final_url = str(getattr(response, "url", "") or "").lower()
    if any(marker in final_url for marker in LOGIN_URL_MARKERS):
        return True
    headers = getattr(response, "headers", {}) or {}
    content_type = str(headers.get("Content-Type", headers.get("content-type", ""))).lower()
    body = (getattr(response, "content", b"") or b"")
    is_html = "text/html" in content_type or body.lstrip().startswith((b"<", b"<!DOCTYPE"))
    if not is_html:
        return False
    snippet = _response_text(response)[:4096].lower()
    has_ucas = any(token in snippet for token in (
        "libywn.ucas.ac.cn", "sep.ucas.ac.cn", "统一身份认证", "wengine-auth"
    ))
    has_login = any(token in snippet for token in (
        "login", "log in", "登录", "password", "密码", "统一身份认证"
    ))
    return has_ucas and has_login


def _resolve_path(value: str | os.PathLike[str] | None) -> Path | None:
    if value is None or not str(value).strip():
        return None
    return Path(os.path.expandvars(os.path.expanduser(str(value).strip()))).resolve()


class VpnSession:
    """Own one reusable UCAS WebVPN HTTP session and its observable auth state."""

    def __init__(
        self,
        config: Mapping[str, Any] | None = None,
        *,
        session: Any | None = None,
        session_factory: Any = create_http_session,
    ) -> None:
        cfg = dict(config or {})
        cookie_value = (
            cfg.get("cookie_file") or os.getenv("FIND_PROBLEM_WEBVPN_COOKIE_FILE")
            or os.getenv("UCAS_WEBVPN_COOKIE_FILE")
        )
        heartbeat_value = (
            cfg.get("heartbeat_status_file") or os.getenv("FIND_PROBLEM_VPN_HEARTBEAT_STATUS")
        )
        self.cookie_file = _resolve_path(cookie_value)
        self.heartbeat_status_file = _resolve_path(heartbeat_value)
        self.health_url = str(cfg.get("health_url") or DEFAULT_HEALTH_URL)
        self.timeout = float(cfg.get("timeout_seconds", 12))
        self.heartbeat_max_age = int(cfg.get("heartbeat_max_age_seconds", 360))
        self.default_domain = str(cfg.get("default_domain") or "libywn.ucas.ac.cn")
        self.session = session
        self._session_factory = session_factory
        self.auth_state = "UNKNOWN"
        self.last_error: str | None = None
        self.cookie_count = 0

    def _ensure_http_session(self) -> Any:
        if self.session is None:
            self.session = self._session_factory()
            _apply_browser_headers(self.session)
        return self.session

    def load_cookies(self) -> int:
        """Load cookies from an explicitly configured JSON export; return count, never values."""
        self.cookie_count = 0
        if self.cookie_file is None or not self.cookie_file.is_file():
            return 0
        try:
            data = json.loads(self.cookie_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.last_error = "cookie_file_unreadable_or_invalid_json"
            return 0
        if not isinstance(data, list):
            self.last_error = "cookie_file_must_contain_a_list"
            return 0
        session = self._ensure_http_session()
        count = 0
        allowed = {"libywn.ucas.ac.cn", ".ucas.ac.cn", "ucas.ac.cn", "sep.ucas.ac.cn", ".sep.ucas.ac.cn"}
        for item in data:
            if not isinstance(item, dict):
                continue
            name, value = item.get("name"), item.get("value")
            domain = str(item.get("domain") or self.default_domain)
            if not isinstance(name, str) or not name or not isinstance(value, str):
                continue
            if domain not in allowed and not domain.endswith(".ucas.ac.cn"):
                continue
            try:
                session.cookies.set(name, value, domain=domain, path=str(item.get("path") or "/"))
                count += 1
            except (AttributeError, TypeError):
                self.last_error = "session_cookie_adapter_unsupported"
                self.cookie_count = 0
                return 0
        self.cookie_count = count
        return count

    def _fresh_heartbeat(self) -> bool:
        path = self.heartbeat_status_file
        if path is None or not path.is_file() or self.cookie_file is None or self.cookie_count < 1:
            return False
        try:
            status = json.loads(path.read_text(encoding="utf-8"))
            checked = datetime.fromisoformat(str(status.get("checked_at", "")))
            if checked.tzinfo is None:
                checked = checked.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - checked.astimezone(timezone.utc)).total_seconds()
            heartbeat_cookie = _resolve_path(status.get("cookie_file"))
            return (
                status.get("state") == "HEALTHY"
                and -5 <= age <= self.heartbeat_max_age
                and heartbeat_cookie == self.cookie_file
            )
        except (OSError, ValueError, TypeError, AttributeError):
            return False

    def check_health(self, *, force: bool = False) -> str:
        """Return HEALTHY, AUTH_EXPIRED, or ACCESS_FAILED."""
        self._ensure_http_session()
        if not force and self._fresh_heartbeat():
            self.auth_state = "HEALTHY"
            return self.auth_state
        try:
            response = self.session.get(self.health_url, timeout=self.timeout)
            if is_webvpn_login_response(response) or int(response.status_code) in (401, 403):
                self.auth_state = "AUTH_EXPIRED"
                self.last_error = f"authentication_http_{response.status_code}"
                return self.auth_state
            if int(response.status_code) != 200:
                self.auth_state = "ACCESS_FAILED"
                self.last_error = f"health_http_{response.status_code}"
                return self.auth_state
            try:
                payload = response.json()
            except (ValueError, TypeError, AttributeError):
                payload = None
            if isinstance(payload, dict) and payload.get("success") is True:
                self.auth_state = "HEALTHY"
                self.last_error = None
            else:
                self.auth_state = "AUTH_EXPIRED"
                self.last_error = "getCurrentUser_did_not_confirm_session"
        except Exception as exc:
            self.auth_state = "ACCESS_FAILED"
            self.last_error = type(exc).__name__
        return self.auth_state

    def ensure_authenticated(self) -> bool:
        """Load configured cookies once and verify the authenticated account session."""
        self._ensure_http_session()
        if self.cookie_file is not None:
            self.load_cookies()
        return self.check_health() == "HEALTHY"

    @staticmethod
    def is_login_response(response: Any) -> bool:
        return is_webvpn_login_response(response)

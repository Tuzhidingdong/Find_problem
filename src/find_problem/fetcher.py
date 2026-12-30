"""Fail-closed article acquisition with isolated headless HTML and gated PDF paths."""
from __future__ import annotations

import io
import base64
import json
import os
import random
import re
import tarfile
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import escape, unescape
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import quote, unquote, urljoin, urlsplit

from .headless_reader import HeadlessHTMLReader
from .schemas import (
    ACCESS_FAILED, FetchResult, MainFetchStatus, NOT_REPORTED, PaperRecord, SIFetchStatus,
)
from .vpn_session import VpnSession, create_http_session, is_webvpn_login_response


# UCAS WebVPN routes observed in WeChat_bat at 21681d9. Sites without a known route
# can be supplied through config["proxy_bases"]; no credentials or session tokens live here.
PROXY_BASES: dict[str, str] = {
    "wiley": "https://libywn.ucas.ac.cn/https/1zsTpcgDJLC57k8nN3cxywfG3Lwpq5LXO1UlfxSN4V8j2OUtj/",
    "springer": "https://libywn.ucas.ac.cn/https/MdnCKzbQ0Kxk5MN5YjlOLBmvxfRNhhm3oqfqP9m/",
    "acs": "https://libywn.ucas.ac.cn/https/1DE1aiIvZhEDsnInFdAHrkTopHITkcB4k/",
    "elsevier": "https://libywn.ucas.ac.cn/https/7myu6CroLAXMrp7uaqvXiuvMGPPiXePJGjDIfkvYgquQRq/",
    "rsc": "https://libywn.ucas.ac.cn/http/1DE1aiIwAFgOEEMKH7ntgyvONzR19UVjM/",
    "nature": "https://libywn.ucas.ac.cn/http/LyRoD5tceSU1UXfry7ZJl4Y21glk5jkpNSa/",
    "science": "https://libywn.ucas.ac.cn/https/1f1MR9JarYNZkTHVRd6lbfWYYKPgukOMss5zASNyT/",
    "aip": "", "aps": "", "oup": "", "iop": "", "tandf": "",
    "pnas": "", "sciopen": "", "ssrn": "",
    "mdpi": "", "frontiers": "", "chemrxiv": "",
}
DOI_PUBLISHERS = (
    ("10.1039/", "rsc"), ("10.1021/", "acs"), ("10.1002/", "wiley"),
    ("10.1007/", "springer"), ("10.1038/", "nature"), ("10.1016/", "elsevier"),
    ("10.1126/", "science"), ("10.1073/", "pnas"),
    ("10.1063/", "aip"), ("10.1103/", "aps"), ("10.1093/", "oup"),
    ("10.1088/", "iop"), ("10.1080/", "tandf"), ("10.3390/", "mdpi"),
    ("10.3389/", "frontiers"), ("10.26599/", "sciopen"),
    ("10.2139/", "ssrn"), ("10.26434/", "chemrxiv"),
)


def normalize_doi(doi: str) -> str:
    value = str(doi or "").strip()
    value = re.sub(r"^doi\s*:\s*", "", value, flags=re.I)
    value = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", value, flags=re.I)
    return value.split("?", 1)[0].split("#", 1)[0].strip(" <>[](){}.,;").lower()


def identify_publisher(doi: str) -> str:
    clean = normalize_doi(doi)
    for prefix, publisher in DOI_PUBLISHERS:
        if clean.startswith(prefix):
            return publisher
    return "other"


def is_valid_pdf(content: bytes | bytearray | None, minimum_size: int = 200_000) -> bool:
    """Reject HTML, redirects, truncated files, and payloads lacking the PDF magic header."""
    return bool(content and len(content) >= minimum_size and bytes(content).startswith(b"%PDF-"))


def is_valid_article_html(content: str | bytes | bytearray | None) -> bool:
    """Accept substantive full-text HTML while ignoring page chrome and access overlays."""
    if not content:
        return False
    html = (
        bytes(content).decode("utf-8", errors="replace")
        if isinstance(content, (bytes, bytearray))
        else str(content)
    )
    lowered = html.casefold()

    # UCAS authentication redirects remain unconditional failures. Publisher
    # pages can legitimately render sign-in forms in their header or overlays.
    if any(marker in lowered for marker in (
        "sep.ucas.ac.cn", "wengine-auth", "统一身份认证",
    )):
        return False
    login_forms = re.findall(
        r"<form\b[^>]*>.*?(?:</form\s*>|$)", html, flags=re.I | re.S,
    )
    has_login_form = any(
        re.search(r"(?:password|passwd|username|user\s*name|密码|用户名)", form, re.I)
        for form in login_forms
    )

    # Strip login forms and page chrome before measuring the actual article text.
    cleaned = re.sub(
        r"<(script|style|noscript|nav|header|footer|aside|dialog|menu|form)\b[^>]*>.*?</\1\s*>",
        " ", html, flags=re.I | re.S,
    )
    # Remove common navigation, popup, citation/reference, recommendation, and
    # access-overlay containers before counting body words and paragraphs.
    noise_markers = (
        r"references?|ref[-_ ]?list|bibliography|citation[-_ ]?(?:list|container)?|"
        r"related[-_ ]?(?:articles?|content)|recommendations?|site[-_ ]?navigation|"
        r"navbar|navigation|cookie[-_ ]?(?:banner|notice|consent)?|consent[-_ ]?(?:banner|modal)?|"
        r"popup|pop[-_ ]?up|modal|dialog|overlay|tooltip|metrics[-_ ]?panel|"
        r"social[-_ ]?share|share[-_ ]?tools|purchase[-_ ]?panel|access[-_ ]?panel|"
        r"login[-_ ]?panel|breadcrumbs?"
    )
    cleaned = re.sub(
        r"""<([a-z][a-z0-9]*)\b(?=[^>]*(?:id|class|role|aria-label|data-testid|data-test)\s*=\s*["'][^"']*(?:"""
        + noise_markers
        + r""")[^"']*["'])[^>]*>.*?</\1\s*>""",
        " ", cleaned, flags=re.I | re.S,
    )

    plain = re.sub(r"<[^>]+>", " ", cleaned)
    plain = re.sub(r"\s+", " ", unescape(plain)).strip()
    words = plain.split()
    word_count = len(words)

    paragraphs = re.findall(r"<p\b[^>]*>(.*?)</p\s*>", cleaned, re.I | re.S)
    substantive_paragraphs = []
    for paragraph in paragraphs:
        paragraph_text = re.sub(r"<[^>]+>", " ", paragraph)
        paragraph_words = re.sub(r"\s+", " ", unescape(paragraph_text)).strip().split()
        if len(paragraph_words) >= 80:
            substantive_paragraphs.append(paragraph_words)

    paywall_markers = (
        "purchase this article", "rent this article", "subscribe to read",
        "institutional access required", "access through your institution",
        "available to subscribers only", "sign in to access this content",
        "you do not have access to this article", "content is only available to subscribers",
        "purchase access", "access denied",
    )
    # ScienceDirect may keep the full article in an application/json payload or
    # window.__PRELOADED_STATE__, while the visible DOM is only a hydration shell.
    # Validate that structured body before rejecting the short script-stripped text.
    has_elsevier_embedded_json = bool(
        re.search(
            r"<script\b[^>]*\btype\b[^>]*application/json",
            html,
            flags=re.I,
        )
        or "__PRELOADED_STATE__" in html
    )
    if word_count < 600 and has_elsevier_embedded_json:
        try:
            from .publisher_parsers import parse_publisher_html

            embedded = parse_publisher_html(
                html,
                doi="10.1016/probe",
                minimum_text_chars=2500,
            )
        except Exception:
            embedded = None
        if embedded is not None and embedded.word_count >= 600:
            shell_headings = {
                "abstract", "highlights", "outline", "graphical abstract",
            }
            section_headings = [
                re.sub(r"\s+", " ", str(heading)).strip().casefold()
                for heading, _section_text in embedded.sections
            ]
            abstract_only = bool(section_headings) and all(
                heading in shell_headings for heading in section_headings
            )
            if not abstract_only:
                return True

    has_paywall = any(marker in plain.casefold() for marker in paywall_markers)
    if word_count < 1200 and (has_login_form or has_paywall):
        return False
    if word_count < 600:
        return False

    has_article_structure = bool(
        re.search(r"<(?:article|main|section)\b", cleaned, re.I)
        or re.search(r"""itemprop\s*=\s*["']articleBody["']""", cleaned, re.I)
    )
    heading_texts = [
        re.sub(r"<[^>]+>", " ", match.group(1)).strip().casefold()
        for match in re.finditer(r"<h[1-6]\b[^>]*>(.*?)</h[1-6]\s*>", cleaned, re.I | re.S)
    ]
    shell_headings = {"abstract", "highlights", "outline", "graphical abstract"}
    non_shell_headings = [
        heading for heading in heading_texts
        if heading and not any(marker in heading for marker in shell_headings)
    ]

    # An abstract shell alone is not full text; substantive body paragraphs qualify.
    if not has_article_structure:
        return False
    if not non_shell_headings and len(substantive_paragraphs) < 2:
        return False
    return bool(non_shell_headings or len(substantive_paragraphs) >= 2)


def _is_cloudflare_challenge_html(html: str) -> bool:
    lowered = (html or "").casefold()
    return "just a moment" in lowered or "cf-browser-verification" in lowered


def _is_paywall_html(html: str) -> bool:
    lowered = (html or "").casefold()
    return any(marker in lowered for marker in (
        "purchase this article", "rent this article", "subscribe to read",
        "institutional access required", "access through your institution",
        "available to subscribers only", "sign in to access this content",
        "you do not have access to this article",
    ))


def is_valid_pmc_xml(content: bytes | bytearray | Path | None) -> bool:
    """Validate parseable PMC/JATS full text rather than accepting arbitrary XML/HTML."""
    try:
        body = content.read_bytes() if isinstance(content, Path) else bytes(content or b"")
        if not body.lstrip().startswith(b"<"):
            return False
        root = ET.fromstring(body)
        local_name = lambda node: str(node.tag).rsplit("}", 1)[-1].lower()
        if local_name(root) == "article":
            articles = [root]
        else:
            articles = [node for node in root.iter() if local_name(node) == "article"]
        return any(
            any(local_name(node) == "body" for node in article.iter())
            for article in articles
        )
    except (ET.ParseError, OSError, TypeError, ValueError):
        return False


def is_valid_elsevier_fulltext_xml(content: bytes | bytearray | Path | None) -> bool:
    """Accept Elsevier XML only when its full-text body contains at least 600 words."""
    try:
        body = content.read_bytes() if isinstance(content, Path) else bytes(content or b"")
        if not body.lstrip().startswith(b"<"):
            return False
        root = ET.fromstring(body)
        local_name = lambda tag: str(tag).rsplit("}", 1)[-1].lower()
        for tag_name in ("originaltext", "body", "bodymatter", "article"):
            nodes = [node for node in root.iter() if local_name(node.tag) == tag_name]
            if nodes:
                text = " ".join(" ".join(node.itertext()) for node in nodes)
                return len(re.findall(r"\b[\w]+(?:[-'’][\w]+)*\b", text, re.UNICODE)) >= 600
        return False
    except (ET.ParseError, OSError, TypeError, ValueError):
        return False


class VpnQuotaLedger:
    """A process-safe UTC-day ledger; only verified WebVPN PDF downloads consume quota."""

    def __init__(self, path: str | Path = "runs/vpn_quota.json", daily_limit: int = 10) -> None:
        self.path = Path(path).expanduser()
        self.daily_limit = int(daily_limit)
        if self.daily_limit < 0:
            raise ValueError("daily VPN limit must be zero or greater")

    @staticmethod
    def today_key() -> str:
        return datetime.now(timezone.utc).date().isoformat()

    @contextmanager
    def _locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(self.path.name + ".lock")
        with lock_path.open("a+b") as handle:
            if os.name == "nt":  # pragma: no cover - exercised on Windows deployments
                import msvcrt

                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _read_unlocked(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {}
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("VPN quota ledger must contain a JSON object")
        return payload

    @staticmethod
    def _counts(payload: Mapping[str, Any], day: str) -> tuple[int, int]:
        entry = payload.get(day, {})
        if isinstance(entry, int) and not isinstance(entry, bool):
            attempted = successful = entry
        elif isinstance(entry, Mapping):
            successful = int(entry.get("used", entry.get("successful", 0)) or 0)
            attempted = int(entry.get("attempted", entry.get("used", successful)) or 0)
        else:
            raise ValueError(f"invalid VPN quota ledger entry for {day}")
        if attempted < 0 or successful < 0 or successful > attempted:
            raise ValueError(f"invalid VPN quota counts for {day}")
        return attempted, successful

    def _write_unlocked(self, payload: dict[str, Any]) -> None:
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary.replace(self.path)

    def usage(self) -> dict[str, Any]:
        day = self.today_key()
        with self._locked():
            payload = self._read_unlocked()
            attempted, successful = self._counts(payload, day)
        return {
            "date": day,
            "used": successful,
            "attempted": attempted,
            "successful": successful,
            "limit": self.daily_limit,
        }

    def remaining(self) -> int:
        """Return remaining verified-PDF downloads; failed requests do not reduce it."""
        day = self.today_key()
        with self._locked():
            payload = self._read_unlocked()
            _attempted, successful = self._counts(payload, day)
        return max(0, self.daily_limit - successful)

    def reserve_attempt(self) -> str | None:
        """Record a WebVPN PDF request attempt without consuming PDF quota."""
        day = self.today_key()
        with self._locked():
            payload = self._read_unlocked()
            attempted, successful = self._counts(payload, day)
            if successful >= self.daily_limit:
                return None
            payload[day] = {
                "attempted": attempted + 1,
                "successful": successful,
                "used": successful,
            }
            self._write_unlocked(payload)
        return day

    def record_success(self, day: str) -> None:
        """Count one verified WebVPN PDF download after its bytes pass validation."""
        with self._locked():
            payload = self._read_unlocked()
            attempted, successful = self._counts(payload, day)
            if successful >= self.daily_limit:
                raise ValueError(f"VPN PDF quota already exhausted for {day}")
            payload[day] = {
                "attempted": attempted,
                "successful": successful + 1,
                "used": successful + 1,
            }
            self._write_unlocked(payload)


def _as_urls(value: Any) -> list[str]:
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, (tuple, list)):
        values = list(value)
    else:
        values = []
    return [str(item).strip() for item in values
            if isinstance(item, str) and str(item).strip().startswith(("http://", "https://"))]


def _slug(doi: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", normalize_doi(doi)).strip("_") or "unknown-doi"


def _response_content(response: Any) -> bytes:
    content = getattr(response, "content", b"") or b""
    if isinstance(content, bytes):
        return content
    return bytes(content)


def _response_html(response: Any) -> str:
    text = getattr(response, "text", "") or ""
    if text:
        return str(text)
    return _response_content(response)[:300_000].decode("utf-8", errors="replace")


# UCAS WebVPN resource IDs observed in Tuzhidingdong/chem-literature (core/vpn_session.py).
# Used only for HTTP-only dynamic prefix discovery; never launches a browser.
WEBVPN_RESOURCE_MAP: dict[str, int] = {
    "wiley": 119, "springer": 64, "acs": 86, "elsevier": 100,
    "rsc": 51, "nature": 47, "science": 28, "iop": 106,
}


def _extract_si_links(html: str, base_url: str) -> list[str]:
    links: list[str] = []
    pattern = r"(?:href|content)=[\"']([^\"']+)[\"']"
    for raw in re.findall(pattern, html, re.I):
        lowered = raw.lower()
        if any(term in lowered for term in (
            "suppinfo", "supporting", "suppl", "supplement", "si.pdf", "supplementary",
            "mmc", "ars.els-cdn.com", "downloadsupplement",
        )):
            resolved = urljoin(base_url, unescape(raw))
            if resolved.startswith("http") and resolved not in links:
                links.append(resolved)
    return links


def _elsevier_pdf_urls_from_html(html: str, base: str, pii: str = "") -> list[str]:
    """Derive ScienceDirect PDF endpoints from the page's pdfDownload tokens (chem-literature parity)."""
    base = str(base or "").rstrip("/") + "/"
    if not base.strip("/"):
        return []
    candidates: list[str] = []
    idx = html.find("pdfDownload")
    chunk = html[idx:idx + 600] if idx != -1 else ""
    md5 = re.search(r'"md5"\s*:\s*"([^"]+)"', chunk)
    pid = re.search(r'"pid"\s*:\s*"([^"]+)"', chunk)
    ext = re.search(r'"pdfExtension"\s*:\s*"([^"]+)"', chunk)
    path = re.search(r'"path"\s*:\s*"([^"]+)"', chunk)
    resolved_pii = pii or (re.search(r'"pii"\s*:\s*"([A-Za-z0-9]+)"', chunk).group(1)
                           if re.search(r'"pii"\s*:\s*"([A-Za-z0-9]+)"', chunk) else "")
    if md5 and pid and resolved_pii:
        qs = f"?md5={quote(md5.group(1), safe='')}&pid={quote(pid.group(1), safe='')}"
        route = (path.group(1) if path else "science/article/pii").strip("/")
        pdf_ext = ext.group(1) if ext else "/pdfft"
        candidates.append(f"{base}{route}/{resolved_pii}{pdf_ext}{qs}")
        candidates.append(f"{base}science/article/pii/{resolved_pii}/pdf{qs}")
    if resolved_pii:
        candidates.append(f"{base}science/article/pii/{resolved_pii}/pdfft")
        candidates.append(f"{base}science/article/pii/{resolved_pii}/pdf")
    return list(dict.fromkeys(candidates))


def deproxy_webvpn_url(url: str, proxy_bases: Mapping[str, str] | None = None) -> str:
    """Convert known UCAS WebVPN-wrapped SI hrefs to canonical public publisher URLs.

    Opaque proxy path tokens are discarded and never emitted to logs. Unknown proxy
    hosts are left untouched so a caller can still attempt an authenticated fallback.
    """
    value = unescape(str(url or "").strip())
    if not value:
        return ""
    bases = proxy_bases or PROXY_BASES
    canonical_hosts = {
        "acs": "pubs.acs.org", "springer": "link.springer.com",
        "wiley": "onlinelibrary.wiley.com", "nature": "www.nature.com",
        "rsc": "pubs.rsc.org", "elsevier": "www.sciencedirect.com",
        "science": "www.science.org",
    }
    for publisher, raw_base in bases.items():
        base = str(raw_base or "").rstrip("/") + "/"
        if not base.strip("/"):
            continue
        if value.lower().startswith(base.lower()):
            tail = value[len(base):].lstrip("/")
            tail = re.sub(r"^https?://", "", tail, flags=re.I)
            tail = re.sub(r"^https?/", "", tail, flags=re.I)
            if re.match(
                r"^(?:pubs\.acs\.org|link\.springer\.com|static-content\.springer\.com|"
                r"onlinelibrary\.wiley\.com|www\.nature\.com|pubs\.rsc\.org|rsc\.org|"
                r"www\.sciencedirect\.com|[a-z0-9.-]*sciencedirect\.com|www\.science\.org)/",
                tail, re.I,
            ):
                return "https://" + tail
            host = canonical_hosts.get(publisher)
            if host and tail:
                return "https://" + host + "/" + tail
    if re.search(r"(^|//)libywn\.ucas\.ac\.cn/", value, re.I):
        match = re.search(
            r"/(?:https|http)/[^/]+/(?:https?://|https?/)?"
            r"((?:pubs\.acs\.org|link\.springer\.com|static-content\.springer\.com|"
            r"onlinelibrary\.wiley\.com|www\.nature\.com|pubs\.rsc\.org|rsc\.org|"
            r"www\.sciencedirect\.com|[a-z0-9.-]*sciencedirect\.com|www\.science\.org)/.*)$",
            value, re.I,
        )
        if match:
            return "https://" + match.group(1)
        return value
    return value


def _webvpn_si_candidates(
    public_url: str,
    raw_url: str,
    proxy_bases: Mapping[str, str],
) -> list[str]:
    """Rebuild an authenticated publisher proxy route only after public SI failure."""
    choices: list[str] = []
    parsed = urlsplit(public_url)
    known_publisher_hosts = {
        "pubs.acs.org", "link.springer.com", "static-content.springer.com",
        "onlinelibrary.wiley.com", "www.nature.com", "pubs.rsc.org", "rsc.org",
        "www.sciencedirect.com", "sciencedirect.com", "www.science.org",
    }
    if (
        re.search(r"(^|//)libywn\.ucas\.ac\.cn/", raw_url, re.I)
        and (parsed.hostname or "").lower() in known_publisher_hosts
    ):
        choices.append(raw_url)
    host = (parsed.hostname or "").lower()
    publisher_hosts = {
        "acs": {"pubs.acs.org"},
        "springer": {"link.springer.com", "static-content.springer.com"},
        "wiley": {"onlinelibrary.wiley.com"},
        "nature": {"www.nature.com"},
        "rsc": {"pubs.rsc.org", "rsc.org"},
        "elsevier": {"www.sciencedirect.com", "sciencedirect.com"},
        "science": {"www.science.org"},
    }
    for publisher, hosts in publisher_hosts.items():
        if host not in hosts:
            continue
        base = str(proxy_bases.get(publisher) or "").rstrip("/") + "/"
        if base == "/":
            continue
        path = (parsed.path or "/").lstrip("/")
        suffix = path + (("?" + parsed.query) if parsed.query else "")
        if publisher == "springer":
            choices.append(base + host + "/" + suffix)
            choices.append(base + suffix)
        else:
            choices.append(base + suffix)
            choices.append(base + host + "/" + suffix)
        break
    return list(dict.fromkeys(item for item in choices if item))


def _normalize_si_urls(urls: Iterable[str], proxy_bases: Mapping[str, str]) -> list[str]:
    normalized: list[str] = []
    for raw in urls:
        value = deproxy_webvpn_url(raw, proxy_bases)
        if value.startswith(("https://", "http://")) and value not in normalized:
            normalized.append(value)
    return normalized



class EdgeCDPBrowserFallback:
    """Optional attachment to an already-running Edge CDP endpoint; never launches Edge."""

    def __init__(self, endpoint: str | None = None, timeout_ms: int = 30000) -> None:
        self.endpoint = endpoint or os.getenv("FIND_PROBLEM_EDGE_CDP_ENDPOINT", "http://127.0.0.1:9222")
        self.timeout_ms = timeout_ms

    def __call__(self, doi: str, candidate_urls: list[str]) -> bytes | None:
        del doi
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return None
        playwright = sync_playwright().start()
        browser = None
        try:
            browser = playwright.chromium.connect_over_cdp(self.endpoint, timeout=self.timeout_ms)
            contexts = list(browser.contexts)
            if not contexts:
                return None
            request = contexts[0].request  # shares the existing browser context cookie jar
            for url in candidate_urls:
                try:
                    response = request.get(url, timeout=self.timeout_ms)
                    body = response.body()
                    if response.status == 200 and is_valid_pdf(body):
                        return body
                except Exception:
                    continue
            return None
        except Exception:
            return None
        finally:
            if browser is not None:
                try:
                    browser.close()  # disconnects the CDP client; does not launch or kill Edge
                except Exception:
                    pass
            try:
                playwright.stop()
            except Exception:
                pass


class LiteratureFetcher:
    """Read OA/WebVPN HTML and use an isolated, strictly headless renderer as fallback."""

    def __init__(
        self,
        *,
        config: Mapping[str, Any] | None = None,
        session: Any | None = None,
        vpn_session: VpnSession | Any | None = None,
        edge_cdp_fallback: Callable[[str, list[str]], bytes | None] | None = None,
        cdp_reader: Any | None = None,
        headless_reader: Any | None = None,
        min_pdf_bytes: int = 200_000,
        timeout: float = 35,
    ) -> None:
        self.config = dict(config or {})
        self.session = session or create_http_session()
        vpn_cfg = self.config.get("vpn") if isinstance(self.config.get("vpn"), dict) else {}
        self.vpn = vpn_session or VpnSession(vpn_cfg)
        self.edge_cdp_fallback = edge_cdp_fallback
        # Retain the legacy injected argument, but never attach to a user's Edge.
        self.cdp_reader = cdp_reader
        self.headless_reader = headless_reader or HeadlessHTMLReader()
        self.min_pdf_bytes = max(8, int(min_pdf_bytes))
        self.timeout = timeout
        configured_bases = self.config.get("proxy_bases") or {}
        self.proxy_bases = {**PROXY_BASES, **(configured_bases if isinstance(configured_bases, dict) else {})}
        retrieval_cfg = self.config.get("retrieval") if isinstance(self.config.get("retrieval"), dict) else {}
        self.enable_headless_html = bool(retrieval_cfg.get("enable_headless_html", True))
        cache_dir = retrieval_cfg.get("cache_dir") or self.config.get("cache_dir")
        self.cache_dir = Path(cache_dir).expanduser() if cache_dir else None
        self.last_xml_path: str | None = None
        self._last_webvpn_si_urls: list[str] = []
        self._last_resolved_elsevier_pii: str | None = None
        self._elsevier_pii_lookup_doi: str | None = None
        self._consecutive_429: dict[str, int] = {}
        self._domain_cooldown_until: dict[str, float] = {}
        self.last_headless_diagnostics: list[dict[str, Any]] = []
        self._last_html_failure_reason: str | None = None
        self._request_lock = threading.Lock()
        self._last_request_at: dict[str, float] = {}
        self._curl_session_obj: Any | None = None
        self._curl_session_attempted = False
        self._last_mendeley_dataset_refs: list[tuple[str, str | None]] = []
        self._last_mendeley_file_names: dict[str, str] = {}

    def _headless_failure_reason(self) -> str | None:
        for diagnostic in reversed(self.last_headless_diagnostics):
            code = str(diagnostic.get("failure_code") or "")
            if not code:
                continue
            status = diagnostic.get("http_status")
            if code == "CLOUDFLARE_CHALLENGE" and status:
                return f"CLOUDFLARE_CHALLENGE({status})"
            return code
        return self._last_html_failure_reason

    def _download_si_files(
        self,
        doi: str,
        candidates: Iterable[str],
        storage_dir: Path,
        get_quota_ledger: Callable[[], VpnQuotaLedger],
        *,
        include_vpn: bool,
    ) -> tuple[list[str], bool]:
        """Download public SI first; Mendeley public files never use WebVPN quota."""
        raw_urls = [str(item).strip() for item in candidates if str(item).strip()]
        for raw in raw_urls:
            self._remember_mendeley_dataset_refs(raw)
        mendeley_urls = self._mendeley_data_file_urls()
        pairs: list[tuple[str, str, bool]] = []
        for raw in raw_urls:
            public_url = deproxy_webvpn_url(raw, self.proxy_bases)
            if not public_url.startswith(("https://", "http://")):
                continue
            if not any(existing[0] == public_url for existing in pairs):
                pairs.append((public_url, raw, False))
        for url in mendeley_urls:
            if url.startswith(("https://", "http://")) and not any(
                existing[0] == url for existing in pairs
            ):
                pairs.append((url, url, True))

        saved: list[str] = []
        attempted = False

        def verified_extension(body: bytes, url: str) -> str | None:
            if is_valid_pdf(body, self.min_pdf_bytes):
                return ".pdf"
            if len(body) >= self.min_pdf_bytes and body.startswith(b"PK"):
                name = self._last_mendeley_file_names.get(url, "")
                if not name:
                    name = Path(unquote(urlsplit(url).path)).name
                suffix = Path(name).suffix.lower()
                return suffix if suffix in {
                    ".zip", ".xlsx", ".xls", ".xlsm", ".docx", ".pptx", ".odt",
                } else ".zip"
            return None

        for index, (url, raw_url, is_mendeley) in enumerate(pairs, start=1):
            attempted = True
            public_succeeded = False
            public_host = (urlsplit(url).hostname or "").lower()
            if public_host != "libywn.ucas.ac.cn":
                try:
                    response = self._get(self.session, url)
                    body = _response_content(response)
                    extension = (
                        verified_extension(body, url)
                        if int(getattr(response, "status_code", 0) or 0) == 200
                        else None
                    )
                    if extension is None and int(getattr(response, "status_code", 0) or 0) == 403:
                        curl_session = self._curl_cffi_session()
                        if curl_session is not None:
                            response = self._get(
                                curl_session, url, headers=self._browser_headers(url),
                            )
                            body = _response_content(response)
                            extension = (
                                verified_extension(body, url)
                                if int(getattr(response, "status_code", 0) or 0) == 200
                                else None
                            )
                    if extension:
                        target = storage_dir / f"{_slug(doi)}_SI_{index}{extension}"
                        target.write_bytes(body)
                        saved.append(str(target))
                        public_succeeded = True
                except Exception:
                    pass
            if public_succeeded or is_mendeley or not include_vpn:
                continue

            vpn_http = getattr(self.vpn, "session", None)
            if vpn_http is None or getattr(self.vpn, "auth_state", "") != "HEALTHY":
                try:
                    authenticated = self.vpn.ensure_authenticated()
                except Exception:
                    authenticated = False
                self._webvpn_authenticated = bool(authenticated)
                vpn_http = getattr(self.vpn, "session", None)
            if not vpn_http or getattr(self.vpn, "auth_state", "") != "HEALTHY":
                continue

            vpn_urls = _webvpn_si_candidates(url, raw_url, self.proxy_bases)
            for vpn_url in vpn_urls:
                reservation_day = None
                try:
                    ledger = get_quota_ledger()
                    if ledger.remaining() <= 0:
                        return saved, attempted
                    reservation_day = ledger.reserve_attempt()
                except Exception:
                    return saved, attempted
                if reservation_day is None:
                    return saved, attempted
                try:
                    response = self._get(vpn_http, vpn_url)
                    body = _response_content(response)
                    if int(getattr(response, "status_code", 0) or 0) == 200:
                        extension = verified_extension(body, vpn_url)
                        if extension:
                            ledger.record_success(reservation_day)
                            target = storage_dir / f"{_slug(doi)}_SI_{index}{extension}"
                            target.write_bytes(body)
                            saved.append(str(target))
                            break
                except Exception:
                    continue
        return saved, attempted

    def _rate_limit_key(self, url: str) -> str:
        value = str(url or "")
        lowered = value.casefold()
        for publisher, base in self.proxy_bases.items():
            proxy = str(base or "").strip()
            if proxy and lowered.startswith(proxy.casefold()):
                return f"publisher:{publisher.casefold()}"
        host = (urlsplit(value).hostname or "").casefold()
        if host.endswith(("sciencedirect.com", "elsevier.com", "cell.com", "thelancet.com")):
            return "publisher:elsevier"
        return host or "unknown"

    def _wait_for_domain_slot(self, url: str) -> None:
        retrieval_cfg = (
            self.config.get("retrieval")
            if isinstance(self.config.get("retrieval"), dict) else {}
        )
        min_interval = max(0.0, float(retrieval_cfg.get("domain_min_interval_seconds", 3.0)))
        jitter = max(0.0, float(retrieval_cfg.get("domain_jitter_seconds", 2.0)))
        if min_interval <= 0 and jitter <= 0:
            return
        key = self._rate_limit_key(url)
        with self._request_lock:
            now = time.monotonic()
            previous = self._last_request_at.get(key)
            if previous is not None:
                wait = previous + min_interval + random.uniform(0.0, jitter) - now
                if wait > 0:
                    time.sleep(wait)
            self._last_request_at[key] = time.monotonic()

    @staticmethod
    def _retry_after_seconds(response: Any) -> float | None:
        headers = getattr(response, "headers", {}) or {}
        value = None
        try:
            value = next(
                (item for key, item in headers.items() if str(key).casefold() == "retry-after"),
                None,
            )
        except Exception:
            value = None
        if value is None:
            return None
        try:
            return max(0.0, float(str(value).strip()))
        except (TypeError, ValueError):
            try:
                parsed = parsedate_to_datetime(str(value).strip())
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                return max(0.0, (parsed - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                return None

    def _get(
        self,
        session: Any,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        """Rate-limited GET with bounded Retry-After-aware exponential 429 recovery."""
        retrieval_cfg = (
            self.config.get("retrieval")
            if isinstance(self.config.get("retrieval"), dict) else {}
        )
        max_retries = max(0, int(retrieval_cfg.get("http_429_max_retries", 3)))
        backoff_base = max(0.1, float(retrieval_cfg.get("http_429_backoff_base_seconds", 2.0)))
        backoff_max = max(backoff_base, float(retrieval_cfg.get("http_429_backoff_max_seconds", 60.0)))
        max_fails = max(1, int(retrieval_cfg.get("consecutive_429_max_fails", 3)))
        cooldown = max(0.0, float(retrieval_cfg.get("consecutive_429_cooldown_seconds", 60.0)))
        request_headers = dict(headers) if headers else None
        key = self._rate_limit_key(url)
        response = None
        for attempt in range(max_retries + 1):
            with self._request_lock:
                cooldown_until = self._domain_cooldown_until.get(key, 0.0)
            if cooldown_until > time.monotonic():
                time.sleep(cooldown_until - time.monotonic())
            self._wait_for_domain_slot(url)
            kwargs: dict[str, Any] = {
                "params": params,
                "timeout": self.timeout,
                "allow_redirects": True,
            }
            if request_headers is not None:
                kwargs["headers"] = request_headers
            response = session.get(url, **kwargs)
            status = int(getattr(response, "status_code", 0) or 0)
            if status != 429:
                with self._request_lock:
                    self._consecutive_429[key] = 0
                return response
            with self._request_lock:
                fails = self._consecutive_429.get(key, 0) + 1
                self._consecutive_429[key] = fails
                if fails >= max_fails and cooldown > 0:
                    self._domain_cooldown_until[key] = time.monotonic() + cooldown
                    self._consecutive_429[key] = 0
            if attempt >= max_retries:
                return response
            retry_after = self._retry_after_seconds(response)
            exponential = min(backoff_max, backoff_base * (2 ** attempt))
            # Retry-After is a server instruction; cap only the local exponential delay.
            delay = max(exponential, retry_after or 0.0)
            time.sleep(delay)
        return response

    def _curl_cffi_session(self) -> Any | None:
        """Lazily create a Chrome-impersonating curl_cffi session when installed."""
        if self._curl_session_attempted:
            return self._curl_session_obj
        self._curl_session_attempted = True
        retrieval_cfg = (
            self.config.get("retrieval")
            if isinstance(self.config.get("retrieval"), dict) else {}
        )
        impersonate = str(retrieval_cfg.get("curl_cffi_impersonate", "chrome"))
        try:
            from curl_cffi import requests as curl_requests
            self._curl_session_obj = curl_requests.Session(impersonate=impersonate)
        except Exception:
            self._curl_session_obj = None
        return self._curl_session_obj

    @staticmethod
    def _browser_headers(url: str) -> dict[str, str]:
        parts = urlsplit(url)
        origin = f"{parts.scheme or 'https'}://{parts.netloc}" if parts.netloc else "https://doi.org"
        return {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/pdf,application/octet-stream;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": origin + "/",
        }

    @staticmethod
    def _pmcid_from_text(value: Any) -> str | None:
        text_value = (
            bytes(value).decode("utf-8", errors="replace")
            if isinstance(value, (bytes, bytearray)) else str(value or "")
        )
        match = re.search(r"\b(PMC\d{4,})\b", text_value, re.I)
        return match.group(1).upper() if match else None

    def _extract_pdf_from_pmc_archive(self, body: bytes) -> bytes | None:
        """Extract a verified PDF from a PMC OA tar/tar.gz package."""
        if not body:
            return None
        try:
            with tarfile.open(fileobj=io.BytesIO(body), mode="r:*") as archive:
                for member in archive.getmembers():
                    if not member.isfile() or not member.name.casefold().endswith(".pdf"):
                        continue
                    stream = archive.extractfile(member)
                    if stream is None:
                        continue
                    candidate = stream.read()
                    if is_valid_pdf(candidate, self.min_pdf_bytes):
                        return candidate
        except (tarfile.TarError, OSError, EOFError, ValueError):
            return None
        return None

    @staticmethod
    def _extract_mendeley_dataset_refs(value: Any) -> list[tuple[str, str | None]]:
        text_value = (
            bytes(value).decode("utf-8", errors="replace")
            if isinstance(value, (bytes, bytearray)) else str(value or "")
        )
        found: list[tuple[str, str | None]] = []
        patterns = (
            r"https?://(?:www\.)?data\.mendeley\.com/(?:public-api/)?datasets/([a-z0-9]{10})(?:/(\d+))?",
            r"\b10\.17632/([a-z0-9]{10})(?:\.(\d+))?\b",
        )
        for pattern in patterns:
            for match in re.finditer(pattern, text_value, re.I):
                item = (
                    match.group(1).lower(),
                    match.group(2) if match.lastindex and match.lastindex >= 2 else None,
                )
                if item not in found:
                    found.append(item)
        return found

    def _remember_mendeley_dataset_refs(self, value: Any) -> None:
        for item in self._extract_mendeley_dataset_refs(value):
            if item not in self._last_mendeley_dataset_refs:
                self._last_mendeley_dataset_refs.append(item)

    def _mendeley_data_file_urls(self) -> list[str]:
        """Resolve public Mendeley dataset file links without OAuth/private endpoints."""
        if not self._last_mendeley_dataset_refs:
            return []
        headers = {
            "Accept": "application/json",
            "User-Agent": "Find_problem/0.1 (public open-access research downloader)",
        }
        result: list[str] = []
        for dataset_id, linked_version in self._last_mendeley_dataset_refs:
            base = f"https://data.mendeley.com/public-api/datasets/{dataset_id}"
            version = linked_version
            metadata: dict[str, Any] = {}
            try:
                response = self._get(self.session, base, headers=headers)
                if int(getattr(response, "status_code", 0) or 0) == 200:
                    payload = response.json()
                    if isinstance(payload, dict):
                        metadata = payload
                        raw_version = (
                            payload.get("version") or payload.get("latestVersion")
                            or payload.get("latest_version") or payload.get("currentVersion")
                        )
                        if isinstance(raw_version, dict):
                            raw_version = raw_version.get("version")
                        if raw_version is not None:
                            version = str(raw_version)
            except Exception:
                metadata = {}

            params: dict[str, Any] = {"folder_id": "root"}
            if version:
                params["version"] = version
            files: Any = []
            try:
                response = self._get(
                    self.session, base + "/files", params=params, headers=headers,
                )
                if int(getattr(response, "status_code", 0) or 0) == 200:
                    files = response.json()
            except Exception:
                files = []
            if isinstance(files, dict):
                files = files.get("files") or files.get("results") or []
            if not isinstance(files, list) or not files:
                files = metadata.get("files") or []
            for item in files if isinstance(files, list) else []:
                if not isinstance(item, dict):
                    continue
                details = item.get("content_details")
                details = details if isinstance(details, dict) else {}
                raw_url = (
                    details.get("download_url") or item.get("download_url")
                    or item.get("url") or item.get("downloadUrl")
                )
                filename = (
                    item.get("filename") or item.get("file_name") or item.get("name")
                    or details.get("filename") or details.get("file_name") or ""
                )
                if isinstance(raw_url, str) and raw_url.startswith(("https://", "http://")):
                    if raw_url not in result:
                        result.append(raw_url)
                    if filename:
                        self._last_mendeley_file_names[raw_url] = str(filename)
        return result

    def _europe_pmc_pdf_urls(self, pmcid: str) -> list[str]:
        clean = self._pmcid_from_text(pmcid)
        if not clean:
            return []
        return [f"https://europepmc.org/articles/{clean}?pdf=render"]

    def _oa_urls(self, doi: str, paper: PaperRecord | None = None) -> list[str]:
        """Collect direct and repository OA routes, including OpenAlex, Unpaywall and S2."""
        candidates: list[str] = []
        if paper is not None:
            candidates.extend(_as_urls(paper.open_access_pdf))
            candidates.extend(_as_urls(paper.urls))

        publisher = identify_publisher(doi)
        if publisher == "pnas":
            candidates.append(f"https://www.pnas.org/doi/pdf/{quote(doi, safe='/')}")
        ssrn_match = re.fullmatch(r"10\.2139/ssrn\.(\d+)", normalize_doi(doi), re.I)
        if ssrn_match:
            candidates.append(
                "https://papers.ssrn.com/sol3/Delivery.cfm"
                f"?abstractid={ssrn_match.group(1)}"
            )

        try:
            response = self._get(
                self.session,
                f"https://api.openalex.org/works/https://doi.org/{quote(doi, safe='/')}",
            )
            if int(getattr(response, "status_code", 0) or 0) == 200:
                data = response.json()
                locations = data.get("locations") or []
                best = data.get("best_oa_location") or {}
                for location in [best] + locations:
                    if not isinstance(location, dict):
                        continue
                    url = location.get("pdf_url")
                    if isinstance(url, str) and url.startswith("http"):
                        candidates.append(url)
        except Exception:
            pass

        email = (
            self.config.get("unpaywall_email") or os.getenv("UNPAYWALL_EMAIL")
            or os.getenv("FIND_PROBLEM_CONTACT_EMAIL")
        )
        if email:
            try:
                response = self._get(
                    self.session,
                    f"https://api.unpaywall.org/v2/{quote(doi, safe='/')}",
                    params={"email": email},
                )
                if int(getattr(response, "status_code", 0) or 0) == 200:
                    data = response.json()
                    best = data.get("best_oa_location") or {}
                    locations = data.get("oa_locations") or []
                    for location in [best] + locations:
                        if not isinstance(location, dict):
                            continue
                        for key in ("url_for_pdf", "pdf_url", "url"):
                            value = location.get(key)
                            if isinstance(value, str) and value.startswith("http"):
                                candidates.append(value)
            except Exception:
                pass

        try:
            s2_url = (
                "https://api.semanticscholar.org/graph/v1/paper/"
                f"{quote('DOI:' + doi, safe=':/')}"
            )
            response = self._get(
                self.session, s2_url, params={"fields": "title,openAccessPdf,externalIds"},
            )
            if int(getattr(response, "status_code", 0) or 0) == 200:
                item = response.json()
                open_pdf = item.get("openAccessPdf") or {}
                if isinstance(open_pdf, dict):
                    value = open_pdf.get("url")
                    if isinstance(value, str) and value.startswith("http"):
                        candidates.append(value)
        except Exception:
            pass

        pmcid = self._pmcid_from_text(
            " ".join(_as_urls(paper.urls) if paper is not None else [])
        )
        try:
            response = self._get(
                self.session,
                "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
                params={
                    "query": f'DOI:"{doi}"', "format": "json",
                    "resultType": "core", "pageSize": 5,
                },
            )
            if int(getattr(response, "status_code", 0) or 0) == 200:
                items = (response.json().get("resultList") or {}).get("result") or []
                if items:
                    item = items[0]
                    pmcid = item.get("pmcid") or pmcid
                    for full in ((item.get("fullTextUrlList") or {}).get("fullTextUrl") or []):
                        url = full.get("url")
                        if isinstance(url, str) and url.startswith("http"):
                            candidates.append(url)
        except Exception:
            pass

        if pmcid:
            clean_pmcid = str(pmcid).upper()
            candidates.extend([
                f"https://pmc.ncbi.nlm.nih.gov/articles/{clean_pmcid}/pdf/",
                f"https://www.ncbi.nlm.nih.gov/pmc/articles/{clean_pmcid}/pdf/",
                *self._europe_pmc_pdf_urls(clean_pmcid),
            ])
            self._save_pmc_xml(clean_pmcid)
            self._remember_mendeley_dataset_refs(getattr(self, "_pending_pmc_xml", b""))
            self._pmc_oa_package_urls(clean_pmcid, candidates)
        if getattr(self, "_pending_pmc_xml", None) is None:
            self._fetch_ncbi_pmc_xml_by_doi(doi)
            self._remember_mendeley_dataset_refs(getattr(self, "_pending_pmc_xml", b""))

        return list(dict.fromkeys(
            url for url in candidates if url.startswith(("http://", "https://"))
        ))

    def _save_pmc_xml(self, pmcid: str) -> bool:
        try:
            response = self._get(
                self.session,
                f"https://www.ebi.ac.uk/europepmc/webservices/rest/{quote(pmcid)}/fullTextXML",
            )
            body = _response_content(response)
            if int(response.status_code) == 200 and is_valid_pmc_xml(body):
                self._pending_pmc_xml = body
                return True
        except Exception:
            pass
        return False

    def _fetch_ncbi_pmc_xml_by_doi(self, doi: str) -> bool:
        """Resolve a DOI through NCBI PMC E-utilities and fetch its JATS full text."""
        try:
            search = self._get(
                self.session,
                "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi",
                params={"db": "pmc", "term": f'"{doi}"[AID]', "retmode": "json"},
            )
            if int(search.status_code) != 200:
                return False
            ids = (search.json().get("esearchresult") or {}).get("idlist") or []
            if not ids:
                return False
            fetched = self._get(
                self.session,
                "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi",
                params={"db": "pmc", "id": str(ids[0]), "retmode": "xml"},
            )
            body = _response_content(fetched)
            if int(fetched.status_code) == 200 and is_valid_pmc_xml(body):
                self._pending_pmc_xml = body
                return True
        except Exception:
            return False
        return False

    def _pmc_oa_package_urls(self, pmcid: str, candidates: list[str]) -> list[str]:
        """Resolve PMC OA Service PDF/tgz links; never treat challenge HTML as a PDF."""
        added: list[str] = []
        try:
            response = self._get(
                self.session,
                "https://www.ncbi.nlm.nih.gov/pmc/utils/oa/oa.fcgi",
                params={"id": pmcid},
            )
            if int(getattr(response, "status_code", 0) or 0) != 200:
                return added
            body = _response_content(response)
            links: list[tuple[str, str]] = []
            try:
                root = ET.fromstring(body)
                for node in root.iter():
                    if str(node.tag).rsplit("}", 1)[-1].casefold() != "link":
                        continue
                    attrs = {str(key).casefold(): str(value) for key, value in node.attrib.items()}
                    href = attrs.get("href", "")
                    fmt = attrs.get("format", "").casefold()
                    if href and (
                        fmt in {"pdf", "tgz"}
                        or href.casefold().endswith((".pdf", ".tgz", ".tar.gz"))
                    ):
                        links.append((fmt, href))
            except ET.ParseError:
                raw = _response_html(response)
                for tag in re.findall(r"<link\b[^>]*>", raw, re.I):
                    href = re.search(r"""href\s*=\s*["']([^"']+)["']""", tag, re.I)
                    fmt = re.search(r"""format\s*=\s*["']([^"']+)["']""", tag, re.I)
                    if href:
                        links.append(((fmt.group(1).casefold() if fmt else ""), href.group(1)))

            for _fmt, raw_url in links:
                value = unescape(raw_url.strip())
                if value.startswith("ftp://ftp.ncbi.nlm.nih.gov/"):
                    value = "https://ftp.ncbi.nlm.nih.gov/" + value[len("ftp://ftp.ncbi.nlm.nih.gov/"):]
                elif value.startswith("ftp://"):
                    value = "https://" + value[len("ftp://"):]
                if value.startswith(("http://", "https://")) and value not in candidates:
                    candidates.append(value)
                    added.append(value)
        except Exception:
            return added
        return added

    def _write_pending_xml(self, output_dir: Path, doi: str) -> None:
        body = getattr(self, "_pending_pmc_xml", None)
        if body and is_valid_pmc_xml(body):
            self._remember_mendeley_dataset_refs(body)
            output_dir.mkdir(parents=True, exist_ok=True)
            target = output_dir / f"{_slug(doi)}.pmc.xml"
            target.write_bytes(body)
            self.last_xml_path = str(target)
            self._pending_pmc_xml = None

    def _fetch_elsevier_api_xml(self, doi: str, output_dir: Path) -> FetchResult | None:
        """Fetch validated Elsevier XML through its official API when a key is configured."""
        if identify_publisher(doi) != "elsevier":
            return None
        api_key = str(
            self.config.get("elsevier_api_key") or os.getenv("ELSEVIER_API_KEY") or ""
        ).strip()
        if not api_key:
            return None

        output_dir.mkdir(parents=True, exist_ok=True)
        target = output_dir / f"{_slug(doi)}.elsevier.xml"
        if target.is_file() and is_valid_elsevier_fulltext_xml(target):
            self.last_xml_path = str(target)
            return FetchResult(
                doi=doi, main_status=MainFetchStatus.OK,
                si_status=SIFetchStatus.NOT_FOUND, main_xml_path=str(target),
                method_used="Tier1_Elsevier_API",
            )

        url = f"https://api.elsevier.com/content/article/doi/{quote(doi, safe='/')}"
        try:
            response = self._get(
                self.session, url,
                headers={"X-ELS-APIKey": api_key, "Accept": "text/xml"},
            )
            body = bytes(getattr(response, "content", b"") or b"")
            if int(getattr(response, "status_code", 0) or 0) != 200:
                return None
            if not is_valid_elsevier_fulltext_xml(body):
                return None
        except Exception:
            return None

        target.write_bytes(body)
        self.last_xml_path = str(target)
        return FetchResult(
            doi=doi, main_status=MainFetchStatus.OK,
            si_status=SIFetchStatus.NOT_FOUND, main_xml_path=str(target),
            method_used="Tier1_Elsevier_API",
        )

    def _build_publisher_candidates(self, doi: str) -> list[str]:
        publisher = identify_publisher(doi)
        base = self.proxy_bases.get(publisher)
        if not base:
            return []
        base = str(base).rstrip("/") + "/"
        if publisher == "nature":
            return [f"{base}articles/{doi.split('/', 1)[1]}.pdf"]
        if publisher == "wiley":
            return [f"{base}doi/pdfdirect/{doi}?download=true", f"{base}doi/epdf/{doi}"]
        if publisher == "springer":
            return [f"{base}content/pdf/{doi}.pdf"]
        if publisher in ("acs", "science", "pnas"):
            return [f"{base}doi/pdf/{doi}"]
        if publisher == "elsevier":
            return [f"{base}doi/pdf/{doi}", f"{base}doi/{doi}"]
        return []

    @staticmethod
    def _rsc_articlehtml_paths(doi: str) -> list[str]:
        suffix = doi.split("/", 1)[1].strip().lower() if "/" in doi else ""
        match = re.match(r"^([cd])(\d)([a-z]{2})[0-9a-z]+$", suffix)
        if not match:
            return []
        year = (2020 if match.group(1) == "d" else 2010) + int(match.group(2))
        journal = match.group(3)
        return [f"en/content/articlehtml/{year}/{journal}/{suffix}"]

    @staticmethod
    def _find_elsevier_pii(values: Iterable[str]) -> str | None:
        for value in values:
            match = re.search(r"(?<![A-Z0-9])(S[0-9X]{16})(?![A-Z0-9])", str(value), re.I)
            if match:
                return match.group(1).upper()
        return None

    def _remember_elsevier_pii(
        self, doi: str, *, response: Any | None = None, fallback_url: str = "",
        html: str = "",
    ) -> str | None:
        """Capture a PII from response redirects, headers, and publisher HTML."""
        if identify_publisher(doi) != "elsevier":
            return None
        values: list[str] = [fallback_url, html]
        if response is not None:
            values.append(str(getattr(response, "url", "") or ""))
            headers = getattr(response, "headers", {}) or {}
            try:
                values.extend(str(value) for value in headers.values())
            except Exception:
                pass
        pii = self._find_elsevier_pii(values)
        if pii:
            self._last_resolved_elsevier_pii = pii
        return pii

    def _fetch_elsevier_sdfe_body(
        self, session: Any, doi: str, page_html: str, page_url: str,
        *, pii: str | None = None,
    ) -> str | None:
        """Fetch ScienceDirect JSON full text with the page's original HTTP session."""
        if identify_publisher(doi) != "elsevier":
            return None
        resolved_pii = pii or self._find_elsevier_pii([page_url, page_html])
        if not resolved_pii:
            return None

        token = None
        token_is_query_value = False
        for source in (page_html, page_url):
            token_match = re.search(
                r"""["']entitledToken["']\s*:\s*["']([^"']+)["']""",
                source or "", re.I,
            )
            if token_match:
                token = token_match.group(1)
                break
            token_match = re.search(r"entitledToken=([^&\"'\s]+)", source or "", re.I)
            if token_match:
                token = token_match.group(1)
                token_is_query_value = True
                break

        proxy_base = str(self.proxy_bases.get("elsevier") or "").strip()
        page_parts = urlsplit(page_url or "https://www.sciencedirect.com/")
        proxy_parts = urlsplit(proxy_base) if proxy_base else None
        is_proxy_url = bool(
            proxy_parts and proxy_parts.netloc
            and page_parts.netloc.casefold() == proxy_parts.netloc.casefold()
            and page_parts.path.startswith(proxy_parts.path.rstrip("/") + "/")
        )
        if is_proxy_url:
            api_base = proxy_base.rstrip("/") + "/"
        else:
            api_base = f"{page_parts.scheme or 'https'}://{page_parts.netloc or 'www.sciencedirect.com'}/"
        api_url = urljoin(api_base, f"sdfe/arp/pii/{resolved_pii}/body")
        if token:
            api_url += "?entitledToken=" + (
                token if token_is_query_value else quote(token, safe="")
            )

        try:
            response = self._get(
                session, api_url, headers={"Accept": "application/json"},
            )
            if int(getattr(response, "status_code", 0) or 0) != 200:
                return None
            payload = response.json()
            from .publisher_parsers import _json_to_html

            body_html = _json_to_html(payload)
            body_text = unescape(re.sub(r"<[^>]+>", " ", body_html))
            if len(body_text.split()) < 600:
                return None
        except Exception:
            return None

        title_match = re.search(
            r"<title\b[^>]*>.*?</title\s*>", page_html or "", re.I | re.S,
        )
        title_tag = title_match.group(0) if title_match else f"<title>{escape(doi)}</title>"
        return (
            "<!doctype html><html><head><meta charset=\"utf-8\">"
            + title_tag
            + '</head><body><article id="body">'
            + body_html
            + "</article></body></html>"
        )

    def _resolve_elsevier_pii_from_crossref(self, doi: str) -> str | None:
        """Resolve a PII from Crossref alternative-id, link, or resource fields."""
        clean_doi = normalize_doi(doi)
        if identify_publisher(clean_doi) != "elsevier":
            return None
        if self._elsevier_pii_lookup_doi == clean_doi:
            return self._last_resolved_elsevier_pii
        self._elsevier_pii_lookup_doi = clean_doi
        try:
            response = self._get(
                self.session,
                f"https://api.crossref.org/works/{quote(clean_doi, safe='/')}",
            )
            if int(getattr(response, "status_code", 0) or 0) != 200:
                return self._last_resolved_elsevier_pii
            payload = response.json()
            message = payload.get("message", {}) if isinstance(payload, dict) else {}
            if not isinstance(message, dict):
                return self._last_resolved_elsevier_pii
            values: list[str] = []
            alternative_ids = message.get("alternative-id") or message.get("alternative_ids") or []
            if isinstance(alternative_ids, (str, int)):
                alternative_ids = [alternative_ids]
            if isinstance(alternative_ids, (list, tuple)):
                values.extend(str(value) for value in alternative_ids)
            links = message.get("link") or []
            if isinstance(links, dict):
                links = [links]
            if isinstance(links, (list, tuple)):
                for item in links:
                    if isinstance(item, dict):
                        for key in ("URL", "url", "content-version"):
                            value = item.get(key)
                            if isinstance(value, str):
                                values.append(value)
                    elif isinstance(item, str):
                        values.append(item)
            resource = message.get("resource")
            if isinstance(resource, dict):
                primary = resource.get("primary")
                if isinstance(primary, dict) and isinstance(primary.get("URL"), str):
                    values.append(primary["URL"])
            pii = self._find_elsevier_pii(values)
            if pii:
                self._last_resolved_elsevier_pii = pii
        except Exception:
            pass
        return self._last_resolved_elsevier_pii

    def _build_public_html_candidates(
        self, doi: str, paper: PaperRecord | None = None,
    ) -> list[str]:
        """Build direct public full-text routes and metadata landing URLs (zero VPN quota)."""
        publisher = identify_publisher(doi)
        suffix = doi.split("/", 1)[1] if "/" in doi else doi
        paper_urls = _as_urls(paper.urls) if paper is not None else []
        candidates: list[str] = []

        if publisher == "acs":
            candidates.extend([
                f"https://pubs.acs.org/doi/full/{quote(doi, safe='/')}",
                f"https://pubs.acs.org/doi/{quote(doi, safe='/')}",
            ])
        elif publisher == "wiley":
            candidates.extend([
                f"https://onlinelibrary.wiley.com/doi/full/{quote(doi, safe='/')}",
                f"https://onlinelibrary.wiley.com/doi/{quote(doi, safe='/')}",
            ])
        elif publisher == "rsc":
            candidates.append(f"https://pubs.rsc.org/doi/{quote(doi, safe='/')}")
            candidates.extend(
                urljoin("https://pubs.rsc.org/", path)
                for path in self._rsc_articlehtml_paths(doi)
            )
        elif publisher == "elsevier":
            pii = (
                self._find_elsevier_pii(paper_urls)
                or self._last_resolved_elsevier_pii
                or self._resolve_elsevier_pii_from_crossref(doi)
            )
            if pii:
                candidates.append(f"https://www.sciencedirect.com/science/article/pii/{pii}")
        elif publisher == "nature":
            candidates.append(f"https://www.nature.com/articles/{quote(suffix, safe='')}")
        elif publisher == "springer":
            encoded = quote(doi, safe="/")
            candidates.extend([
                f"https://link.springer.com/article/{encoded}",
                f"https://link.springer.com/chapter/{encoded}",
            ])
        elif publisher in ("science", "pnas"):
            host = "www.science.org" if publisher == "science" else "www.pnas.org"
            candidates.append(f"https://{host}/doi/full/{quote(doi, safe='/')}")
        elif publisher == "aip":
            candidates.append(f"https://pubs.aip.org/doi/full/{quote(doi, safe='/')}")
        elif publisher == "oup":
            candidates.append(f"https://academic.oup.com/doi/full/{quote(doi, safe='/')}")
        elif publisher == "mdpi":
            candidates.append(f"https://www.mdpi.com/{quote(suffix, safe='/')}")
        elif publisher == "frontiers":
            candidates.append(f"https://www.frontiersin.org/search?query={quote(doi)}")
        elif publisher == "iop":
            candidates.append(f"https://iopscience.iop.org/article/{quote(doi, safe='/')}")
        elif publisher == "tandf":
            candidates.append(f"https://www.tandfonline.com/doi/full/{quote(doi, safe='/')}")
        elif publisher == "aps":
            candidates.append(f"https://journals.aps.org/search?q={quote(doi)}")

        # Search-provided landing URLs may expose routes not derivable from the DOI.
        for url in paper_urls:
            lowered = url.casefold()
            if not re.search(r"(?:\.pdf(?:$|[?#])|/pdf(?:/|$))", lowered):
                candidates.append(url)
        candidates.append(f"https://doi.org/{doi}")
        return list(dict.fromkeys(candidates))

    def _build_publisher_html_candidates(
        self, doi: str, paper: PaperRecord | None = None,
    ) -> list[str]:
        """Build WebVPN HTML routes from configured publisher proxy bases."""
        publisher = identify_publisher(doi)
        base = str(self.proxy_bases.get(publisher) or "").rstrip("/") + "/"
        if base == "/":
            return []
        encoded_doi = quote(doi, safe="/")
        suffix = doi.split("/", 1)[1] if "/" in doi else doi
        paper_urls = _as_urls(paper.urls) if paper is not None else []
        paths: list[str] = []
        if publisher == "acs":
            paths = [f"doi/full/{encoded_doi}", f"doi/{encoded_doi}"]
        elif publisher == "wiley":
            paths = [f"doi/full/{encoded_doi}", f"doi/{encoded_doi}"]
        elif publisher == "rsc":
            paths = [f"doi/{encoded_doi}", *self._rsc_articlehtml_paths(doi)]
        elif publisher == "elsevier":
            pii = self._find_elsevier_pii(paper_urls)
            if pii is None:
                pii = getattr(self, "_last_resolved_elsevier_pii", None)
            if pii:
                paths = [f"science/article/pii/{pii}"]
            else:
                paths = [f"doi/full/{encoded_doi}", f"doi/{encoded_doi}"]
        elif publisher == "nature":
            paths = [f"articles/{quote(suffix, safe='')}"]
        elif publisher == "springer":
            paths = [f"article/{encoded_doi}", f"chapter/{encoded_doi}"]
        elif publisher in ("science", "pnas"):
            paths = [f"doi/full/{encoded_doi}", f"doi/{encoded_doi}"]
        elif publisher == "aip":
            paths = [f"doi/full/{encoded_doi}", f"doi/{encoded_doi}"]
        elif publisher == "oup":
            paths = [f"doi/full/{encoded_doi}", f"doi/{encoded_doi}"]
        elif publisher == "iop":
            paths = [f"article/{encoded_doi}", f"doi/full/{encoded_doi}"]
        elif publisher == "tandf":
            paths = [f"doi/full/{encoded_doi}", f"doi/{encoded_doi}"]
        elif publisher in ("aps", "mdpi", "frontiers", "sciopen", "ssrn", "chemrxiv"):
            paths = [f"doi/full/{encoded_doi}", f"doi/{encoded_doi}"]
        else:
            paths = [f"doi/full/{encoded_doi}", f"doi/{encoded_doi}"]
        return list(dict.fromkeys(urljoin(base, path) for path in paths))

    def _fetch_public_article_html(
        self, doi: str, paper: PaperRecord | None = None,
    ) -> tuple[str | None, str, list[str]]:
        """Try public, headless full-text HTML routes before any authenticated route."""
        candidates = self._build_public_html_candidates(doi, paper)
        self._last_webvpn_si_urls = []
        self._last_html_failure_reason = None
        state = "ACCESS_FAILED"
        seen = set()
        index = 0
        while index < len(candidates) and index < 30:
            url = candidates[index]
            index += 1
            if url in seen:
                continue
            seen.add(url)
            try:
                response = self._get(self.session, url)
                status = int(getattr(response, "status_code", 0) or 0)
                effective_url = str(getattr(response, "url", "") or url)
                html = _response_html(response)
                pii = self._remember_elsevier_pii(
                    doi, response=response, fallback_url=effective_url, html=html,
                )
                if pii:
                    self._last_elsevier_proxy_html_candidates = self._build_publisher_html_candidates(doi, paper)
                    direct = f"https://www.sciencedirect.com/science/article/pii/{pii}"
                    if direct not in seen and direct not in candidates:
                        candidates.insert(index, direct)
                # Capture PII before handling 401/403; redirects and headers still matter.
                if status == 403:
                    self._last_html_failure_reason = (
                        "CLOUDFLARE_CHALLENGE(403)"
                        if _is_cloudflare_challenge_html(html) else "HTTP_403"
                    )
                    state = "PAYWALL_OR_UNSUPPORTED"
                    continue
                if status == 401:
                    self._last_html_failure_reason = "PAYWALL"
                    state = "PAYWALL_OR_UNSUPPORTED"
                    continue
                if status != 200 or is_webvpn_login_response(response):
                    continue
                if is_valid_article_html(html):
                    self._remember_mendeley_dataset_refs(html)
                    self._last_webvpn_si_urls.extend(_extract_si_links(html, effective_url))
                    self._last_webvpn_si_urls = list(dict.fromkeys(self._last_webvpn_si_urls))
                    return html, "OK", candidates
                if identify_publisher(doi) == "elsevier":
                    sdfe_html = self._fetch_elsevier_sdfe_body(
                        self.session, doi, html, effective_url, pii=pii,
                    )
                    if sdfe_html:
                        self._last_webvpn_si_urls.extend(_extract_si_links(sdfe_html, effective_url))
                        self._last_webvpn_si_urls = list(dict.fromkeys(self._last_webvpn_si_urls))
                        return sdfe_html, "OK", candidates
                if _is_paywall_html(html):
                    self._last_html_failure_reason = "PAYWALL"
                elif html:
                    self._last_html_failure_reason = "VALIDATION_FAILED"
                if identify_publisher(doi) == "rsc":
                    base = "https://pubs.rsc.org/"
                    for raw in re.findall(r"""href\s*=\s*["']([^"']*articlehtml[^"']*)["']""", html, re.I):
                        link = urljoin(effective_url, unescape(raw))
                        if re.match(r"^https?://pubs\.rsc\.org/", link, re.I):
                            link = re.sub(r"^https?://pubs\.rsc\.org/", base, link, count=1, flags=re.I)
                        if link not in seen and link not in candidates:
                            candidates.insert(index, link)
            except Exception:
                continue
        return None, state, candidates

    def _webvpn_fetch_html(self, doi: str, paper: PaperRecord | None = None) -> tuple[str | None, str, list[str]]:
        """Read publisher full-text HTML through WebVPN without touching the PDF ledger."""
        candidates = self._build_publisher_html_candidates(doi, paper)
        self._last_webvpn_si_urls = []
        if not candidates:
            return None, "ACCESS_FAILED", []
        try:
            authenticated = self.vpn.ensure_authenticated()
        except Exception:
            authenticated = False
        self._webvpn_authenticated = bool(authenticated)
        if not authenticated:
            state = getattr(self.vpn, "auth_state", "ACCESS_FAILED")
            self._last_html_failure_reason = (
                "AUTH_EXPIRED" if state == "AUTH_EXPIRED" else self._last_html_failure_reason
            )
            return None, "AUTH_EXPIRED" if state == "AUTH_EXPIRED" else "ACCESS_FAILED", candidates
        session = getattr(self.vpn, "session", None)
        if session is None:
            return None, "ACCESS_FAILED", candidates
        state = "ACCESS_FAILED"
        seen = set()
        index = 0
        while index < len(candidates) and index < 30:
            url = candidates[index]
            index += 1
            if url in seen:
                continue
            seen.add(url)
            try:
                response = self._get(session, url)
                status = int(getattr(response, "status_code", 0) or 0)
                effective_url = str(getattr(response, "url", "") or url)
                html = _response_html(response)
                pii = self._remember_elsevier_pii(
                    doi, response=response, fallback_url=effective_url, html=html,
                )
                if pii:
                    for route in self._build_publisher_html_candidates(doi, paper):
                        if route not in seen and route not in candidates:
                            candidates.insert(index, route)
                if is_webvpn_login_response(response):
                    state = "AUTH_EXPIRED"
                    self._webvpn_authenticated = False
                    self._last_html_failure_reason = "AUTH_EXPIRED"
                    continue
                if status in (401, 403):
                    state = "AUTH_EXPIRED"
                    self._webvpn_authenticated = False
                    self._last_html_failure_reason = (
                        "CLOUDFLARE_CHALLENGE(403)"
                        if status == 403 and _is_cloudflare_challenge_html(html)
                        else "HTTP_403" if status == 403 else "AUTH_EXPIRED"
                    )
                    continue
                if status != 200:
                    continue
                self._last_webvpn_si_urls.extend(_extract_si_links(html, effective_url))
                if is_valid_article_html(html):
                    self._remember_mendeley_dataset_refs(html)
                    self._last_webvpn_si_urls = list(dict.fromkeys(self._last_webvpn_si_urls))
                    return html, "OK", candidates
                if identify_publisher(doi) == "elsevier":
                    sdfe_html = self._fetch_elsevier_sdfe_body(
                        session, doi, html, effective_url, pii=pii,
                    )
                    if sdfe_html:
                        self._last_webvpn_si_urls = list(dict.fromkeys(self._last_webvpn_si_urls))
                        return sdfe_html, "OK", candidates
                if _is_paywall_html(html):
                    self._last_html_failure_reason = "PAYWALL"
                elif html:
                    self._last_html_failure_reason = "VALIDATION_FAILED"
                if identify_publisher(doi) == "rsc":
                    for raw in re.findall(r"""href\s*=\s*["']([^"']*articlehtml[^"']*)["']""", html, re.I):
                        link = urljoin(effective_url, unescape(raw))
                        if re.match(r"^https?://pubs\.rsc\.org/", link, re.I):
                            proxy_base = str(self.proxy_bases.get("rsc") or "").rstrip("/") + "/"
                            link = re.sub(r"^https?://pubs\.rsc\.org/", proxy_base, link, count=1, flags=re.I)
                        if link not in seen and link not in candidates:
                            candidates.insert(index, link)
            except Exception:
                continue
        return None, state, candidates

    @staticmethod
    def _build_rsc_webvpn_candidate_urls(
        *, base: str, clean_doi: str, landing_url: str,
        response_url: str = "", response_html: str = "",
    ) -> list[str]:
        """Prioritize RSC PDF anchors, citation_pdf_url metadata, URL rewrite, then DOI derivation."""
        normalized_base = base if base.endswith("/") else base + "/"
        effective_base_url = response_url or landing_url
        urls: list[str] = []

        def add(raw_url: str) -> None:
            value = (raw_url or "").strip()
            if not value:
                return
            if re.match(r"^https?://pubs\.rsc\.org/", value, re.I):
                resolved = re.sub(r"^https?://pubs\.rsc\.org/", normalized_base, value,
                                  count=1, flags=re.I)
            else:
                resolved = urljoin(effective_base_url, value)
            if resolved and resolved not in urls:
                urls.append(resolved)

        if response_html:
            for link in re.findall(r"href=[\"']([^\"']*articlepdf[^\"']*)[\"']", response_html, re.I):
                add(link)
            for pattern in (
                r"<meta[^>]+name=[\"']citation_pdf_url[\"'][^>]+content=[\"']([^\"']+)[\"']",
                r"<meta[^>]+content=[\"']([^\"']+)[\"'][^>]+name=[\"']citation_pdf_url[\"']",
            ):
                for link in re.findall(pattern, response_html, re.I):
                    add(link)
        if response_url and re.search(r"/article(?:landing|html)/", response_url, re.I):
            add(re.sub(r"/article(?:landing|html)/", "/articlepdf/", response_url, count=1, flags=re.I))
        suffix = clean_doi.split("/", 1)[1].strip().lower() if "/" in clean_doi else ""
        match = re.match(r"^([cd])(\d)([a-z]{2})[0-9a-z]+$", suffix)
        if match:
            year = (2020 if match.group(1) == "d" else 2010) + int(match.group(2))
            journal = match.group(3)
            add(f"{normalized_base}en/content/articlepdf/{year}/{journal}/{suffix}")
        return urls

    @staticmethod
    def _headless_browser_executable() -> str:
        """Locate an installed Edge/Chromium binary for hidden headless rendering only."""
        candidates = (
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        )
        for path in candidates:
            if Path(path).is_file():
                return path
        return ""

    def _wait_headless_slot(self, key: str) -> None:
        """Apply conservative Elsevier pacing before a hidden headless print job."""
        retrieval_cfg = (
            self.config.get("retrieval")
            if isinstance(self.config.get("retrieval"), dict) else {}
        )
        with self._request_lock:
            cooldown_until = self._domain_cooldown_until.get(key, 0.0)
            previous = self._last_request_at.get(key)
            min_interval = max(0.0, float(retrieval_cfg.get("domain_min_interval_seconds", 16.0)))
            jitter = max(0.0, float(retrieval_cfg.get("domain_jitter_seconds", 8.0)))
            wait = max(
                cooldown_until - time.monotonic(),
                (previous + min_interval + random.uniform(0.0, jitter) - time.monotonic())
                if previous is not None else 0.0,
            )
            self._last_request_at[key] = time.monotonic()
        if wait > 0:
            time.sleep(wait)

    @staticmethod
    def _jats_xml_to_print_html(content: str, title: str = "") -> str:
        """Convert a locally cached PMC/JATS XML article to clean printable HTML."""
        try:
            import xml.etree.ElementTree as ET
            root = ET.fromstring(content)
        except Exception:
            return ""
        def text_of(node) -> str:
            return " ".join("".join(node.itertext()).split())
        body = root.find(".//body")
        if body is None:
            return ""
        chunks: list[str] = []
        for sec in body.iter("sec"):
            t = sec.find("title")
            if t is not None:
                chunks.append(f"<h2>{escape(text_of(t))}</h2>")
        for p in body.iter("p"):
            txt = text_of(p)
            if txt:
                chunks.append(f"<p>{escape(txt)}</p>")
        head = root.find(".//front/article-meta/title-group/article-title")
        heading = title or (text_of(head) if head is not None else "Article")
        return f"<h1>{escape(heading)}</h1>" + "\n".join(chunks)

    @staticmethod
    def _clean_print_html(html_content: str, title: str = "", doi: str = "",
                          inline_images: bool = True, session: Any | None = None) -> str:
        """Build a clean self-contained printable HTML document from locally fetched markup."""
        content = str(html_content or "")
        if not content.strip():
            return ""
        if content.lstrip().startswith("<?xml") or "<article-meta" in content[:4000]:
            converted = LiteratureFetcher._jats_xml_to_print_html(content, title=title)
            if converted:
                content = converted
        # Best-effort inline image embedding for figures referenced in cached HTML.
        if inline_images and session is not None and "<img" in content.lower():
            def _replace(match: re.Match[str]) -> str:
                tag = match.group(0)
                src_match = re.search(r'src=["\']([^"\']+)["\']', tag, re.I)
                if not src_match:
                    return tag
                src = unescape(src_match.group(1))
                if src.startswith("data:"):
                    return tag
                try:
                    response = session.get(src, timeout=20, allow_redirects=True)
                    body = _response_content(response)
                    if int(response.status_code) == 200 and body[:4] in (b"\x89PNG", b"\xff\xd8\xff", b"GIF8"):
                        mime = "image/png" if body[:4] == b"\x89PNG" else "image/jpeg" if body[:4] == b"\xff\xd8\xff" else "image/gif"
                        data_uri = f"data:{mime};base64,{base64.b64encode(body).decode('ascii')}"
                        return re.sub(r'src=["\'][^"\']+["\']', f'src="{data_uri}"', tag, count=1, flags=re.I)
                except Exception:
                    pass
                return tag
            content = re.sub(r"<img\b[^>]*>", _replace, content, flags=re.I)
        meta = "".join(
            f'<meta name="{k}" content="{escape(v)}">' for k, v in (("citation_title", title), ("citation_doi", doi)) if v
        )
        title_tag = escape(title or doi or "Offline Article")
        header = (
            f'<header class="article-meta"><h1>{title_tag}</h1>'
            + (f'<p class="doi">DOI: {escape(doi)}</p>' if doi else "")
            + "</header>"
        )
        css = """
        @page { size: A4; margin: 18mm 16mm; }
        body { font-family: "Times New Roman", Georgia, serif; font-size: 10.5pt; line-height: 1.55; color: #111; }
        header.article-meta { border-bottom: 1px solid #333; margin-bottom: 14pt; padding-bottom: 8pt; }
        header.article-meta h1 { font-size: 15pt; line-height: 1.3; margin: 0 0 6pt 0; }
        .doi { font-size: 9pt; color: #444; margin: 0; }
        h2 { font-size: 12pt; margin: 14pt 0 6pt 0; }
        p { margin: 0 0 7pt 0; text-align: justify; }
        img { max-width: 100%; height: auto; display: block; margin: 10pt auto; }
        """
        return (
            f'<!doctype html><html><head><meta charset="utf-8">{meta}'
            f"<title>{title_tag}</title><style>{css}</style></head><body>{header}"
            f'<article id="body">{content}</article></body></html>'
        )

    def _render_html_to_pdf_offline(
        self,
        html_content: str,
        output_path: Path,
        *,
        title: str = "",
        doi: str = "",
        inline_images: bool = True,
        session: Any | None = None,
        playwright_factory: Any | None = None,
    ) -> Path:
        """Render locally fetched HTML/XML to PDF offline; never navigates to a publisher URL.

        Uses Playwright headless=True exclusively with page.set_content(); page.goto() is forbidden.
        Consumes 0 WebVPN PDF quota and opens no visible window.
        """
        clean_html = self._clean_print_html(
            html_content, title=title, doi=doi, inline_images=inline_images, session=session
        )
        if not clean_html:
            raise ValueError("empty clean printable HTML")
        factory = playwright_factory
        if factory is None:
            try:
                from playwright.sync_api import sync_playwright as factory
            except Exception as exc:
                raise RuntimeError("playwright unavailable") from exc
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        launch_kwargs: dict[str, Any] = {
            "headless": True,
            "args": ["--window-position=-32000,-32000", "--no-first-run", "--disable-sync"],
        }
        executable = self._headless_browser_executable()
        if executable:
            launch_kwargs["executable_path"] = executable
        with factory() as pw:
            browser = pw.chromium.launch(**launch_kwargs)
            try:
                page = browser.new_page()
                page.set_content(clean_html, wait_until="load")
                pdf_bytes = bytes(page.pdf(format="A4", print_background=True))
            finally:
                browser.close()
        if not pdf_bytes.startswith(b"%PDF-") or len(pdf_bytes) < 5_000:
            raise ValueError("offline HTML render did not produce a verified PDF")
        output_path.write_bytes(pdf_bytes)
        return output_path

    def _elsevier_headless_print_pdf(
        self,
        doi: str,
        *,
        landing_url: str | None = None,
        playwright_factory: Any | None = None,
        min_pdf_bytes: int = 50_000,
    ) -> tuple[bytes | None, list[str]]:
        """Opt-in, fully hidden headless rendering to PDF for Elsevier HTML (0 WebVPN PDF quota).

        Hard constraints enforced here:
        - headless=True is mandatory; visible windows/popups are never opened;
        - never attaches over CDP to a user's everyday browser/profile;
        - WebVPN cookies are injected from the configured VpnSession without logging values;
        - only a verified %PDF- artifact above min_pdf_bytes is returned.
        """
        retrieval_cfg = (
            self.config.get("retrieval")
            if isinstance(self.config.get("retrieval"), dict) else {}
        )
        if not bool(retrieval_cfg.get("enable_headless_print_pdf", False)):
            return None, []
        key = "publisher:elsevier"
        self._wait_headless_slot(key)
        pii = getattr(self, "_last_resolved_elsevier_pii", None) or self._find_elsevier_pii([doi])
        base = str(self.proxy_bases.get("elsevier") or "").rstrip("/") + "/"
        url = landing_url
        if not url and base.strip("/") and pii:
            url = f"{base}science/article/pii/{pii}"
        if not url:
            url = f"https://doi.org/{doi}"
        factory = playwright_factory
        if factory is None:
            try:
                from playwright.sync_api import sync_playwright as factory
            except Exception:
                return None, []
        launch_kwargs: dict[str, Any] = {
            "headless": True,
            "args": [
                "--window-position=-32000,-32000", "--no-first-run", "--disable-sync",
                "--disable-blink-features=AutomationControlled",
            ],
        }
        executable = str(retrieval_cfg.get("headless_browser_executable") or "") or self._headless_browser_executable()
        if executable:
            launch_kwargs["executable_path"] = executable
        pdf_bytes: bytes | None = None
        si_links: list[str] = []
        with factory() as pw:
            browser = pw.chromium.launch(**launch_kwargs)
            try:
                context = browser.new_context(
                    accept_downloads=True,
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
                    ),
                )
                context.add_init_script(
                    "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})"
                )
                cookies = []
                vpn_session = getattr(getattr(self, "vpn", None), "session", None)
                jar = getattr(vpn_session, "cookies", None)
                if jar is not None:
                    try:
                        nested = getattr(jar, "jar", None)
                        domains = getattr(jar, "_cookies", None)
                        if nested is not None:
                            for cookie in nested:
                                cookies.append({
                                    "name": cookie.name,
                                    "value": cookie.value,
                                    "domain": cookie.domain,
                                    "path": cookie.path or "/",
                                    "secure": bool(cookie.secure),
                                })
                        elif isinstance(domains, dict):
                            for domain, paths in domains.items():
                                for path_key, names in paths.items():
                                    for name, cookie in names.items():
                                        cookies.append({
                                            "name": name,
                                            "value": getattr(cookie, "value", ""),
                                            "domain": domain,
                                            "path": getattr(cookie, "path", None) or path_key or "/",
                                            "secure": bool(getattr(cookie, "secure", False)),
                                        })
                        else:
                            for cookie in jar:
                                if isinstance(cookie, str):
                                    cookies.append({
                                        "name": cookie,
                                        "value": jar.get(cookie, ""),
                                        "domain": ".libywn.ucas.ac.cn",
                                        "path": "/",
                                        "secure": True,
                                    })
                                else:
                                    cookies.append({
                                        "name": cookie.name,
                                        "value": cookie.value,
                                        "domain": cookie.domain,
                                        "path": cookie.path or "/",
                                        "secure": bool(cookie.secure),
                                    })
                    except Exception:
                        cookies = []
                if cookies:
                    context.add_cookies(cookies)
                page = context.new_page()
                page.goto(url, wait_until="domcontentloaded", timeout=60_000)
                page.wait_for_timeout(int(retrieval_cfg.get("headless_settle_ms", 8000)))
                scroll_step = int(retrieval_cfg.get("headless_scroll_step_px", 1200))
                total = min(int(page.evaluate("document.body ? document.body.scrollHeight : 0") or 0), 45000)
                for y in range(0, total + scroll_step, scroll_step):
                    page.evaluate("(y) => window.scrollTo(0, y)", y)
                    page.wait_for_timeout(120)
                page.evaluate("window.scrollTo(0, 0)")
                page.evaluate("""() => {
                    for (const sheet of Array.from(document.styleSheets)) {
                        try {
                            const rules = Array.from(sheet.cssRules || []);
                            for (let i = rules.length - 1; i >= 0; i--) {
                                if (rules[i].type === CSSRule.MEDIA_RULE && /print/i.test(rules[i].conditionText || '')) {
                                    sheet.deleteRule(i);
                                }
                            }
                        } catch (e) {}
                    }
                    for (const sel of ['header', 'footer', '#gh-cnt', '.Toolbar', '.TableOfContents',
                                       '.RelatedContent', '.RecommendedArticles', '#onetrust-consent-sdk']) {
                        document.querySelectorAll(sel).forEach(el => el.style.display = 'none');
                    }
                }""")
                si_links = list(page.evaluate(
                    "Array.from(document.querySelectorAll('a[href]')).map(a => a.href)"
                    ".filter(h => /mmc|ars\\.els-cdn\\.com/i.test(h))"
                ) or [])
                pdf_bytes = bytes(page.pdf(
                    print_background=True,
                    prefer_css_page_size=True,
                    margin={"top": "0.4in", "bottom": "0.4in", "left": "0.4in", "right": "0.4in"},
                ))
            finally:
                browser.close()
        if not pdf_bytes or not pdf_bytes.startswith(b"%PDF-") or len(pdf_bytes) < min_pdf_bytes:
            with self._request_lock:
                fails = self._consecutive_429.get(key, 0) + 1
                self._consecutive_429[key] = fails
                if fails >= int(retrieval_cfg.get("consecutive_429_max_fails", 3)):
                    self._domain_cooldown_until[key] = time.monotonic() + float(
                        retrieval_cfg.get("consecutive_429_cooldown_seconds", 60.0)
                    )
            return None, si_links
        with self._request_lock:
            self._consecutive_429[key] = 0
        return pdf_bytes, si_links

    def _discover_webvpn_proxy_base(self, publisher: str) -> str:
        """Resolve a publisher's current WebVPN prefix over plain HTTP (chem-literature parity).

        Uses the UCAS resource visit endpoint and the authenticated HTTP session only;
        no browser or CDP session is launched.
        """
        rid = WEBVPN_RESOURCE_MAP.get(str(publisher or "").casefold())
        session = getattr(self.vpn, "session", None)
        if not rid or session is None:
            return ""
        visit = f"https://libywn.ucas.ac.cn/user/resource/visit?id={rid}"
        try:
            response = self._get(session, visit)
            final_url = str(getattr(response, "url", "") or "")
            match = re.search(r"https?://libywn\.ucas\.ac\.cn/(https?)/([^/]+)/", final_url, re.I)
            if match:
                base = f"https://libywn.ucas.ac.cn/{match.group(1).lower()}/{match.group(2)}/"
                self.proxy_bases[publisher.casefold()] = base
                return base
        except Exception:
            pass
        return ""

    def _webvpn_download(self, doi: str) -> tuple[bytes | None, str, list[str]]:
        authenticated = getattr(self, "_webvpn_authenticated", None)
        if authenticated is None:
            try:
                authenticated = self.vpn.ensure_authenticated()
            except Exception:
                authenticated = False
            self._webvpn_authenticated = bool(authenticated)
        if not authenticated:
            auth_state = getattr(self.vpn, "auth_state", "ACCESS_FAILED")
            return None, "AUTH_EXPIRED" if auth_state == "AUTH_EXPIRED" else "ACCESS_FAILED", []
        session = getattr(self.vpn, "session", None)
        if session is None:
            return None, "ACCESS_FAILED", []
        publisher = identify_publisher(doi)
        self._last_webvpn_si_urls = []
        bases = self.proxy_bases
        base = str(bases.get(publisher) or "").rstrip("/") + "/"
        candidates: list[str] = []
        if publisher == "rsc" and base != "/":
            landing = f"{base}doi/{doi}"
            response_url, response_html = "", ""
            try:
                response = self._get(session, landing)
                if is_webvpn_login_response(response):
                    return None, "AUTH_EXPIRED", []
                response_url, response_html = str(getattr(response, "url", "") or ""), _response_html(response)
                self._last_webvpn_si_urls.extend(_extract_si_links(response_html, response_url or landing))
            except Exception:
                pass
            candidates.extend(self._build_rsc_webvpn_candidate_urls(
                base=base, clean_doi=doi, landing_url=landing,
                response_url=response_url, response_html=response_html,
            ))
        else:
            candidates.extend(self._build_publisher_candidates(doi))
        pii = getattr(self, "_last_resolved_elsevier_pii", None) or ""
        landing_html = ""
        landing_url_used = ""
        if publisher == "elsevier" and base != "/" and (pii or doi.lower().startswith("10.1016/")):
            if not pii:
                pii = self._find_elsevier_pii([doi])
            landing = f"{base}science/article/pii/{pii}" if pii else f"{base}doi/{doi}"
            try:
                landing_resp = self._get(session, landing)
                if int(getattr(landing_resp, "status_code", 0) or 0) == 200:
                    landing_html = _response_html(landing_resp)
                    landing_url_used = str(getattr(landing_resp, "url", "") or landing)
                    self._last_webvpn_si_urls.extend(_extract_si_links(landing_html, landing_url_used))
                    candidates.extend(_elsevier_pdf_urls_from_html(landing_html, base, pii))
            except Exception:
                pass
        candidates = list(dict.fromkeys(candidates))
        # Optional PNAS route can be configured without inventing UCAS opaque route tokens.
        for url in candidates:
            try:
                response = self._get(session, url)
                if is_webvpn_login_response(response):
                    return None, "AUTH_EXPIRED", candidates
                status = int(response.status_code)
                if status == 401:
                    return None, "AUTH_EXPIRED", candidates
                if status == 200:
                    body = _response_content(response)
                    if is_valid_pdf(body, self.min_pdf_bytes):
                        return body, "OK", candidates
            except Exception:
                continue
        refreshed_base = self._discover_webvpn_proxy_base(publisher)
        if refreshed_base and refreshed_base.rstrip("/") != base.rstrip("/"):
            retry_urls = [f"{refreshed_base}doi/pdf/{doi}"]
            if pii:
                retry_urls.append(f"{refreshed_base}science/article/pii/{pii}/pdfft")
            for url in retry_urls:
                try:
                    response = self._get(session, url)
                    if int(response.status_code) == 200 and is_valid_pdf(_response_content(response), self.min_pdf_bytes):
                        return _response_content(response), "OK", candidates + retry_urls
                except Exception:
                    continue
        retrieval_cfg = (
            self.config.get("retrieval")
            if isinstance(self.config.get("retrieval"), dict) else {}
        )
        if publisher == "elsevier" and bool(retrieval_cfg.get("enable_offline_html_pdf", True)):
            html_text, html_state, _ = self._webvpn_fetch_html(doi)
            if html_text and html_state == "OK":
                try:
                    with tempfile.TemporaryDirectory() as tmp_dir:
                        rendered = self._render_html_to_pdf_offline(
                            html_text, Path(tmp_dir) / f"{_slug(doi)}.pdf",
                            title=doi, doi=doi, inline_images=True, session=session,
                        )
                        rendered_bytes = rendered.read_bytes()
                    if rendered_bytes.startswith(b"%PDF-") and len(rendered_bytes) >= 50_000:
                        return rendered_bytes, "Tier2_Offline_HTML_to_PDF", candidates
                except Exception:
                    pass
        if publisher == "elsevier":
            printed, printed_si = self._elsevier_headless_print_pdf(doi)
            if printed_si:
                self._last_webvpn_si_urls.extend(printed_si)
            if printed:
                return printed, "Tier2_Headless_Print", candidates
        return None, "ACCESS_FAILED", candidates

    def _cached_result(
        self, doi: str, output_dir: Path, *, require_pdf: bool, html_only: bool = False,
    ) -> FetchResult | None:
        directories: list[Path] = []
        for directory in (output_dir, self.cache_dir):
            if directory is not None and directory not in directories:
                directories.append(directory)
        stem = _slug(doi)
        for directory in ([] if html_only else directories):
            pdf_path = directory / f"{stem}.pdf"
            if pdf_path.is_file():
                try:
                    if is_valid_pdf(pdf_path.read_bytes(), self.min_pdf_bytes):
                        return FetchResult(
                            doi=doi, main_status=MainFetchStatus.OK,
                            main_pdf_path=str(pdf_path), method_used="Local_Cache",
                        )
                except OSError:
                    continue
        if not require_pdf and not html_only:
            for directory in directories:
                xml_path = directory / f"{stem}.pmc.xml"
                if xml_path.is_file() and is_valid_pmc_xml(xml_path):
                    return FetchResult(
                        doi=doi, main_status=MainFetchStatus.OK,
                        main_xml_path=str(xml_path), method_used="Local_Cache",
                    )
            for directory in directories:
                html_path = directory / f"{stem}.article.html"
                try:
                    if html_path.is_file() and is_valid_article_html(html_path.read_bytes()):
                        return FetchResult(
                            doi=doi, main_status=MainFetchStatus.OK,
                            main_html_path=str(html_path), method_used="Local_Cache",
                        )
                except OSError:
                    continue
        return None

    def fetch(
        self,
        doi: str,
        output_dir: str | Path,
        *,
        paper: PaperRecord | None = None,
        include_si: bool = True,
        require_pdf: bool = False,
        allow_vpn_pdf: bool = False,
        oa_only: bool = False,
        max_vpn_downloads: int | None = None,
        cdp_html: bool = False,
        save_figures: bool = False,
        html_only: bool = False,
    ) -> FetchResult:
        """Acquire cache, OA/PMC, public HTML, then WebVPN HTML; PDF is opt-in."""
        clean_doi = normalize_doi(doi)
        self.last_headless_diagnostics = []
        self._last_html_failure_reason = None
        if not clean_doi or "/" not in clean_doi:
            return FetchResult(
                doi=clean_doi or str(doi),
                main_status=MainFetchStatus.ACCESS_FAILED,
                error_reason="invalid_or_missing_doi",
            )

        target_dir = Path(output_dir).expanduser()
        target_dir.mkdir(parents=True, exist_ok=True)
        storage_dir = self.cache_dir or target_dir
        storage_dir.mkdir(parents=True, exist_ok=True)
        self.last_xml_path = None
        self._last_webvpn_si_urls = []
        self._pending_pmc_xml = None
        self._webvpn_authenticated = None
        self._last_resolved_elsevier_pii = None
        self._elsevier_pii_lookup_doi = None
        self._last_mendeley_dataset_refs = []
        self._last_mendeley_file_names = {}

        cached = None if html_only else self._cached_result(
            clean_doi, target_dir, require_pdf=require_pdf, html_only=html_only,
        )
        if cached is not None:
            return cached

        vpn_cfg = self.config.get("vpn") if isinstance(self.config.get("vpn"), dict) else {}
        quota_limit = vpn_cfg.get("daily_limit", 10) if max_vpn_downloads is None else max_vpn_downloads
        quota_path = vpn_cfg.get("quota_file") or "runs/vpn_quota.json"
        quota_ledger: VpnQuotaLedger | None = None

        def get_quota_ledger() -> VpnQuotaLedger:
            nonlocal quota_ledger
            if quota_ledger is None:
                quota_ledger = VpnQuotaLedger(quota_path, int(quota_limit))
            return quota_ledger

        if max_vpn_downloads is not None and int(max_vpn_downloads) < 0:
            raise ValueError("--max-vpn-downloads must be zero or greater")

        # html_only is used by publisher diagnostics: it must not query PMC XML,
        # probe OA PDF URLs, reuse a cached PDF, or enter any PDF download route.
        # Prefer Elsevier's official XML API before PMC/OA discovery, publisher HTML or PDF.
        if not html_only and not require_pdf:
            elsevier_result = self._fetch_elsevier_api_xml(clean_doi, storage_dir)
            if elsevier_result is not None:
                return elsevier_result

        oa_candidates = [] if html_only else self._oa_urls(clean_doi, paper)
        if not html_only:
            self._write_pending_xml(storage_dir, clean_doi)
        if self.last_xml_path and not require_pdf and not html_only:
            si_paths, si_attempted = self._download_si_files(
                clean_doi, [], storage_dir, get_quota_ledger, include_vpn=False,
            ) if include_si else ([], False)
            si_status = (
                SIFetchStatus.OK if si_paths else
                SIFetchStatus.ACCESS_FAILED if si_attempted else SIFetchStatus.NOT_FOUND
            )
            return FetchResult(
                doi=clean_doi, main_status=MainFetchStatus.OK,
                si_status=si_status, si_paths=si_paths,
                main_xml_path=self.last_xml_path, method_used="Tier1_PMC_XML",
            )

        main_bytes: bytes | None = None
        method = ""
        tried_urls: list[str] = []
        oa_index = 0
        seen_oa_urls: set[str] = set()
        while not html_only and oa_index < len(oa_candidates):
            url = oa_candidates[oa_index]
            oa_index += 1
            if url in seen_oa_urls:
                continue
            seen_oa_urls.add(url)
            tried_urls.append(url)
            try:
                response = self._get(self.session, url)
                status_code = int(getattr(response, "status_code", 0) or 0)
                body = _response_content(response)
                if status_code == 200 and is_valid_pdf(body, self.min_pdf_bytes):
                    main_bytes, method = body, "Tier1_OA"
                    break
                if status_code == 200:
                    archive_pdf = self._extract_pdf_from_pmc_archive(body)
                    if archive_pdf is not None:
                        main_bytes, method = archive_pdf, "Tier1_PMC_OA_Archive"
                        break

                if status_code == 403 or (
                    status_code == 200 and _is_cloudflare_challenge_html(_response_html(response))
                ):
                    curl_session = self._curl_cffi_session()
                    if curl_session is not None:
                        curl_response = self._get(
                            curl_session, url, headers=self._browser_headers(url),
                        )
                        curl_body = _response_content(curl_response)
                        if (
                            int(getattr(curl_response, "status_code", 0) or 0) == 200
                            and is_valid_pdf(curl_body, self.min_pdf_bytes)
                        ):
                            main_bytes, method = curl_body, "Tier1_OA_curl_cffi"
                            break

                # PMC /pdf/ can return a small HTML/JS challenge with HTTP 200.
                pmcid = self._pmcid_from_text(url)
                if pmcid and (
                    status_code in (401, 403, 429)
                    or not is_valid_pdf(body, self.min_pdf_bytes)
                ):
                    dynamic_candidates: list[str] = []
                    self._pmc_oa_package_urls(pmcid, dynamic_candidates)
                    dynamic_candidates.extend(self._europe_pmc_pdf_urls(pmcid))
                    new_candidates = [
                        candidate for candidate in dynamic_candidates
                        if candidate not in seen_oa_urls and candidate not in oa_candidates
                    ]
                    if new_candidates:
                        oa_candidates[oa_index:oa_index] = new_candidates
            except Exception:
                continue

        html_path: Path | None = None
        figure_dir: Path | None = None
        saved_figures_dir: str | None = None
        vpn_candidates: list[str] = []
        vpn_state = "ACCESS_FAILED"
        vpn_pdf_allowed = bool(allow_vpn_pdf or require_pdf)

        # Public publisher HTML is a free, headless Tier 1 route. It precedes WebVPN HTML.
        if main_bytes is None and not require_pdf:
            try:
                article_html, public_state, public_candidates = self._fetch_public_article_html(
                    clean_doi, paper,
                )
            except Exception:
                article_html, public_state, public_candidates = None, "ACCESS_FAILED", []
            vpn_state = public_state
            if article_html is not None and is_valid_article_html(article_html):
                self._remember_mendeley_dataset_refs(article_html)
                html_path = storage_dir / f"{_slug(clean_doi)}.article.html"
                html_path.write_text(article_html, encoding="utf-8")
                si_candidates = _as_urls(paper.si_urls) if paper is not None else []
                si_candidates.extend(self._last_webvpn_si_urls)
                si_paths, si_attempted = self._download_si_files(
                    clean_doi, si_candidates, storage_dir, get_quota_ledger,
                    include_vpn=include_si and vpn_pdf_allowed and not oa_only,
                ) if include_si else ([], False)
                si_status = (
                    SIFetchStatus.OK if si_paths else
                    SIFetchStatus.ACCESS_FAILED if si_attempted else SIFetchStatus.NOT_FOUND
                )
                return FetchResult(
                    doi=clean_doi, main_status=MainFetchStatus.OK, si_status=si_status,
                    si_paths=si_paths, main_xml_path=self.last_xml_path,
                    main_html_path=str(html_path), method_used="Tier1_OA_HTML",
                    error_reason=None,
                )

        if main_bytes is None and not oa_only and not require_pdf:
            try:
                article_html, html_state, html_candidates = self._webvpn_fetch_html(clean_doi, paper)
            except Exception:
                article_html, html_state, html_candidates = None, "ACCESS_FAILED", []
            vpn_state = html_state
            method = "Tier2_WebVPN_HTML" if article_html is not None else ""
            if article_html is None and self.enable_headless_html:
                # Independent Playwright session: headless=True, new context, no Edge/CDP.
                headless_candidates = list(dict.fromkeys(
                    list(html_candidates or [])
                    + list(public_candidates or [])
                    + self._build_public_html_candidates(clean_doi, paper)
                    + self._build_publisher_html_candidates(clean_doi, paper)
                    + [f"https://doi.org/{clean_doi}"]
                ))
                try:
                    rendered_html, rendered_url = self.headless_reader.read_article(
                        headless_candidates, vpn_session=self.vpn, timeout=self.timeout,
                    )
                except Exception:
                    rendered_html, rendered_url = None, None
                self.last_headless_diagnostics = list(
                    getattr(self.headless_reader, "last_diagnostics", []) or []
                )
                headless_reason = self._headless_failure_reason()
                if headless_reason:
                    self._last_html_failure_reason = headless_reason
                if rendered_html and is_valid_article_html(rendered_html):
                    self._remember_mendeley_dataset_refs(rendered_html)
                    article_html = rendered_html
                    html_path = storage_dir / f"{_slug(clean_doi)}.article.html"
                    html_path.write_text(article_html, encoding="utf-8")
                    effective_url = str(rendered_url or (headless_candidates[0] if headless_candidates else ""))
                    self._last_webvpn_si_urls.extend(_extract_si_links(article_html, effective_url))
                    self._last_webvpn_si_urls = list(dict.fromkeys(self._last_webvpn_si_urls))
                    vpn_state = "OK"
                    method = "Tier2_Headless_HTML"

            # Legacy flags remain parseable, but never attach to a visible browser.
            if article_html is not None and is_valid_article_html(article_html):
                self._remember_mendeley_dataset_refs(article_html)
                if html_path is None:
                    html_path = storage_dir / f"{_slug(clean_doi)}.article.html"
                    html_path.write_text(article_html, encoding="utf-8")
                elif not html_path.is_file():
                    html_path.write_text(article_html, encoding="utf-8")

                si_candidates = _as_urls(paper.si_urls) if paper is not None else []
                si_candidates.extend(self._last_webvpn_si_urls)
                si_paths, si_attempted = self._download_si_files(
                    clean_doi, si_candidates, storage_dir, get_quota_ledger,
                    include_vpn=include_si and vpn_pdf_allowed,
                ) if include_si else ([], False)
                si_status = (
                    SIFetchStatus.OK if si_paths else
                    SIFetchStatus.ACCESS_FAILED if si_attempted else SIFetchStatus.NOT_FOUND
                )
                return FetchResult(
                    doi=clean_doi, main_status=MainFetchStatus.OK, si_status=si_status,
                    si_paths=si_paths, main_xml_path=self.last_xml_path,
                    main_html_path=str(html_path), method_used=method or "Tier2_WebVPN_HTML",
                    figures_dir=saved_figures_dir,
                    error_reason=None,
                )

        if main_bytes is None and not oa_only and vpn_pdf_allowed:
            # This is the only main-text WebVPN PDF gate; the default path never enters it.
            try:
                ledger = get_quota_ledger()
                if ledger.remaining() <= 0:
                    return FetchResult(
                        doi=clean_doi, main_status=MainFetchStatus.ACCESS_FAILED,
                        main_xml_path=self.last_xml_path,
                        error_reason="vpn_daily_quota_exceeded",
                    )
                reservation_day = ledger.reserve_attempt()
            except Exception:
                return FetchResult(
                    doi=clean_doi, main_status=MainFetchStatus.ACCESS_FAILED,
                    main_xml_path=self.last_xml_path,
                    error_reason="vpn_quota_ledger_unavailable",
                )
            if reservation_day is None:
                return FetchResult(
                    doi=clean_doi, main_status=MainFetchStatus.ACCESS_FAILED,
                    main_xml_path=self.last_xml_path,
                    error_reason="vpn_daily_quota_exceeded",
                )
            try:
                main_bytes, vpn_state, vpn_candidates = self._webvpn_download(clean_doi)
            except Exception:
                main_bytes, vpn_state, vpn_candidates = None, "ACCESS_FAILED", []
            if main_bytes is not None and is_valid_pdf(main_bytes, self.min_pdf_bytes):
                method = "Tier2_UCAS_WebVPN"
                try:
                    ledger.record_success(reservation_day)
                except Exception:
                    return FetchResult(
                        doi=clean_doi, main_status=MainFetchStatus.ACCESS_FAILED,
                        main_xml_path=self.last_xml_path,
                        error_reason="vpn_quota_ledger_unavailable",
                    )

        # Visible Edge/CDP fallbacks are intentionally disabled. Rendering is headless-only.

        if main_bytes is None:
            status = (
                MainFetchStatus.AUTH_EXPIRED
                if vpn_state == "AUTH_EXPIRED"
                else MainFetchStatus.ACCESS_FAILED
            )
            detail = (
                "oa_only_html_unavailable" if oa_only else
                (self._headless_failure_reason() or self._last_html_failure_reason
                 or "html_paywall_or_unsupported_route") if not vpn_pdf_allowed else
                "no_verified_pdf_downloaded"
            )
            if self.last_xml_path:
                detail += f"; PMC XML saved separately at {self.last_xml_path}"
            return FetchResult(
                doi=clean_doi, main_status=status, si_status=SIFetchStatus.NOT_FOUND,
                main_xml_path=self.last_xml_path, method_used=NOT_REPORTED,
                error_reason=detail,
            )

        main_path = storage_dir / f"{_slug(clean_doi)}.pdf"
        main_path.write_bytes(main_bytes)
        si_candidates = _as_urls(paper.si_urls) if paper is not None else []
        si_candidates.extend(self._last_webvpn_si_urls)
        si_candidates.extend(url for url in tried_urls if any(
            marker in url.lower() for marker in ("suppinfo", "supporting", "supplement")
        ))
        landing_pages = _as_urls(paper.urls) if paper is not None else []
        landing_pages.append(f"https://doi.org/{clean_doi}")
        for url in (list(dict.fromkeys(landing_pages)) if include_si else []):
            if "pdf" in url.lower():
                continue
            try:
                response = self._get(self.session, url)
                if int(response.status_code) == 200 and not is_webvpn_login_response(response):
                    si_candidates.extend(_extract_si_links(
                        _response_html(response), str(getattr(response, "url", url))
                    ))
                    if si_candidates:
                        break
            except Exception:
                continue
        si_paths, si_attempted = self._download_si_files(
            clean_doi, si_candidates, storage_dir, get_quota_ledger,
            include_vpn=include_si and vpn_pdf_allowed and not oa_only,
        ) if include_si else ([], False)
        si_status = (
            SIFetchStatus.OK if si_paths else
            SIFetchStatus.ACCESS_FAILED if si_attempted else SIFetchStatus.NOT_FOUND
        )
        return FetchResult(
            doi=clean_doi, main_status=MainFetchStatus.OK, si_status=si_status,
            main_pdf_path=str(main_path), si_paths=si_paths, method_used=method,
            main_xml_path=self.last_xml_path, error_reason=None,
        )

def fetch_paper(doi: str, output_dir: str | Path, **kwargs: Any) -> FetchResult:
    """Convenience wrapper around LiteratureFetcher.fetch()."""
    options = kwargs.pop("fetcher_options", {})
    return LiteratureFetcher(**options).fetch(doi, output_dir, **kwargs)

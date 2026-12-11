"""Fail-closed three-tier article and supporting-information acquisition."""
from __future__ import annotations

import json
import os
import re
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import quote, urljoin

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
}
DOI_PUBLISHERS = (
    ("10.1039/", "rsc"), ("10.1021/", "acs"), ("10.1002/", "wiley"),
    ("10.1007/", "springer"), ("10.1038/", "nature"), ("10.1016/", "elsevier"),
    ("10.1126/", "science"), ("10.1073/", "pnas"),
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


class VpnQuotaLedger:
    """A small process-safe UTC-day ledger; each WebVPN attempt consumes one slot."""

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
            attempted, successful = entry, 0
        elif isinstance(entry, Mapping):
            attempted = int(entry.get("attempted", entry.get("used", 0)) or 0)
            successful = int(entry.get("successful", 0) or 0)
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
            "used": attempted,
            "attempted": attempted,
            "successful": successful,
            "limit": self.daily_limit,
        }

    def reserve_attempt(self) -> str | None:
        """Atomically reserve a slot before authentication or a WebVPN download."""
        day = self.today_key()
        with self._locked():
            payload = self._read_unlocked()
            attempted, successful = self._counts(payload, day)
            if attempted >= self.daily_limit:
                return None
            payload[day] = {"attempted": attempted + 1, "successful": successful}
            self._write_unlocked(payload)
        return day

    def record_success(self, day: str) -> None:
        with self._locked():
            payload = self._read_unlocked()
            attempted, successful = self._counts(payload, day)
            if attempted < 1:
                raise ValueError(f"cannot record an unreserved VPN success for {day}")
            payload[day] = {"attempted": attempted, "successful": successful + 1}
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


def _extract_si_links(html: str, base_url: str) -> list[str]:
    links: list[str] = []
    pattern = r"(?:href|content)=[\"']([^\"']+)[\"']"
    for raw in re.findall(pattern, html, re.I):
        lowered = raw.lower()
        if any(term in lowered for term in ("suppinfo", "supporting", "supplement", "si.pdf", "supplementary")):
            resolved = urljoin(base_url, unescape(raw))
            if resolved.startswith("http") and resolved not in links:
                links.append(resolved)
    return links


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
    """Open-access first, UCAS WebVPN second, optional existing-Edge CDP third."""

    def __init__(
        self,
        *,
        config: Mapping[str, Any] | None = None,
        session: Any | None = None,
        vpn_session: VpnSession | Any | None = None,
        edge_cdp_fallback: Callable[[str, list[str]], bytes | None] | None = None,
        min_pdf_bytes: int = 200_000,
        timeout: float = 35,
    ) -> None:
        self.config = dict(config or {})
        self.session = session or create_http_session()
        vpn_cfg = self.config.get("vpn") if isinstance(self.config.get("vpn"), dict) else {}
        self.vpn = vpn_session or VpnSession(vpn_cfg)
        self.edge_cdp_fallback = edge_cdp_fallback
        self.min_pdf_bytes = max(8, int(min_pdf_bytes))
        self.timeout = timeout
        configured_bases = self.config.get("proxy_bases") or {}
        self.proxy_bases = {**PROXY_BASES, **(configured_bases if isinstance(configured_bases, dict) else {})}
        retrieval_cfg = self.config.get("retrieval") if isinstance(self.config.get("retrieval"), dict) else {}
        cache_dir = retrieval_cfg.get("cache_dir") or self.config.get("cache_dir")
        self.cache_dir = Path(cache_dir).expanduser() if cache_dir else None
        self.last_xml_path: str | None = None
        self._last_webvpn_si_urls: list[str] = []

    def _get(self, session: Any, url: str, *, params: Mapping[str, Any] | None = None) -> Any:
        return session.get(url, params=params, timeout=self.timeout, allow_redirects=True)

    def _oa_urls(self, doi: str, paper: PaperRecord | None = None) -> list[str]:
        candidates: list[str] = []
        if paper is not None:
            candidates.extend(_as_urls(paper.open_access_pdf))
            candidates.extend(_as_urls(paper.urls))
        if identify_publisher(doi) == "pnas":
            candidates.append(f"https://www.pnas.org/doi/pdf/{doi}")
        email = self.config.get("unpaywall_email") or os.getenv("UNPAYWALL_EMAIL") or os.getenv("FIND_PROBLEM_CONTACT_EMAIL")
        if email:
            try:
                response = self._get(self.session, f"https://api.unpaywall.org/v2/{quote(doi, safe='/')}",
                                     params={"email": email})
                if int(response.status_code) == 200:
                    best = response.json().get("best_oa_location") or {}
                    for location in [best] + (response.json().get("oa_locations") or []):
                        for key in ("url_for_pdf", "url"):
                            value = location.get(key)
                            if isinstance(value, str) and value.startswith("http"):
                                candidates.append(value)
            except Exception:
                pass
        pmcid = None
        europe_pmc_failed = False
        try:
            response = self.session.get(
                "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
                params={"query": f"EXT_ID:{doi}", "format": "json", "resultType": "core", "pageSize": 5},
                timeout=self.timeout,
            )
            if int(response.status_code) == 200:
                items = (response.json().get("resultList") or {}).get("result") or []
                if items:
                    item = items[0]
                    pmcid = item.get("pmcid")
                    for full in ((item.get("fullTextUrlList") or {}).get("fullTextUrl") or []):
                        url = full.get("url")
                        if isinstance(url, str) and url.startswith("http"):
                            candidates.append(url)
            else:
                europe_pmc_failed = True
        except Exception:
            europe_pmc_failed = True
        if pmcid:
            clean_pmcid = str(pmcid).upper()
            candidates.extend([
                f"https://pmc.ncbi.nlm.nih.gov/articles/{clean_pmcid}/pdf/",
                f"https://www.ncbi.nlm.nih.gov/pmc/articles/{clean_pmcid}/pdf/",
            ])
            if not self._save_pmc_xml(clean_pmcid):
                europe_pmc_failed = True
            self._pmc_oa_package_urls(clean_pmcid, candidates)
        if europe_pmc_failed:
            self._fetch_ncbi_pmc_xml_by_doi(doi)
        # OpenAlex is a second independent OA metadata resolver.
        try:
            response = self.session.get(
                f"https://api.openalex.org/works/https://doi.org/{quote(doi, safe='/')}",
                timeout=self.timeout,
            )
            if int(response.status_code) == 200:
                data = response.json()
                locations = data.get("locations") or []
                best = data.get("best_oa_location") or {}
                for location in [best] + locations:
                    url = location.get("pdf_url")
                    if isinstance(url, str) and url.startswith("http"):
                        candidates.append(url)
        except Exception:
            pass
        unique: list[str] = []
        for url in candidates:
            if url not in unique:
                unique.append(url)
        return unique

    def _save_pmc_xml(self, pmcid: str) -> bool:
        try:
            response = self.session.get(
                f"https://www.ebi.ac.uk/europepmc/webservices/rest/{quote(pmcid)}/fullTextXML",
                timeout=self.timeout,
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
            search = self.session.get(
                "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi",
                params={"db": "pmc", "term": f'"{doi}"[AID]', "retmode": "json"},
                timeout=self.timeout,
            )
            if int(search.status_code) != 200:
                return False
            ids = (search.json().get("esearchresult") or {}).get("idlist") or []
            if not ids:
                return False
            fetched = self.session.get(
                "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi",
                params={"db": "pmc", "id": str(ids[0]), "retmode": "xml"},
                timeout=self.timeout,
            )
            body = _response_content(fetched)
            if int(fetched.status_code) == 200 and is_valid_pmc_xml(body):
                self._pending_pmc_xml = body
                return True
        except Exception:
            return False
        return False

    def _pmc_oa_package_urls(self, pmcid: str, candidates: list[str]) -> None:
        """Resolve the PMC Open Access service package without treating XML/tar as a PDF."""
        try:
            response = self.session.get(
                "https://www.ncbi.nlm.nih.gov/pmc/utils/oa/oa.fcgi",
                params={"id": pmcid}, timeout=self.timeout,
            )
            if int(response.status_code) != 200:
                return
            xml = _response_html(response)
            for url in re.findall(r"href=[\"']([^\"']+)[\"']", xml, re.I):
                value = unescape(url)
                if value.lower().endswith(".pdf"):
                    candidates.append(value)
        except Exception:
            return

    def _write_pending_xml(self, output_dir: Path, doi: str) -> None:
        body = getattr(self, "_pending_pmc_xml", None)
        if body and is_valid_pmc_xml(body):
            output_dir.mkdir(parents=True, exist_ok=True)
            target = output_dir / f"{_slug(doi)}.pmc.xml"
            target.write_bytes(body)
            self.last_xml_path = str(target)
            self._pending_pmc_xml = None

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

    def _webvpn_download(self, doi: str) -> tuple[bytes | None, str, list[str]]:
        try:
            authenticated = self.vpn.ensure_authenticated()
        except Exception:
            authenticated = False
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
        return None, "ACCESS_FAILED", candidates

    def _cached_result(
        self, doi: str, output_dir: Path, *, require_pdf: bool,
    ) -> FetchResult | None:
        directories: list[Path] = []
        for directory in (output_dir, self.cache_dir):
            if directory is not None and directory not in directories:
                directories.append(directory)
        stem = _slug(doi)
        for directory in directories:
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
        if not require_pdf:
            for directory in directories:
                xml_path = directory / f"{stem}.pmc.xml"
                if xml_path.is_file() and is_valid_pmc_xml(xml_path):
                    return FetchResult(
                        doi=doi, main_status=MainFetchStatus.OK,
                        main_xml_path=str(xml_path), method_used="Local_Cache",
                    )
        return None

    def fetch(
        self,
        doi: str,
        output_dir: str | Path,
        *,
        paper: PaperRecord | None = None,
        include_si: bool = True,
        require_pdf: bool = False,
        oa_only: bool = False,
        max_vpn_downloads: int | None = None,
    ) -> FetchResult:
        """Acquire a verified main source while honoring local cache and the daily VPN quota."""
        clean_doi = normalize_doi(doi)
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

        cached = self._cached_result(clean_doi, target_dir, require_pdf=require_pdf)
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

        oa_candidates = self._oa_urls(clean_doi, paper)
        self._write_pending_xml(storage_dir, clean_doi)
        if self.last_xml_path and not require_pdf:
            return FetchResult(
                doi=clean_doi, main_status=MainFetchStatus.OK,
                si_status=SIFetchStatus.NOT_FOUND, main_xml_path=self.last_xml_path,
                method_used="Tier1_PMC_XML",
            )

        main_bytes: bytes | None = None
        method = ""
        tried_urls: list[str] = []
        for url in oa_candidates:
            tried_urls.append(url)
            try:
                response = self._get(self.session, url)
                body = _response_content(response)
                if int(response.status_code) == 200 and is_valid_pdf(body, self.min_pdf_bytes):
                    main_bytes, method = body, "Tier1_OA"
                    break
            except Exception:
                continue

        vpn_candidates: list[str] = []
        vpn_state = "ACCESS_FAILED"
        if main_bytes is None and not oa_only:
            try:
                ledger = get_quota_ledger()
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
            if main_bytes is not None:
                method = "Tier2_UCAS_WebVPN"
                try:
                    ledger.record_success(reservation_day)
                except Exception:
                    pass

        if main_bytes is None and not oa_only and self.edge_cdp_fallback is not None:
            candidate_urls = list(dict.fromkeys(
                oa_candidates + vpn_candidates + self._build_publisher_candidates(clean_doi)
                + [f"https://doi.org/{clean_doi}"]
            ))
            try:
                browser_bytes = self.edge_cdp_fallback(clean_doi, candidate_urls)
            except Exception:
                browser_bytes = None
            if is_valid_pdf(browser_bytes, self.min_pdf_bytes):
                main_bytes, method = bytes(browser_bytes), "Tier3_Edge_CDP"

        if main_bytes is None:
            status = (
                MainFetchStatus.AUTH_EXPIRED
                if vpn_state == "AUTH_EXPIRED"
                else MainFetchStatus.ACCESS_FAILED
            )
            detail = "oa_only_no_verified_pdf" if oa_only else "no_verified_pdf_downloaded"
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
        si_candidates = list(dict.fromkeys(si_candidates))
        si_paths: list[str] = []
        si_attempted = False
        if include_si:
            download_sessions: list[tuple[Any, bool]] = [(self.session, False)]
            vpn_http = getattr(self.vpn, "session", None)
            if not oa_only and vpn_http is not None and getattr(self.vpn, "auth_state", "") == "HEALTHY":
                download_sessions.append((vpn_http, True))
            quota_exhausted_for_si = False
            for index, url in enumerate(si_candidates, start=1):
                si_attempted = True
                for download_session, is_vpn in download_sessions:
                    if is_vpn:
                        try:
                            reservation_day = get_quota_ledger().reserve_attempt()
                        except Exception:
                            quota_exhausted_for_si = True
                            break
                        if reservation_day is None:
                            quota_exhausted_for_si = True
                            break
                    else:
                        reservation_day = None
                    try:
                        response = self._get(download_session, url)
                        body = _response_content(response)
                        if int(response.status_code) == 200 and is_valid_pdf(body, self.min_pdf_bytes):
                            if is_vpn and reservation_day is not None:
                                try:
                                    get_quota_ledger().record_success(reservation_day)
                                except Exception:
                                    pass
                            si_path = storage_dir / f"{_slug(clean_doi)}_SI_{index}.pdf"
                            si_path.write_bytes(body)
                            si_paths.append(str(si_path))
                            break
                    except Exception:
                        continue
                if quota_exhausted_for_si:
                    break
        si_status = (
            SIFetchStatus.OK if si_paths else
            SIFetchStatus.ACCESS_FAILED if si_attempted else SIFetchStatus.NOT_FOUND
        )
        return FetchResult(
            doi=clean_doi, main_status=MainFetchStatus.OK, si_status=si_status,
            main_pdf_path=str(main_path), si_paths=si_paths, method_used=method,
            error_reason=None,
        )

def fetch_paper(doi: str, output_dir: str | Path, **kwargs: Any) -> FetchResult:
    """Convenience wrapper around LiteratureFetcher.fetch()."""
    options = kwargs.pop("fetcher_options", {})
    return LiteratureFetcher(**options).fetch(doi, output_dir, **kwargs)

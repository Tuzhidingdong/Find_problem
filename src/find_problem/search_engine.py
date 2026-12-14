"""Scholarly metadata search across OpenAlex, Crossref, PubMed/PMC and optional S2."""
from __future__ import annotations

import json
import os
import re
import time
import unicodedata
import uuid
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from html import unescape
from pathlib import Path
from typing import Any, Mapping

from .schemas import NOT_REPORTED, PaperRecord
from .venue_registry import PREPRINT, TIER_WEIGHTS, VenueRegistry
from .vpn_session import create_api_session


OPENALEX_URL = "https://api.openalex.org/works"
CROSSREF_URL = "https://api.crossref.org/works"
PUBMED_ESEARCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
PUBMED_EFETCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
EUROPE_PMC_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
SEMANTIC_SCHOLAR_URL = "https://api.semanticscholar.org/graph/v1/paper/search"
ARXIV_API_URL = "https://export.arxiv.org/api/query"
CHEMRXIV_API_URL = "https://chemrxiv.org/engage/chemrxiv/public-api/v1/items"

_REVIEW_TITLE_RE = re.compile(r"\b(review|perspective|outlook|progress|roadmap)\b", re.I)
_NON_RESEARCH_TYPE_RE = re.compile(
    r"(?:^|[^a-z])(?:peer[\s_-]?review|editorial(?:[\s_-]+material)?|"
    r"erratum|corrigendum|correction|retraction|proceedings[\s_-]?abstract|"
    r"meeting[\s_-]?abstracts?|letter(?:[\s_-]+to[\s_-]+the[\s_-]+editor)?)(?:$|[^a-z])",
    re.I,
)
_MEETING_ABSTRACT_DOI_RE = re.compile(r"mtgabs", re.I)
_MEETING_ABSTRACT_JOURNAL_RE = re.compile(r"\bmeeting\s+abstracts?\b", re.I)
_REVIEW_ATTACHMENT_DOI_RE = re.compile(
    r"(?:/v\d+/(?:decision|review|response)\d*$|"
    r"/decision(?:\d+)?(?:/|$)|/review\d+$|/response\d+$)",
    re.I,
)


def _is_non_research_type(metadata_type: Any) -> bool:
    """Detect provider publication types that are not primary research records."""
    if isinstance(metadata_type, Mapping):
        values = list(metadata_type.values())
    elif isinstance(metadata_type, (list, tuple, set)):
        values = list(metadata_type)
    else:
        values = [metadata_type]
    for value in values:
        if isinstance(value, Mapping):
            if _is_non_research_type(value):
                return True
        elif value is not None and _NON_RESEARCH_TYPE_RE.search(str(value).replace("_", "-")):
            return True
    return False


def _is_non_research_record(
    metadata_type: Any, doi: Any, journal: Any = None,
) -> bool:
    """Filter review attachments, correction/editorial records, and meeting abstracts."""
    normalized_doi = normalize_doi(doi)
    journal_values = (
        list(journal.values()) if isinstance(journal, Mapping)
        else list(journal) if isinstance(journal, (list, tuple, set))
        else [journal]
    )
    meeting_abstract_journal = any(
        value is not None and _MEETING_ABSTRACT_JOURNAL_RE.search(str(value))
        for value in journal_values
    )
    return bool(
        _is_non_research_type(metadata_type)
        or (normalized_doi and (
            _REVIEW_ATTACHMENT_DOI_RE.search(normalized_doi)
            or _MEETING_ABSTRACT_DOI_RE.search(normalized_doi)
        ))
        or meeting_abstract_journal
    )


def _is_review_like(metadata_type: Any, title: str) -> bool:
    """Identify review-like records from type metadata or title wording."""
    if _REVIEW_TITLE_RE.search(title or ""):
        return True
    values = ([str(value) for value in metadata_type]
              if isinstance(metadata_type, (list, tuple, set)) else [str(metadata_type or "")])
    return any(_REVIEW_TITLE_RE.search(value) for value in values)


def normalize_doi(value: Any) -> str:
    """Return a canonical lowercase DOI, independent of URL/prefix/case formatting."""
    if not isinstance(value, str):
        return ""
    doi = value.strip()
    doi = re.sub(r"^doi\s*:\s*", "", doi, flags=re.I)
    doi = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", doi, flags=re.I)
    doi = doi.split("#", 1)[0].split("?", 1)[0].strip()
    doi = doi.strip(" \t\r\n<>[](){}.,;")
    if doi.casefold() == NOT_REPORTED.casefold():
        return ""
    return doi.lower()


def _clean_provider_query(query: str) -> tuple[str, int | None]:
    """Strip client-side Boolean/preprint modifiers and extract an after:YYYY bound."""
    after_years = [
        int(value) for value in re.findall(
            r"\bafter\s*:\s*((?:19|20|21)\d{2})\b", query or "", flags=re.I
        )
    ]
    cleaned = re.sub(r"\bafter\s*:\s*(?:19|20|21)\d{2}\b", " ", query or "", flags=re.I)
    cleaned = re.sub(r"[()]", " ", cleaned)
    cleaned = re.sub(
        r"\b(?:AND|OR|NOT|preprint|arxiv|chemrxiv)\b", " ", cleaned, flags=re.I
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" \t,;")
    return cleaned, max(after_years) if after_years else None


def _with_after_year(year_from: int | None, after_year: int | None) -> int | None:
    if after_year is None:
        return year_from
    return max(int(year_from), after_year) if year_from is not None else after_year


def normalize_title(value: Any) -> str:
    """Normalize title punctuation/spacing for cross-provider deduplication."""
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFKC", unescape(value)).casefold()
    text = re.sub(r"[^\w]+", " ", text, flags=re.UNICODE)
    return " ".join(text.split())


def _as_text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return NOT_REPORTED
    clean = re.sub(r"<[^>]+>", " ", unescape(value))
    clean = " ".join(clean.split())
    return clean or NOT_REPORTED


def _year(value: Any) -> int | str:
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        match = re.search(r"\b(19|20|21)\d{2}\b", value)
        if match:
            return int(match.group(0))
    if isinstance(value, (list, tuple)) and value:
        return _year(value[0])
    return NOT_REPORTED


def _list_or_not_reported(items: list[str]) -> list[str] | str:
    clean = [item for item in items if isinstance(item, str) and item.strip()]
    return clean if clean else NOT_REPORTED


def _openalex_abstract(inverted: Any) -> str:
    if not isinstance(inverted, dict):
        return NOT_REPORTED
    positions: list[tuple[int, str]] = []
    for word, indexes in inverted.items():
        if isinstance(indexes, list):
            for index in indexes:
                if isinstance(index, int):
                    positions.append((index, str(word)))
    if not positions:
        return NOT_REPORTED
    positions.sort()
    return " ".join(word for _, word in positions)


def _record_key(record: PaperRecord) -> str:
    doi = normalize_doi(record.doi)
    return "doi:" + doi if doi else "title:" + normalize_title(record.title)


def _has_value(value: Any) -> bool:
    return value != NOT_REPORTED and value is not None and value != "" and value != []


class SearchEngine:
    """Search providers through an injectable HTTP session and persist a run manifest."""

    def __init__(
        self,
        config: Mapping[str, Any] | None = None,
        *,
        session: Any | None = None,
        run_root: str | Path = "runs",
        timeout: float = 25,
    ) -> None:
        self.config = dict(config or {})
        self.session = session if session is not None else create_api_session()
        self.run_root = Path(run_root)
        self.timeout = timeout
        self.last_errors: dict[str, str] = {}
        self.venue_registry = VenueRegistry(self.config)

    def _contact_mailto(self) -> str | None:
        """Return only a contact explicitly supplied by the operator."""
        value = (
            self.config.get("mailto")
            or os.getenv("CROSSREF_MAILTO")
            or os.getenv("FIND_PROBLEM_CONTACT_EMAIL")
        )
        contact = str(value).strip() if value is not None else ""
        return contact or None

    def _get_response(self, provider: str, url: str, params: Mapping[str, Any],
                      headers: Mapping[str, str] | None = None) -> Any:
        """Fetch an API response, retrying provider rate limits with 1s/2s backoff."""
        provider_key = provider.casefold()
        retryable = provider_key.startswith(("openalex", "crossref", "arxiv"))
        attempts = 3 if retryable else 1
        for attempt in range(attempts):
            response = self.session.get(
                url, params=params, headers=dict(headers or {}), timeout=self.timeout,
            )
            status = int(response.status_code)
            if status == 429 and attempt < attempts - 1:
                time.sleep(2 ** attempt)
                continue
            if status != 200:
                detail = str(getattr(response, "text", "") or "")[:120]
                raise RuntimeError(f"{provider} HTTP {status}: {detail}")
            return response
        raise RuntimeError(f"{provider} HTTP 429 after 2 retries")

    def _get_json(self, provider: str, url: str, params: Mapping[str, Any],
                  headers: Mapping[str, str] | None = None) -> Any:
        return self._get_response(provider, url, params, headers).json()

    def _openalex_record(self, item: Mapping[str, Any]) -> PaperRecord | None:
        doi = normalize_doi(item.get("doi"))
        primary_location = item.get("primary_location") or {}
        primary_source = primary_location.get("source") or {}
        journal = _as_text(primary_source.get("display_name"))
        if _is_non_research_record(
            (item.get("type"), item.get("type_crossref")), doi, journal,
        ):
            return None
        title = _as_text(item.get("title"))
        if title == NOT_REPORTED:
            return None
        authors = []
        for authorship in item.get("authorships") or []:
            author = (authorship.get("author") or {}).get("display_name")
            if author:
                authors.append(str(author))
        urls = []
        for location in item.get("locations") or []:
            source = location.get("source") or {}
            for candidate in (
                location.get("pdf_url"), location.get("landing_page_url"), source.get("url")
            ):
                if isinstance(candidate, str) and candidate.startswith("http") and candidate not in urls:
                    urls.append(candidate)
        best = item.get("best_oa_location") or {}
        pdf = best.get("pdf_url") or NOT_REPORTED
        primary_location = item.get("primary_location") or {}
        primary_source = primary_location.get("source") or {}
        primary_topic = item.get("primary_topic") or {}
        subject_areas = _list_or_not_reported([
            topic_part.get("display_name")
            for topic_part in (primary_topic.get("domain"), primary_topic.get("field"))
            if isinstance(topic_part, Mapping)
            and isinstance(topic_part.get("display_name"), str)
            and topic_part.get("display_name").strip()
        ])
        journal = _as_text(primary_source.get("display_name"))
        publisher = self.venue_registry.publisher_for(
            doi, _as_text(primary_source.get("host_organization_name"))
        )
        raw_cited = item.get("cited_by_count")
        cited = raw_cited if isinstance(raw_cited, int) and not isinstance(raw_cited, bool) else None
        is_preprint = str(item.get("type") or "").casefold() in {"preprint", "posted-content"}
        return PaperRecord(
            doi=doi or NOT_REPORTED, title=title, authors=_list_or_not_reported(authors),
            journal=journal, year=_year(item.get("publication_year")),
            abstract=_openalex_abstract(item.get("abstract_inverted_index")),
            urls=_list_or_not_reported(urls), open_access_pdf=pdf, source="OpenAlex",
            subject_areas=subject_areas, cited_by_count=cited,
            venue_tier=self.venue_registry.venue_tier(journal, is_preprint=is_preprint),
            publisher=publisher,
        )

    def _openalex(
        self, query: str, year_from: int | None, year_to: int | None, limit: int,
        reviews_only: bool = False, *, source_issns: list[str] | None = None,
        publisher_prefixes: list[str] | None = None, selected_publishers: list[str] | None = None,
    ) -> list[PaperRecord]:
        query, after_year = _clean_provider_query(query)
        year_from = _with_after_year(year_from, after_year)
        if not query:
            raise ValueError("query contains no searchable terms after removing provider modifiers")
        filters = []
        if reviews_only:
            filters.append("type:review")
        if year_from is not None:
            filters.append(f"from_publication_date:{int(year_from)}-01-01")
        if year_to is not None:
            filters.append(f"to_publication_date:{int(year_to)}-12-31")
        if source_issns:
            filters.append("primary_location.source.issn:" + "|".join(source_issns))
        page_size = min(25 if limit > 25 else limit, 200)
        params: dict[str, Any] = {
            "search": query, "per-page": page_size,
            "sort": "relevance_score:desc",
        }
        if filters:
            params["filter"] = ",".join(filters)
        params["mailto"] = self._contact_mailto()
        api_key = self.config.get("openalex_api_key") or os.getenv("OPENALEX_API_KEY")
        api_key = str(api_key).strip() if api_key else ""
        if api_key:
            params["api_key"] = api_key

        # OpenAlex's cursor endpoint may return 401 without an accepted API key. The
        # unauthenticated path deliberately uses ordinary page numbers from page=1.
        use_cursor = bool(api_key)
        cursor = "*"
        page_number = 1
        cursor_fallback_used = False
        records: list[PaperRecord] = []
        while len(records) < limit:
            request_params = dict(params)
            if use_cursor:
                request_params["cursor"] = cursor
            else:
                request_params["page"] = page_number
            try:
                data = self._get_json("OpenAlex", OPENALEX_URL, request_params)
            except RuntimeError as exc:
                if use_cursor and not cursor_fallback_used and "HTTP 401" in str(exc):
                    cursor_fallback_used = True
                    use_cursor = False
                    cursor = "*"
                    page_number = 1
                    records.clear()
                    continue
                raise
            if not use_cursor:
                page_number += 1

            page = data.get("results", []) if isinstance(data, dict) else []
            for item in page:
                if source_issns:
                    source = ((item.get("primary_location") or {}).get("source") or {})
                    item_issns = source.get("issn") or []
                    item_issns = [item_issns] if isinstance(item_issns, str) else item_issns
                    if item_issns and not set(source_issns).intersection(
                        str(value) for value in item_issns
                    ):
                        continue
                if reviews_only and not _is_review_like((item.get("type"), item.get("type_crossref")),
                                                        _as_text(item.get("title"))):
                    continue
                record = self._openalex_record(item)
                if record is None:
                    continue
                if publisher_prefixes and not self.venue_registry.publisher_matches(
                    record.doi, record.publisher, selected_publishers or [], publisher_prefixes
                ):
                    continue
                records.append(record)
                if len(records) >= limit:
                    break

            if not page:
                break
            if not use_cursor and len(page) < page_size:
                break
            if use_cursor:
                next_cursor = ((data.get("meta") or {}).get("next_cursor")
                               if isinstance(data, dict) else None)
                if not next_cursor or next_cursor == cursor:
                    break
                cursor = next_cursor
        return records

    def _pure_review_issns(self) -> set[str]:
        """Return primary ISSNs for journals whose entire editorial scope is reviews."""
        exact_names = {
            "chemical reviews",
            "chemical society reviews",
            "coordination chemistry reviews",
            "accounts of chemical research",
            "progress in materials science",
            "reviews of modern physics",
        }
        result: set[str] = set()
        for entry in self.venue_registry.journals:
            name = str(entry.get("name") or "").strip().casefold()
            if (
                name in exact_names
                or name.startswith("nature reviews ")
                or name.startswith("annual review ")
            ):
                issns = entry.get("issns") or []
                if issns:
                    result.add(str(issns[0]).strip().upper())
        return result

    def _crossref(
        self, query: str, year_from: int | None, year_to: int | None, limit: int,
        reviews_only: bool = False, preprints_only: bool = False, *,
        issns: list[str] | None = None, publisher_prefixes: list[str] | None = None,
        selected_publishers: list[str] | None = None,
    ) -> list[PaperRecord]:
        query, after_year = _clean_provider_query(query)
        year_from = _with_after_year(year_from, after_year)
        if not query:
            raise ValueError("query contains no searchable terms after removing provider modifiers")

        issn_values = list(dict.fromkeys(
            str(value).strip().upper() for value in (issns or []) if str(value).strip()
        ))
        issn_batches: list[list[str]] = [
            issn_values[index:index + 15] for index in range(0, len(issn_values), 15)
        ] or [[]]
        prefix_values: list[str | None] = list(publisher_prefixes or [None])
        groups = [(batch, prefix) for batch in issn_batches for prefix in prefix_values]
        per_group = max(1, (limit + len(groups) - 1) // len(groups))
        page_size = min(25 if per_group > 25 else per_group, 1000)
        all_records: list[PaperRecord] = []
        for issn_batch, prefix in groups:
            filters = []
            if year_from is not None:
                filters.append(f"from-pub-date:{int(year_from)}")
            if year_to is not None:
                filters.append(f"until-pub-date:{int(year_to)}")
            if preprints_only:
                filters.append("type:posted-content")
            filters.extend(f"issn:{issn}" for issn in issn_batch)
            if prefix:
                filters.append(f"prefix:{prefix.rstrip('/')}")
            params: dict[str, Any] = {
                "query.bibliographic": query, "rows": page_size, "cursor": "*",
            }
            mailto = self._contact_mailto()
            if mailto:
                params["mailto"] = mailto
            if filters:
                params["filter"] = ",".join(filters)
            local: list[PaperRecord] = []
            cursor = "*"
            while len(local) < per_group:
                params["cursor"] = cursor
                data = self._get_json("Crossref", CROSSREF_URL, params)
                message = (data.get("message") or {}) if isinstance(data, dict) else {}
                items = message.get("items", [])
                for item in items:
                    title = _as_text((item.get("title") or [None])[0])
                    if title == NOT_REPORTED:
                        continue
                    if reviews_only and not _is_review_like(item.get("type"), title):
                        continue
                    raw_doi = normalize_doi(item.get("DOI"))
                    venue = _as_text((item.get("container-title") or [None])[0])
                    if _is_non_research_record(item.get("type"), raw_doi, venue):
                        continue
                    is_preprint = str(item.get("type") or "").casefold() == "posted-content"
                    raw_publisher = _as_text(item.get("publisher"))
                    institution = item.get("institution")
                    if isinstance(institution, list) and institution:
                        institution = institution[0]
                    if isinstance(institution, Mapping):
                        institution = institution.get("name")
                    institution_name = _as_text(institution)
                    preprint_source = next(
                        (value for value in (venue, institution_name, raw_publisher)
                         if value != NOT_REPORTED), "posted-content",
                    )
                    source_name = "Crossref:" + preprint_source if is_preprint else "Crossref"
                    authors = []
                    for author in item.get("author") or []:
                        name = " ".join(
                            str(author.get(key, "")).strip() for key in ("given", "family")
                        ).strip()
                        if name:
                            authors.append(name)
                    links = []
                    pdf = NOT_REPORTED
                    for link in item.get("link") or []:
                        url = link.get("URL")
                        if isinstance(url, str) and url.startswith("http"):
                            links.append(url)
                            if "pdf" in str(link.get("content-type", "")).lower() and pdf == NOT_REPORTED:
                                pdf = url
                    pub_date = (
                        item.get("published-print") or item.get("published-online")
                        or item.get("created") or {}
                    )
                    publisher = self.venue_registry.publisher_for(raw_doi, raw_publisher)
                    record = PaperRecord(
                        doi=raw_doi or NOT_REPORTED, title=title,
                        authors=_list_or_not_reported(authors), journal=venue,
                        year=_year(pub_date.get("date-parts", [[None]])[0]),
                        abstract=_as_text(item.get("abstract")), urls=_list_or_not_reported(links),
                        open_access_pdf=pdf, source=source_name, is_preprint=is_preprint,
                        subject_areas=_list_or_not_reported([
                            _as_text(subject) for subject in (item.get("subject") or [])
                            if isinstance(subject, str) and subject.strip()
                        ]),
                        cited_by_count=(
                            item.get("is-referenced-by-count")
                            if isinstance(item.get("is-referenced-by-count"), int)
                            and not isinstance(item.get("is-referenced-by-count"), bool)
                            else None
                        ),
                        venue_tier=self.venue_registry.venue_tier(venue, is_preprint=is_preprint),
                        publisher=publisher,
                    )
                    if publisher_prefixes and not self.venue_registry.publisher_matches(
                        record.doi, record.publisher, selected_publishers or [], publisher_prefixes
                    ):
                        continue
                    local.append(record)
                    if len(local) >= per_group:
                        break
                next_cursor = message.get("next-cursor")
                if not items or not next_cursor or next_cursor == cursor:
                    break
                cursor = next_cursor
            all_records.extend(local)
            if len(all_records) >= limit:
                break
        return self._merge_records(all_records)[:limit]

    def _openalex_citing(
        self, seed_dois: list[str], *, year_from: int | None = None,
        year_to: int | None = None, limit: int = 100,
        publisher_prefixes: list[str] | None = None,
        selected_publishers: list[str] | None = None,
    ) -> list[PaperRecord]:
        """Return forward-citing works for DOI seeds using the OpenAlex cites filter."""
        records: list[PaperRecord] = []
        seed_keys = {normalize_doi(value) for value in seed_dois}
        api_key = self.config.get("openalex_api_key") or os.getenv("OPENALEX_API_KEY")
        api_key = str(api_key).strip() if api_key else ""
        use_cursor = bool(api_key)
        cursor_fallback_used = False
        for seed in seed_dois:
            doi = normalize_doi(seed)
            if not doi or len(records) >= limit:
                continue
            try:
                work = self._get_json(
                    "OpenAlex", OPENALEX_URL + "/https://doi.org/" + doi, {}
                )
            except Exception:
                continue
            work_id = str(work.get("id") or "").rsplit("/", 1)[-1]
            if not work_id:
                continue
            filters = [f"cites:{work_id}"]
            if year_from is not None:
                filters.append(f"from_publication_date:{int(year_from)}-01-01")
            if year_to is not None:
                filters.append(f"to_publication_date:{int(year_to)}-12-31")

            cursor = "*"
            page_number = 1
            seed_records: list[PaperRecord] = []
            while len(records) + len(seed_records) < limit:
                page_size = min(25, limit - len(records) - len(seed_records))
                params: dict[str, Any] = {
                    "filter": ",".join(filters),
                    "per-page": page_size,
                    "sort": "publication_date:desc",
                }
                mailto = (self.config.get("mailto") or os.getenv("CROSSREF_MAILTO")
                          or os.getenv("FIND_PROBLEM_CONTACT_EMAIL"))
                if mailto:
                    params["mailto"] = mailto
                if api_key:
                    params["api_key"] = api_key
                if use_cursor:
                    params["cursor"] = cursor
                else:
                    params["page"] = page_number
                try:
                    data = self._get_json("OpenAlex", OPENALEX_URL, params)
                except RuntimeError as exc:
                    if use_cursor and not cursor_fallback_used and "HTTP 401" in str(exc):
                        cursor_fallback_used = True
                        use_cursor = False
                        cursor = "*"
                        page_number = 1
                        seed_records.clear()
                        continue
                    raise
                if not use_cursor:
                    page_number += 1

                page = data.get("results", []) if isinstance(data, dict) else []
                for item in page:
                    record = self._openalex_record(item)
                    if record is None or normalize_doi(record.doi) in seed_keys:
                        continue
                    if publisher_prefixes and not self.venue_registry.publisher_matches(
                        record.doi, record.publisher, selected_publishers or [], publisher_prefixes
                    ):
                        continue
                    record.source = "OpenAlex:snowball"
                    seed_records.append(record)
                    if len(records) + len(seed_records) >= limit:
                        break

                if not page:
                    break
                if not use_cursor and len(page) < page_size:
                    break
                if use_cursor:
                    next_cursor = ((data.get("meta") or {}).get("next_cursor")
                                   if isinstance(data, dict) else None)
                    if not next_cursor or next_cursor == cursor:
                        break
                    cursor = next_cursor
            records.extend(seed_records)
        return self._merge_records(records)[:limit]

    def _pubmed(self, query: str, year_from: int | None,
                year_to: int | None, limit: int, reviews_only: bool = False) -> list[PaperRecord]:
        terms = [f"({query})"]
        if reviews_only:
            terms.append("Review[pt]")
        if year_from is not None or year_to is not None:
            start = f"{year_from or 1800}/01/01"
            end = f"{year_to or date.today().year}/12/31"
            terms.append(f'("{start}"[Date - Publication] : "{end}"[Date - Publication])')
        ids_data = self._get_json("PubMed", PUBMED_ESEARCH_URL, {
            "db": "pubmed", "term": " AND ".join(terms), "retmode": "json",
            "retmax": min(limit, 200),
        })
        ids = ((ids_data.get("esearchresult") or {}).get("idlist") or [])
        if not ids:
            return []
        response = self.session.get(PUBMED_EFETCH_URL, params={
            "db": "pubmed", "id": ",".join(ids), "retmode": "xml"
        }, timeout=self.timeout)
        if int(response.status_code) != 200:
            raise RuntimeError(f"PubMed efetch HTTP {response.status_code}")
        root = ET.fromstring(response.content)
        records = []
        for article in root.findall(".//PubmedArticle"):
            title_el = article.find(".//ArticleTitle")
            title = _as_text("".join(title_el.itertext()) if title_el is not None else None)
            if title == NOT_REPORTED:
                continue
            doi = ""
            for aid in article.findall(".//ArticleId"):
                if aid.attrib.get("IdType") == "doi":
                    doi = normalize_doi(aid.text)
                    break
            abstract_parts = ["".join(x.itertext()) for x in article.findall(".//Abstract/AbstractText")]
            author_names = []
            for author in article.findall(".//AuthorList/Author"):
                parts = [author.findtext("ForeName") or "", author.findtext("LastName") or ""]
                name = " ".join(p for p in parts if p).strip()
                if name:
                    author_names.append(name)
            journal = article.findtext(".//Journal/Title")
            year_value = (article.findtext(".//PubDate/Year")
                          or article.findtext(".//PubDate/MedlineDate"))
            records.append(PaperRecord(
                doi=doi or NOT_REPORTED, title=title,
                authors=_list_or_not_reported(author_names), journal=_as_text(journal),
                year=_year(year_value), abstract=_as_text(" ".join(abstract_parts)),
                urls=NOT_REPORTED, open_access_pdf=NOT_REPORTED, source="PubMed",
            ))
        return records

    def _europe_pmc(self, query: str, year_from: int | None,
                    year_to: int | None, limit: int, reviews_only: bool = False) -> list[PaperRecord]:
        terms = [f"({query})"]
        if year_from is not None:
            terms.append(f"FIRST_PDATE:[{int(year_from)} TO {int(year_to or 2100)}]")
        elif year_to is not None:
            terms.append(f"FIRST_PDATE:[1800 TO {int(year_to)}]")
        data = self._get_json("EuropePMC", EUROPE_PMC_URL, {
            "query": " AND ".join(terms), "format": "json", "pageSize": min(limit, 1000),
            "resultType": "core",
        })
        records = []
        for item in (data.get("resultList") or {}).get("result", []):
            title = _as_text(item.get("title"))
            if title == NOT_REPORTED:
                continue
            doi = normalize_doi(item.get("doi"))
            journal = _as_text(item.get("journalTitle"))
            if _is_non_research_record(
                item.get("pubTypeList") or item.get("type"), doi, journal,
            ):
                continue
            if reviews_only and not _is_review_like(item.get("pubTypeList") or item.get("type"), title):
                continue
            urls = []
            pmcid = item.get("pmcid")
            for full in ((item.get("fullTextUrlList") or {}).get("fullTextUrl") or []):
                url = full.get("url")
                if url and url not in urls:
                    urls.append(url)
            if pmcid:
                urls.append(f"https://europepmc.org/articles/{pmcid}")
            records.append(PaperRecord(
                doi=doi or NOT_REPORTED, title=title,
                authors=_list_or_not_reported([item.get("authorString", "")]),
                journal=journal, year=_year(item.get("firstPublicationDate")),
                abstract=_as_text(item.get("abstractText")), urls=_list_or_not_reported(urls),
                open_access_pdf=NOT_REPORTED, source="EuropePMC",
            ))
        return records

    def _arxiv(self, query: str, limit: int) -> list[PaperRecord]:
        """Query the arXiv Atom API and preserve the preprint identity."""
        stop_words = {"and", "or", "the", "for", "with", "from", "via", "using", "based", "all"}
        terms = list(dict.fromkeys(
            token for token in re.findall(r"[A-Za-z0-9]+", query)
            if len(token) > 2 and not token.isdigit() and token.casefold() not in stop_words
        ))[:12]
        if not terms:
            raise ValueError("arXiv query contains no searchable terms")
        preprint_hints = {"preprint", "arxiv", "chemrxiv", "bioarxiv"}
        anchor_count = min(
            2 if any(term.casefold() in preprint_hints for term in terms) else 4,
            len(terms),
        )
        anchor_clause = " AND ".join(f"all:{term}" for term in terms[:anchor_count])
        optional_terms = terms[anchor_count:]
        arxiv_query = (
            f"({anchor_clause}) AND ({' OR '.join(f'all:{term}' for term in optional_terms)})"
            if optional_terms else anchor_clause
        )
        response = self._get_response(
            "arXiv",
            ARXIV_API_URL,
            params={"search_query": arxiv_query, "start": 0, "max_results": min(limit, 100)},
            headers={"User-Agent": "Find_problem/0.1"},
        )
        body = getattr(response, "content", b"") or str(getattr(response, "text", "")).encode("utf-8")
        root = ET.fromstring(body)
        ns = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
        records: list[PaperRecord] = []
        for entry in root.findall("atom:entry", ns):
            title = _as_text(entry.findtext("atom:title", default="", namespaces=ns))
            if title == NOT_REPORTED:
                continue
            abstract = _as_text(entry.findtext("atom:summary", default="", namespaces=ns))
            landing = (entry.findtext("atom:id", default="", namespaces=ns) or "").strip()
            pdf_url = landing.replace("/abs/", "/pdf/") + ".pdf" if "/abs/" in landing else NOT_REPORTED
            doi = normalize_doi(entry.findtext("arxiv:doi", default="", namespaces=ns))
            published = entry.findtext("atom:published", default="", namespaces=ns)
            authors = [
                _as_text(node.findtext("atom:name", default="", namespaces=ns))
                for node in entry.findall("atom:author", ns)
            ]
            authors = [name for name in authors if name != NOT_REPORTED]
            urls = [url for url in (landing, pdf_url) if url and url != NOT_REPORTED]
            records.append(PaperRecord(
                doi=doi or NOT_REPORTED, title=title,
                authors=_list_or_not_reported(authors), journal="arXiv",
                year=_year(published), abstract=abstract,
                urls=_list_or_not_reported(urls), open_access_pdf=pdf_url,
                source="arXiv", is_preprint=True,
            ))
        return records

    def _enrich_citations_from_openalex(self, records: list[PaperRecord]) -> None:
        """Fill missing citation counts and topic-derived subject areas in DOI batches."""
        pending: dict[str, list[PaperRecord]] = {}
        for record in records:
            doi = normalize_doi(record.doi)
            if record.cited_by_count is None and doi:
                pending.setdefault(doi, []).append(record)
        dois = list(pending)
        if not dois:
            return

        api_key = self.config.get("openalex_api_key") or os.getenv("OPENALEX_API_KEY")
        for offset in range(0, len(dois), 50):
            batch = dois[offset:offset + 50]
            params: dict[str, Any] = {
                "filter": "doi:" + "|".join(f"https://doi.org/{doi}" for doi in batch),
                "per-page": len(batch),
                "select": "doi,cited_by_count,primary_topic",
                "mailto": self._contact_mailto(),
            }
            if api_key:
                params["api_key"] = api_key
            try:
                payload = self._get_json("OpenAlex", OPENALEX_URL, params)
            except Exception as exc:
                self.last_errors["OpenAlexCitationEnrichment"] = (
                    type(exc).__name__ + ": " + str(exc)[:300]
                )
                continue

            for item in payload.get("results", []) if isinstance(payload, dict) else []:
                doi = normalize_doi(item.get("doi"))
                if not doi or doi not in pending:
                    continue
                raw_count = item.get("cited_by_count")
                count = (
                    raw_count if isinstance(raw_count, int) and not isinstance(raw_count, bool)
                    else None
                )
                topic = item.get("primary_topic") or {}
                subjects = _list_or_not_reported([
                    topic_part.get("display_name")
                    for topic_part in (topic.get("domain"), topic.get("field"))
                    if isinstance(topic_part, Mapping)
                    and isinstance(topic_part.get("display_name"), str)
                    and topic_part.get("display_name").strip()
                ])
                for record in pending[doi]:
                    if count is not None:
                        record.cited_by_count = count
                    if not _has_value(record.subject_areas) and _has_value(subjects):
                        record.subject_areas = list(subjects) if isinstance(subjects, list) else subjects
        if "OpenAlexCitationEnrichment" not in self.last_errors:
            self.last_errors.pop("OpenAlexCitationEnrichment", None)

    def _chemrxiv(
        self, query: str, year_from: int | None, year_to: int | None,
        limit: int, reviews_only: bool = False,
    ) -> list[PaperRecord]:
        """Search the official public ChemRxiv items API with offset pagination."""
        query, after_year = _clean_provider_query(query)
        year_from = _with_after_year(year_from, after_year)
        if not query:
            raise ValueError("query contains no searchable terms after removing provider modifiers")

        records: list[PaperRecord] = []
        skip = 0
        while len(records) < limit:
            page_limit = min(50, limit - len(records))
            params: dict[str, Any] = {
                "term": query,
                "limit": page_limit,
                "skip": skip,
                "sort": "RELEVANT_DESC",
            }
            if year_from is not None:
                params["searchDateFrom"] = (
                    f"{int(year_from)}-01-01T00:00:00.000Z"
                )
            if year_to is not None:
                params["searchDateTo"] = (
                    f"{int(year_to)}-12-31T23:59:59.999Z"
                )
            payload = self._get_json("ChemRxiv", CHEMRXIV_API_URL, params)
            hits = payload.get("itemHits", payload.get("items", [])) if isinstance(payload, dict) else []
            if not isinstance(hits, list) or not hits:
                break

            for hit in hits:
                if not isinstance(hit, Mapping):
                    continue
                item = hit.get("item") if isinstance(hit.get("item"), Mapping) else hit
                doi = normalize_doi(item.get("doi"))
                title = _as_text(item.get("title"))
                if not doi or title == NOT_REPORTED:
                    continue
                if reviews_only and not _is_review_like(None, title):
                    continue

                raw_authors = item.get("authors") or []
                authors: list[str] = []
                if isinstance(raw_authors, str):
                    authors = [raw_authors]
                elif isinstance(raw_authors, list):
                    for author in raw_authors:
                        if isinstance(author, Mapping):
                            name = " ".join(
                                str(author.get(key) or "").strip()
                                for key in ("firstName", "lastName")
                            ).strip()
                            if not name:
                                name = str(author.get("name") or "").strip()
                        else:
                            name = str(author).strip()
                        if name:
                            authors.append(name)

                raw_categories = item.get("categories") or []
                if isinstance(raw_categories, (str, Mapping)):
                    raw_categories = [raw_categories]
                categories = []
                for category in raw_categories if isinstance(raw_categories, list) else []:
                    value = category.get("name") if isinstance(category, Mapping) else category
                    if isinstance(value, str) and value.strip():
                        categories.append(value.strip())

                landing = f"https://chemrxiv.org/doi/full/{doi}"
                pdf = f"https://chemrxiv.org/doi/pdf/{doi}"
                records.append(PaperRecord(
                    doi=doi,
                    title=title,
                    authors=_list_or_not_reported(authors),
                    journal="chemRxiv",
                    year=_year(item.get("publishedDate") or item.get("submittedDate")),
                    abstract=_as_text(item.get("abstract")),
                    urls=_list_or_not_reported([landing]),
                    open_access_pdf=pdf,
                    source="ChemRxiv",
                    is_preprint=True,
                    subject_areas=_list_or_not_reported(categories),
                    venue_tier=self.venue_registry.venue_tier("chemRxiv", is_preprint=True),
                    publisher="chemrxiv",
                ))
                if len(records) >= limit:
                    break

            skip += len(hits)
            total_count = payload.get("totalCount") if isinstance(payload, dict) else None
            try:
                if total_count is not None and skip >= int(total_count):
                    break
            except (TypeError, ValueError):
                pass
            if len(hits) < page_limit:
                break
        return self._merge_records(records)[:limit]

    def _semantic_scholar(self, query: str, limit: int) -> list[PaperRecord]:
        api_key = self.config.get("semantic_scholar_api_key") or os.getenv("SEMANTIC_SCHOLAR_API_KEY")
        if not api_key:
            return []
        data = self._get_json("SemanticScholar", SEMANTIC_SCHOLAR_URL, {
            "query": query, "limit": min(limit, 100),
            "fields": "title,authors,year,abstract,venue,externalIds,openAccessPdf,url",
        }, headers={"x-api-key": str(api_key)})
        records = []
        for item in data.get("data", []) if isinstance(data, dict) else []:
            title = _as_text(item.get("title"))
            if title == NOT_REPORTED:
                continue
            authors = [a.get("name", "") for a in item.get("authors") or [] if a.get("name")]
            oa = item.get("openAccessPdf") or {}
            urls = [x for x in (item.get("url"), oa.get("url")) if isinstance(x, str)]
            records.append(PaperRecord(
                doi=normalize_doi((item.get("externalIds") or {}).get("DOI")) or NOT_REPORTED,
                title=title, authors=_list_or_not_reported(authors),
                journal=_as_text(item.get("venue")), year=_year(item.get("year")),
                abstract=_as_text(item.get("abstract")), urls=_list_or_not_reported(urls),
                open_access_pdf=oa.get("url") or NOT_REPORTED, source="SemanticScholar",
            ))
        return records

    @staticmethod
    def _merge_records(records: list[PaperRecord]) -> list[PaperRecord]:
        """Deduplicate by normalized DOI first, then normalized title, preserving all indexes."""
        merged: list[PaperRecord] = []
        doi_index: dict[str, int] = {}
        title_index: dict[str, int] = {}
        for incoming in records:
            doi_key = normalize_doi(incoming.doi)
            title_key = normalize_title(incoming.title)
            index = doi_index.get(doi_key) if doi_key else None
            if index is None and title_key:
                index = title_index.get(title_key)
            if index is None:
                index = len(merged)
                merged.append(incoming)
            else:
                current = merged[index]
                for field in ("doi", "title", "authors", "journal", "year", "abstract",
                              "urls", "open_access_pdf", "si_urls", "subject_areas", "publisher"):
                    old_value, new_value = getattr(current, field), getattr(incoming, field)
                    if not _has_value(old_value) and _has_value(new_value):
                        setattr(current, field, new_value)
                    elif field in ("urls", "si_urls", "subject_areas") and isinstance(old_value, list) and isinstance(new_value, list):
                        setattr(current, field, list(dict.fromkeys(old_value + new_value)))
                sources = list(dict.fromkeys(
                    [part for part in str(current.source).split(";") if part and part != NOT_REPORTED]
                    + [part for part in str(incoming.source).split(";") if part and part != NOT_REPORTED]
                ))
                current.source = ";".join(sources) if sources else NOT_REPORTED
                current.is_preprint = bool(current.is_preprint or incoming.is_preprint)
                if incoming.cited_by_count is not None:
                    current.cited_by_count = max(current.cited_by_count or 0, incoming.cited_by_count)
                if TIER_WEIGHTS.get(incoming.venue_tier, 0) > TIER_WEIGHTS.get(current.venue_tier, 0):
                    current.venue_tier = incoming.venue_tier
            final_doi = normalize_doi(merged[index].doi)
            final_title = normalize_title(merged[index].title)
            if final_doi:
                doi_index[final_doi] = index
            if doi_key:
                doi_index[doi_key] = index
            if final_title:
                title_index[final_title] = index
            if title_key:
                title_index[title_key] = index
        return merged

    def search(
        self,
        query: str,
        *,
        year_from: int | None = None,
        year_to: int | None = None,
        journal: str | None = None,
        max_results: int = 20,
        run_id: str | None = None,
        output_root: str | Path | None = None,
        reviews_only: bool = False,
        include_preprints: bool = True,
        exclude_biomedical_providers: bool = False,
        flagship_reviews_first: bool = True,
        publishers: list[str] | None = None,
        snowball_dois: list[str] | None = None,
    ) -> list[PaperRecord]:
        """Search flagship review venues first, then broaden recall and rank by evidence quality."""
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a non-empty string")
        if max_results < 1:
            raise ValueError("max_results must be >= 1")
        if year_from is not None and year_to is not None and year_from > year_to:
            raise ValueError("year_from cannot exceed year_to")
        run_id = run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        if Path(run_id).name != run_id or "/" in run_id or "\\" in run_id or run_id in (".", ".."):
            raise ValueError("run_id must be a single safe path component")
        selected_publishers, publisher_prefixes = self.venue_registry.resolve_publishers(publishers)
        self.last_errors = {}
        raw_records: list[PaperRecord] = []
        provider_names: list[str] = []

        def run_provider(name: str, callback: Any) -> None:
            provider_names.append(name)
            try:
                raw_records.extend(callback())
            except Exception as exc:
                self.last_errors[name] = type(exc).__name__ + ": " + str(exc)[:300]

        # Pass A: narrow, high-authority review venues. Pure-review journals are
        # queried without type:review because OpenAlex can label their review papers "article".
        if reviews_only and flagship_reviews_first:
            issns = self.venue_registry.issns_for_tiers()
            if issns:
                pure_review_issns = self._pure_review_issns()
                pure_batch = [value for value in issns if value.upper() in pure_review_issns]
                general_batch = [value for value in issns if value.upper() not in pure_review_issns]
                if pure_batch:
                    run_provider(
                        "OpenAlex:flagship-pure-review-ISSN",
                        lambda: self._openalex(
                            query, year_from, year_to, max_results, False,
                            source_issns=pure_batch, publisher_prefixes=publisher_prefixes,
                            selected_publishers=selected_publishers,
                        ),
                    )
                if general_batch:
                    run_provider(
                        "OpenAlex:flagship-ISSN",
                        lambda: self._openalex(
                            query, year_from, year_to, max_results, True,
                            source_issns=general_batch, publisher_prefixes=publisher_prefixes,
                            selected_publishers=selected_publishers,
                        ),
                    )
                run_provider(
                    "Crossref:flagship-ISSN",
                    lambda: self._crossref(
                        query, year_from, year_to, max_results, True,
                        issns=issns,
                    ),
                )

        # Pass B: broad metadata recall. Keep the legacy positional call shape when
        # no publisher filter is requested so injected/custom provider adapters remain compatible.
        def openalex_pass_b() -> list[PaperRecord]:
            if publisher_prefixes:
                return self._openalex(
                    query, year_from, year_to, max_results, reviews_only,
                    publisher_prefixes=publisher_prefixes, selected_publishers=selected_publishers,
                )
            return self._openalex(query, year_from, year_to, max_results, reviews_only)

        def crossref_pass_b() -> list[PaperRecord]:
            if publisher_prefixes:
                return self._crossref(
                    query, year_from, year_to, max_results, reviews_only,
                    publisher_prefixes=publisher_prefixes, selected_publishers=selected_publishers,
                )
            return self._crossref(query, year_from, year_to, max_results, reviews_only)

        run_provider("OpenAlex", openalex_pass_b)
        run_provider("Crossref", crossref_pass_b)
        if not exclude_biomedical_providers:
            run_provider("PubMed", lambda: self._pubmed(query, year_from, year_to, max_results, reviews_only))
            run_provider("EuropePMC", lambda: self._europe_pmc(query, year_from, year_to, max_results, reviews_only))
        if include_preprints:
            def crossref_preprints() -> list[PaperRecord]:
                if publisher_prefixes:
                    return self._crossref(
                        query, year_from, year_to, max_results, reviews_only, preprints_only=True,
                        publisher_prefixes=publisher_prefixes, selected_publishers=selected_publishers,
                    )
                return self._crossref(
                    query, year_from, year_to, max_results, reviews_only, preprints_only=True,
                )

            run_provider("CrossrefPreprints", crossref_preprints)
            # Authoritative review discovery must not depend on preprint servers.
            if not reviews_only:
                run_provider("arXiv", lambda: self._arxiv(query, max_results))
                run_provider(
                    "ChemRxiv",
                    lambda: self._chemrxiv(query, year_from, year_to, max_results, False),
                )
        if self.config.get("semantic_scholar_api_key") or os.getenv("SEMANTIC_SCHOLAR_API_KEY"):
            run_provider(
                "SemanticScholar",
                lambda: (
                    [record for record in self._semantic_scholar(query, max_results)
                     if _is_review_like(None, record.title)]
                    if reviews_only else self._semantic_scholar(query, max_results)
                ),
            )
        if snowball_dois:
            run_provider(
                "OpenAlex:snowball",
                lambda: self._openalex_citing(
                    snowball_dois, year_from=year_from, year_to=year_to, limit=max_results,
                    publisher_prefixes=publisher_prefixes, selected_publishers=selected_publishers,
                ),
            )

        records = self._merge_records(raw_records)
        if any(record.cited_by_count is None and normalize_doi(record.doi) for record in records):
            provider_names.append("OpenAlex:CitationEnrichment")
            self._enrich_citations_from_openalex(records)
        for record in records:
            inferred_tier = self.venue_registry.venue_tier(record.journal, is_preprint=record.is_preprint)
            if TIER_WEIGHTS.get(inferred_tier, 0) > TIER_WEIGHTS.get(record.venue_tier, 0):
                record.venue_tier = inferred_tier
            if record.publisher == NOT_REPORTED:
                record.publisher = self.venue_registry.publisher_for(record.doi)

        journal_norm = normalize_title(journal) if journal else ""
        filtered: list[PaperRecord] = []
        for record in records:
            if year_from is not None or year_to is not None:
                if not isinstance(record.year, int):
                    continue
                if year_from is not None and record.year < year_from:
                    continue
                if year_to is not None and record.year > year_to:
                    continue
            if journal_norm and not record.is_preprint and journal_norm not in normalize_title(record.journal):
                continue
            if selected_publishers and not self.venue_registry.publisher_matches(
                record.doi, record.publisher, selected_publishers, publisher_prefixes
            ):
                continue
            filtered.append(record)

        ranked_query, _after_year = _clean_provider_query(query)
        query_terms = set(re.findall(r"[a-z0-9]+", ranked_query.casefold()))
        current_year = date.today().year

        def rank_key(record: PaperRecord) -> tuple[float, float, float, int]:
            tier_weight = float(TIER_WEIGHTS.get(record.venue_tier, 0))
            citations_per_year = 0.0
            if record.cited_by_count is not None and isinstance(record.year, int):
                citations_per_year = record.cited_by_count / max(1, current_year - record.year + 1)
            title_abstract = " ".join((record.title or "", record.abstract or "")).casefold()
            text_terms = set(re.findall(r"[a-z0-9]+", title_abstract))
            relevance = len(query_terms & text_terms) / max(1, len(query_terms))
            year_value = record.year if isinstance(record.year, int) else 0
            return tier_weight, citations_per_year, relevance, year_value

        filtered.sort(key=rank_key, reverse=True)
        filtered = filtered[:max_results]
        root = Path(output_root) if output_root is not None else self.run_root
        run_dir = root / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "run_id": run_id,
            "query": query,
            "filters": {
                "year_from": year_from, "year_to": year_to, "journal": journal,
                "reviews_only": reviews_only, "include_preprints": include_preprints,
                "exclude_biomedical_providers": exclude_biomedical_providers,
                "flagship_reviews_first": flagship_reviews_first,
                "publishers": selected_publishers, "snowball_dois": snowball_dois or [],
            },
            "providers": provider_names,
            "provider_errors": self.last_errors,
            "result_count": len(filtered),
            "results": [paper.to_dict() for paper in filtered],
        }
        target = run_dir / "search_results.json"
        temporary = target.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(target)

        history_record = {
            "run_id": run_id,
            "queried_at": datetime.now(timezone.utc).isoformat(),
            "query": query,
            "filters": payload["filters"],
            "result_dois": [
                paper.doi for paper in filtered
                if paper.doi and paper.doi != NOT_REPORTED
            ],
        }
        history_path = run_dir / "search_history.jsonl"
        with history_path.open("a", encoding="utf-8", newline="\n") as history_file:
            history_file.write(json.dumps(history_record, ensure_ascii=False) + "\n")
        return filtered



def search_papers(query: str, **kwargs: Any) -> list[PaperRecord]:
    """Convenience wrapper around SearchEngine.search()."""
    engine_options = kwargs.pop("engine_options", {})
    return SearchEngine(**engine_options).search(query, **kwargs)

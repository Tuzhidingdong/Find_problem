"""Scholarly metadata search across OpenAlex, Crossref, PubMed/PMC and optional S2."""
from __future__ import annotations

import json
import os
import re
import unicodedata
import uuid
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from html import unescape
from pathlib import Path
from typing import Any, Mapping

from .schemas import NOT_REPORTED, PaperRecord
from .vpn_session import create_http_session


OPENALEX_URL = "https://api.openalex.org/works"
CROSSREF_URL = "https://api.crossref.org/works"
PUBMED_ESEARCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
PUBMED_EFETCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
EUROPE_PMC_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
SEMANTIC_SCHOLAR_URL = "https://api.semanticscholar.org/graph/v1/paper/search"
ARXIV_API_URL = "https://export.arxiv.org/api/query"

_REVIEW_TITLE_RE = re.compile(r"\b(review|perspective|outlook|progress|roadmap)\b", re.I)
_NON_RESEARCH_TYPE_RE = re.compile(
    r"(?:^|[^a-z])(?:peer[\s_-]?review|editorial(?:[\s_-]+material)?|"
    r"erratum|corrigendum|correction|retraction|letter(?:[\s_-]+to[\s_-]+the[\s_-]+editor)?)(?:$|[^a-z])",
    re.I,
)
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


def _is_non_research_record(metadata_type: Any, doi: Any) -> bool:
    """Filter review attachments and correction/editorial records across providers."""
    normalized_doi = normalize_doi(doi)
    return _is_non_research_type(metadata_type) or bool(
        normalized_doi and _REVIEW_ATTACHMENT_DOI_RE.search(normalized_doi)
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
        self.session = session or create_http_session()
        self.run_root = Path(run_root)
        self.timeout = timeout
        self.last_errors: dict[str, str] = {}

    def _get_json(self, provider: str, url: str, params: Mapping[str, Any],
                  headers: Mapping[str, str] | None = None) -> Any:
        response = self.session.get(url, params=params, headers=dict(headers or {}), timeout=self.timeout)
        if int(response.status_code) != 200:
            raise RuntimeError(f"HTTP {response.status_code}")
        return response.json()

    def _openalex(self, query: str, year_from: int | None,
                  year_to: int | None, limit: int, reviews_only: bool = False) -> list[PaperRecord]:
        filters = []
        if reviews_only:
            filters.append("type:review")
        if year_from is not None:
            filters.append(f"from_publication_date:{int(year_from)}-01-01")
        if year_to is not None:
            filters.append(f"to_publication_date:{int(year_to)}-12-31")
        params: dict[str, Any] = {"search": query, "per-page": min(limit, 200), "sort": "relevance_score:desc"}
        if filters:
            params["filter"] = ",".join(filters)
        mailto = (self.config.get("mailto") or os.getenv("CROSSREF_MAILTO")
                  or os.getenv("FIND_PROBLEM_CONTACT_EMAIL"))
        if mailto:
            params["mailto"] = mailto
        api_key = self.config.get("openalex_api_key") or os.getenv("OPENALEX_API_KEY")
        if api_key:
            params["api_key"] = api_key
        data = self._get_json("OpenAlex", OPENALEX_URL, params)
        records = []
        for item in data.get("results", []) if isinstance(data, dict) else []:
            doi = normalize_doi(item.get("doi"))
            if _is_non_research_record(
                (item.get("type"), item.get("type_crossref")), doi
            ):
                continue
            title = _as_text(item.get("title"))
            if title == NOT_REPORTED:
                continue
            authors = []
            for authorship in item.get("authorships") or []:
                author = (authorship.get("author") or {}).get("display_name")
                if author:
                    authors.append(str(author))
            urls = []
            locations = item.get("locations") or []
            for location in locations:
                source = location.get("source") or {}
                for candidate in (location.get("pdf_url"), location.get("landing_page_url"),
                                  source.get("url")):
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
            records.append(PaperRecord(
                doi=doi or NOT_REPORTED, title=title, authors=_list_or_not_reported(authors),
                journal=_as_text(primary_source.get("display_name")),
                year=_year(item.get("publication_year")), abstract=_openalex_abstract(item.get("abstract_inverted_index")),
                urls=_list_or_not_reported(urls), open_access_pdf=pdf, source="OpenAlex",
                subject_areas=subject_areas,
            ))
        return records

    def _crossref(self, query: str, year_from: int | None,
                  year_to: int | None, limit: int, reviews_only: bool = False,
                  preprints_only: bool = False) -> list[PaperRecord]:
        filters = []
        if year_from is not None:
            filters.append(f"from-pub-date:{int(year_from)}")
        if year_to is not None:
            filters.append(f"until-pub-date:{int(year_to)}")
        if preprints_only:
            filters.append("type:posted-content")
        params: dict[str, Any] = {"query.bibliographic": query, "rows": min(limit, 1000)}
        if filters:
            params["filter"] = ",".join(filters)
        data = self._get_json("Crossref", CROSSREF_URL, params)
        records = []
        for item in (data.get("message") or {}).get("items", []):
            title = _as_text((item.get("title") or [None])[0])
            if title == NOT_REPORTED:
                continue
            if reviews_only and not _is_review_like(item.get("type"), title):
                continue
            raw_doi = normalize_doi(item.get("DOI"))
            if _is_non_research_record(item.get("type"), raw_doi):
                continue
            is_preprint = str(item.get("type") or "").lower() == "posted-content"
            publisher = _as_text(item.get("publisher"))
            venue = _as_text((item.get("container-title") or [None])[0])
            institution = item.get("institution")
            if isinstance(institution, list) and institution:
                institution = institution[0]
            if isinstance(institution, Mapping):
                institution = institution.get("name")
            institution_name = _as_text(institution)
            preprint_source = next(
                (value for value in (venue, institution_name, publisher) if value != NOT_REPORTED),
                "posted-content",
            )
            source_name = "Crossref"
            if is_preprint:
                source_name = "Crossref:" + preprint_source
            authors = []
            for author in item.get("author") or []:
                name = " ".join(str(author.get(k, "")).strip() for k in ("given", "family")).strip()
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
            pub_date = item.get("published-print") or item.get("published-online") or item.get("created") or {}
            records.append(PaperRecord(
                doi=raw_doi or NOT_REPORTED, title=title,
                authors=_list_or_not_reported(authors),
                journal=_as_text((item.get("container-title") or [None])[0]),
                year=_year(pub_date.get("date-parts", [[None]])[0]),
                abstract=_as_text(item.get("abstract")), urls=_list_or_not_reported(links),
                open_access_pdf=pdf, source=source_name, is_preprint=is_preprint,
                subject_areas=_list_or_not_reported([
                    _as_text(subject) for subject in (item.get("subject") or [])
                    if isinstance(subject, str) and subject.strip()
                ]),
            ))
        return records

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
            if _is_non_research_record(item.get("pubTypeList") or item.get("type"), doi):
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
                journal=_as_text(item.get("journalTitle")), year=_year(item.get("firstPublicationDate")),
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
        response = self.session.get(
            ARXIV_API_URL,
            params={"search_query": arxiv_query, "start": 0, "max_results": min(limit, 100)},
            headers={"User-Agent": "find-problem/0.1 (scholarly discovery)"},
            timeout=self.timeout,
        )
        if int(response.status_code) != 200:
            raise RuntimeError(f"arXiv HTTP {response.status_code}")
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
                              "urls", "open_access_pdf", "si_urls", "subject_areas"):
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
    ) -> list[PaperRecord]:
        """Search all enabled metadata APIs, deduplicate, and save runs/<run_id>/search_results.json."""
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a non-empty string")
        if max_results < 1:
            raise ValueError("max_results must be >= 1")
        if year_from is not None and year_to is not None and year_from > year_to:
            raise ValueError("year_from cannot exceed year_to")
        run_id = run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        if Path(run_id).name != run_id or "/" in run_id or "\\" in run_id or run_id in (".", ".."):
            raise ValueError("run_id must be a single safe path component")
        providers = [
            ("OpenAlex", lambda: self._openalex(query, year_from, year_to, max_results, reviews_only)),
            ("Crossref", lambda: self._crossref(query, year_from, year_to, max_results, reviews_only)),
        ]
        if not exclude_biomedical_providers:
            providers.extend([
                ("PubMed", lambda: self._pubmed(query, year_from, year_to, max_results, reviews_only)),
                ("EuropePMC", lambda: self._europe_pmc(query, year_from, year_to, max_results, reviews_only)),
            ])
        if include_preprints:
            providers.extend([
                ("CrossrefPreprints", lambda: self._crossref(
                    query, year_from, year_to, max_results, reviews_only, preprints_only=True
                )),
                ("arXiv", lambda: self._arxiv(query, max_results)),
            ])
        if self.config.get("semantic_scholar_api_key") or os.getenv("SEMANTIC_SCHOLAR_API_KEY"):
            providers.append(("SemanticScholar", lambda: (
                [record for record in self._semantic_scholar(query, max_results)
                 if _is_review_like(None, record.title)] if reviews_only
                else self._semantic_scholar(query, max_results)
            )))
        raw_records: list[PaperRecord] = []
        self.last_errors = {}
        for name, provider in providers:
            try:
                raw_records.extend(provider())
            except Exception as exc:
                self.last_errors[name] = type(exc).__name__ + ": " + str(exc)[:300]
        records = self._merge_records(raw_records)
        journal_norm = normalize_title(journal) if journal else ""
        filtered = []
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
            filtered.append(record)
        filtered = filtered[:max_results]
        root = Path(output_root) if output_root is not None else self.run_root
        run_dir = root / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "run_id": run_id,
            "query": query,
            "filters": {"year_from": year_from, "year_to": year_to, "journal": journal,
                        "reviews_only": reviews_only, "include_preprints": include_preprints,
                        "exclude_biomedical_providers": exclude_biomedical_providers},
            "providers": [name for name, _ in providers],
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

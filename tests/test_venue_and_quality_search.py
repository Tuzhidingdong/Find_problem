from __future__ import annotations

import json

from find_problem.schemas import PaperRecord, ScoopAuditSummary
from find_problem.search_engine import SearchEngine
from find_problem.venue_registry import (
    PREPRINT, TIER1_FLAGSHIP, TIER2_HIGH_IMPACT, VenueRegistry,
)


class FakeResponse:
    status_code = 200

    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


class RoutingSession:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.handler(url, kwargs)


def _oa_item(doi, title, journal, year=2025, cited=20, issn=None, work_type="review"):
    source = {"display_name": journal}
    if issn:
        source["issn"] = [issn]
    return {
        "doi": "https://doi.org/" + doi,
        "title": title,
        "publication_year": year,
        "cited_by_count": cited,
        "type": work_type,
        "primary_location": {"source": source},
        "authorships": [],
        "locations": [],
        "abstract_inverted_index": {},
    }


def test_reviews_only_runs_issn_pass_first_and_ranks_flagship_venues(tmp_path):
    registry = VenueRegistry()
    assert registry.venue_tier("Chem. Rev.") == TIER1_FLAGSHIP
    assert registry.venue_tier("Chem. Soc. Rev.") == TIER1_FLAGSHIP
    assert registry.venue_tier("Nat. Rev. Chem.") == TIER1_FLAGSHIP
    assert registry.venue_tier("Journal of Ordinary Studies") == "STANDARD"

    def handler(url, kwargs):
        params = kwargs.get("params", {})
        if "api.openalex.org/works" in url:
            filter_value = params.get("filter", "")
            if "primary_location.source.issn:" in filter_value:
                return FakeResponse({"results": [
                    _oa_item("10.1021/cr.1", "Review of surface chemistry", "Chem. Rev.",
                             issn="0009-2665", work_type="article"),
                    _oa_item("10.1039/cs.1", "Review of materials chemistry", "Chem. Soc. Rev.",
                             issn="0306-0012", work_type="article"),
                    _oa_item("10.1038/nrc.1", "Review of catalytic materials", "Nat. Rev. Chem.",
                             issn="2397-3358", work_type="article"),
                ], "meta": {"next_cursor": None}})
            if "type:review" in filter_value or not filter_value:
                return FakeResponse({"results": [
                    _oa_item("10.7777/ordinary.1", "Review of the ordinary system", "Journal of Ordinary Studies"),
                ], "meta": {"next_cursor": None}})
            return FakeResponse({"results": [], "meta": {"next_cursor": None}})
        if "api.crossref.org/works" in url:
            return FakeResponse({"message": {"items": [], "next-cursor": None}})
        if "esearch.fcgi" in url:
            return FakeResponse({"esearchresult": {"idlist": []}})
        if "europepmc" in url:
            return FakeResponse({"resultList": {"result": []}})
        raise AssertionError(url)

    session = RoutingSession(handler)
    engine = SearchEngine(session=session, run_root=tmp_path)
    records = engine.search(
        "surface chemistry materials", reviews_only=True, include_preprints=False,
        max_results=10, run_id="flagship-first",
    )
    assert records[0].journal == "Chem. Rev."
    assert records[1].journal == "Chem. Soc. Rev."
    assert records[2].journal == "Nat. Rev. Chem."
    assert records[3].journal == "Journal of Ordinary Studies"
    oa_filters = [
        kwargs.get("params", {}).get("filter", "")
        for url, kwargs in session.calls if "api.openalex.org" in url
    ]
    assert any("primary_location.source.issn:" in value for value in oa_filters)
    saved = json.loads((tmp_path / "flagship-first" / "search_results.json").read_text())
    assert saved["filters"]["flagship_reviews_first"] is True


def test_publishers_filter_acs_and_elsevier_by_doi_prefix(tmp_path):
    def handler(url, kwargs):
        params = kwargs.get("params", {})
        if "api.openalex.org/works" in url:
            return FakeResponse({"results": [
                _oa_item("10.1021/acs.1", "Review ACS", "ACS Catalysis"),
                _oa_item("10.1016/elsevier.1", "Review Elsevier", "Applied Catalysis B"),
                _oa_item("10.1039/rsc.1", "Review RSC", "Chemical Science"),
            ], "meta": {"next_cursor": None}})
        if "api.crossref.org/works" in url:
            return FakeResponse({"message": {"items": []}})
        raise AssertionError(url)

    engine = SearchEngine(session=RoutingSession(handler), run_root=tmp_path)
    records = engine.search(
        "catalysis", publishers=["acs", "elsevier"], include_preprints=False,
        exclude_biomedical_providers=True, max_results=20, run_id="publisher-filter",
    )
    assert {record.publisher for record in records} == {"acs", "elsevier"}
    assert {record.doi for record in records} == {"10.1021/acs.1", "10.1016/elsevier.1"}


def test_crossref_prefix_filter_is_sent_to_provider(tmp_path):
    seen = []

    def handler(url, kwargs):
        params = kwargs.get("params", {})
        if "crossref" in url:
            seen.append(params.get("filter", ""))
            return FakeResponse({"message": {"items": []}})
        raise AssertionError(url)

    engine = SearchEngine(session=RoutingSession(handler), run_root=tmp_path)
    engine._crossref("catalysis", None, None, 10, publisher_prefixes=["10.1021/"], selected_publishers=["acs"])
    assert any("prefix:10.1021" in value for value in seen)


def test_provider_pagination_returns_at_least_50_openalex_and_crossref_records():
    def handler(url, kwargs):
        params = kwargs.get("params", {})
        if "api.openalex.org/works" in url:
            cursor = params.get("cursor")
            page_number = params.get("page", 1)
            offset = (0 if cursor == "*" else 25) if cursor is not None else (page_number - 1) * 25
            page = [
                _oa_item(f"10.5555/oa.{offset + index}", f"Review {offset + index}",
                         "Journal of Pagination", cited=offset + index)
                for index in range(25)
            ]
            return FakeResponse({
                "results": page,
                "meta": {"next_cursor": "page-2" if offset == 0 else None},
            })
        if "api.crossref.org/works" in url:
            cursor = params.get("cursor")
            offset = 0 if cursor == "*" else 25
            items = [{
                "DOI": f"10.6666/cr.{offset + index}",
                "title": [f"Crossref Review {offset + index}"],
                "type": "journal-article",
                "publisher": "Elsevier",
                "container-title": ["Journal of Pagination"],
                "published-print": {"date-parts": [[2025, 1, 1]]},
                "is-referenced-by-count": offset + index,
            } for index in range(25)]
            return FakeResponse({
                "message": {"items": items, "next-cursor": "page-2" if offset == 0 else None}
            })
        raise AssertionError(url)

    session = RoutingSession(handler)
    engine = SearchEngine(session=session)
    oa = engine._openalex("pagination", None, None, 50)
    cr = engine._crossref("pagination", None, None, 50)
    assert len(oa) == 50
    assert len(cr) == 50
    assert len({paper.doi for paper in oa}) == 50
    assert len({paper.doi for paper in cr}) == 50
    assert oa[0].cited_by_count == 0
    assert cr[0].cited_by_count == 0
    assert cr[0].publisher == "elsevier"


def test_citation_and_venue_metadata_roundtrip_with_legacy_compatibility():
    paper = PaperRecord(
        doi="10.1021/example", title="Example review", journal="Chemical Reviews",
        cited_by_count=123, venue_tier=TIER1_FLAGSHIP, publisher="acs",
    )
    saved = paper.to_dict()
    restored = PaperRecord.from_dict(saved)
    assert restored.cited_by_count == 123
    assert restored.venue_tier == TIER1_FLAGSHIP
    assert restored.publisher == "acs"
    legacy = PaperRecord.from_dict({"doi": "10.1234/legacy", "title": "Legacy"})
    assert legacy.cited_by_count is None
    assert legacy.venue_tier == "UNRANKED"
    assert legacy.publisher == "NOT_REPORTED"

    summary = ScoopAuditSummary(
        hypothesis_id="H1", fulltext_read_count=8, high_impact_candidates_count=12,
    )
    payload = summary.to_dict()
    assert payload["fulltext_read_count"] == 8
    assert payload["high_impact_candidates_count"] == 12
    legacy_summary = ScoopAuditSummary.from_dict({"hypothesis_id": "H-legacy"})
    assert legacy_summary.fulltext_read_count == 0
    assert legacy_summary.high_impact_candidates_count == 0


def test_snowball_search_returns_forward_citing_openalex_works(tmp_path):
    seen_filters = []

    def handler(url, kwargs):
        params = kwargs.get("params", {})
        if url.endswith("/https://doi.org/10.1021/seed"):
            return FakeResponse({"id": "https://openalex.org/W123"})
        if "api.openalex.org/works" in url and "cites:W123" in params.get("filter", ""):
            seen_filters.append(params["filter"])
            return FakeResponse({
                "results": [_oa_item("10.1038/citing.1", "Citing work on catalyst durability", "Nature", cited=57)],
                "meta": {"next_cursor": None},
            })
        if "api.openalex.org/works" in url:
            return FakeResponse({"results": [], "meta": {"next_cursor": None}})
        if "api.crossref.org/works" in url:
            return FakeResponse({"message": {"items": [], "next-cursor": None}})
        raise AssertionError(url)

    engine = SearchEngine(session=RoutingSession(handler), run_root=tmp_path)
    records = engine.search(
        "catalyst durability", snowball_dois=["10.1021/seed"],
        include_preprints=False, exclude_biomedical_providers=True,
        max_results=20, run_id="snowball",
    )
    assert [record.doi for record in records] == ["10.1038/citing.1"]
    assert records[0].source == "OpenAlex:snowball"
    assert records[0].cited_by_count == 57
    assert any("cites:W123" in value for value in seen_filters)




def test_crossref_batches_27_issns_into_two_requests_with_mailto():
    observed = []

    def handler(url, kwargs):
        params = kwargs.get("params", {})
        observed.append(params)
        return FakeResponse({"message": {"items": [], "next-cursor": None}})

    issns = [f"0000-{index:04d}" for index in range(27)]
    engine = SearchEngine(
        {"mailto": "maintainer@example.net"},
        session=RoutingSession(handler),
    )
    engine._crossref("surface chemistry AND catalysis", None, None, 20, issns=issns)

    assert len(observed) == 2
    assert all(params["mailto"] == "maintainer@example.net" for params in observed)
    assert sum(params["filter"].count("issn:") for params in observed) == 27
    assert "issn:0000-0000" in observed[0]["filter"]
    assert "issn:0000-0014" in observed[0]["filter"]
    assert "issn:0000-0015" in observed[1]["filter"]
    assert "issn:0000-0026" in observed[1]["filter"]


def test_crossref_429_uses_two_exponential_backoff_retries(monkeypatch):
    import find_problem.search_engine as search_module

    observed = []
    delays = []
    statuses = [429, 429, 200]

    def handler(_url, kwargs):
        observed.append(kwargs["params"])
        status = statuses.pop(0)
        return FakeResponse({"message": {"items": [], "next-cursor": None}}, status_code=status)

    monkeypatch.setattr(search_module.time, "sleep", delays.append)
    engine = SearchEngine(session=RoutingSession(handler))
    assert engine._crossref("catalysis", None, None, 10) == []
    assert len(observed) == 3
    assert delays == [1, 2]


def test_openalex_citation_enrichment_fills_pubmed_and_europepmc_records():
    observed = []

    def handler(url, kwargs):
        params = kwargs.get("params", {})
        observed.append(params)
        return FakeResponse({"results": [
            {
                "doi": "https://doi.org/10.1234/pubmed.1",
                "cited_by_count": 84,
                "primary_topic": {
                    "domain": {"display_name": "Physical Sciences"},
                    "field": {"display_name": "Chemistry"},
                },
            },
            {
                "doi": "https://doi.org/10.1234/europe.2",
                "cited_by_count": 19,
                "primary_topic": {
                    "domain": {"display_name": "Life Sciences"},
                    "field": {"display_name": "Biochemistry"},
                },
            },
        ]})

    records = [
        PaperRecord(doi="10.1234/pubmed.1", title="PubMed record", source="PubMed"),
        PaperRecord(doi="10.1234/europe.2", title="Europe PMC record", source="EuropePMC"),
    ]
    engine = SearchEngine({"mailto": "maintainer@example.net"}, session=RoutingSession(handler))
    engine._enrich_citations_from_openalex(records)

    assert len(observed) == 1
    assert observed[0]["filter"] == (
        "doi:https://doi.org/10.1234/pubmed.1|https://doi.org/10.1234/europe.2"
    )
    assert observed[0]["select"] == "doi,cited_by_count,primary_topic"
    assert observed[0]["per-page"] == 2
    assert records[0].cited_by_count == 84
    assert records[0].subject_areas == ["Physical Sciences", "Chemistry"]
    assert records[1].cited_by_count == 19
    assert records[1].subject_areas == ["Life Sciences", "Biochemistry"]


def test_openalex_and_crossref_clean_boolean_dialect_and_after_year():
    observed = []

    def handler(url, kwargs):
        observed.append((url, kwargs["params"]))
        if "api.openalex.org" in url:
            return FakeResponse({"results": [], "meta": {"next_cursor": None}})
        if "api.crossref.org" in url:
            return FakeResponse({"message": {"items": [], "next-cursor": None}})
        raise AssertionError(url)

    query = "catalyst AND oxygen (NOT carbon) OR after:2020 preprint arXiv ChemRxiv"
    engine = SearchEngine(session=RoutingSession(handler))
    engine._openalex(query, None, None, 10)
    engine._crossref(query, None, None, 10)

    openalex = next(params for url, params in observed if "openalex" in url)
    crossref = next(params for url, params in observed if "crossref" in url)
    assert openalex["search"] == "catalyst oxygen carbon"
    assert "from_publication_date:2020-01-01" in openalex["filter"]
    assert "type:review" not in openalex["filter"]
    assert crossref["query.bibliographic"] == "catalyst oxygen carbon"
    assert "from-pub-date:2020" in crossref["filter"]
    assert all(token not in openalex["search"].casefold() for token in ("and", "or", "not", "chemrxiv", "arxiv"))


def test_chemrxiv_official_api_parses_search_hit_and_maps_preprint_metadata():
    observed = []

    def handler(url, kwargs):
        observed.append((url, kwargs["params"]))
        return FakeResponse({
            "totalCount": 1,
            "itemHits": [{
                "item": {
                    "id": "chemrxiv-item-1",
                    "doi": "10.26434/chemrxiv-2024-bxxhh-v2",
                    "title": "Catalyst reconstruction under operando conditions",
                    "abstract": "An open preprint abstract.",
                    "publishedDate": "2024-06-14T00:00:00.000Z",
                    "submittedDate": "2024-06-13T00:00:00.000Z",
                    "authors": [
                        {"firstName": "Ada", "lastName": "Lovelace"},
                        {"firstName": "Grace", "lastName": "Hopper"},
                    ],
                    "categories": [{"id": "chemistry", "name": "Chemistry"}],
                    "version": "2",
                },
            }],
        })

    engine = SearchEngine(session=RoutingSession(handler))
    records = engine._chemrxiv(
        "catalyst AND reconstruction (NOT irrelevant) after:2022 preprint arXiv ChemRxiv",
        None, None, 80,
    )

    assert len(records) == 1
    record = records[0]
    assert record.doi == "10.26434/chemrxiv-2024-bxxhh-v2"
    assert record.title == "Catalyst reconstruction under operando conditions"
    assert record.journal == "chemRxiv"
    assert record.year == 2024
    assert record.authors == ["Ada Lovelace", "Grace Hopper"]
    assert record.abstract == "An open preprint abstract."
    assert record.subject_areas == ["Chemistry"]
    assert record.is_preprint is True
    assert record.venue_tier == PREPRINT
    assert record.open_access_pdf.endswith(record.doi)
    assert observed[0][0] == "https://chemrxiv.org/engage/chemrxiv/public-api/v1/items"
    assert observed[0][1]["term"] == "catalyst reconstruction irrelevant"
    assert observed[0][1]["limit"] == 50
    assert observed[0][1]["skip"] == 0
    assert observed[0][1]["searchDateFrom"].startswith("2022-01-01")


def test_search_automatically_includes_chemrxiv_when_preprints_enabled(tmp_path, monkeypatch):
    engine = SearchEngine(run_root=tmp_path)
    calls = []
    monkeypatch.setattr(engine, "_openalex", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(engine, "_crossref", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(engine, "_chemrxiv", lambda *args, **kwargs: (
        calls.append((args, kwargs)) or [
            PaperRecord(
                doi="10.26434/chemrxiv-2025-abcde",
                title="A ChemRxiv preprint",
                journal="chemRxiv",
                source="ChemRxiv",
                is_preprint=True,
                cited_by_count=0,
                venue_tier=PREPRINT,
                publisher="chemrxiv",
            )
        ]
    ))
    monkeypatch.setattr(engine, "_arxiv", lambda *_args, **_kwargs: [])

    records = engine.search(
        "catalyst", include_preprints=True, exclude_biomedical_providers=True,
        max_results=10, run_id="chemrxiv-auto",
    )
    report = json.loads((tmp_path / "chemrxiv-auto" / "search_results.json").read_text())
    assert calls
    assert "ChemRxiv" in report["providers"]
    assert [record.source for record in records] == ["ChemRxiv"]



def test_fulltext_readability_below_eighty_percent_caps_anti_scoop():
    from find_problem.topic_scorer import DIMENSION_WEIGHTS, score_topic

    raw = {
        "hypothesis_id": "H-readability",
        "problem_id": "P-readability",
        "scores": {name: 5 for name, _ in DIMENSION_WEIGHTS},
    }
    scoop = {
        "total_candidates_screened": 80,
        "blind_spot_dois": [],
        "fulltext_read_count": 7,
        "nearest_competitors": [{"fulltext_read": index < 7} for index in range(10)],
    }
    card = score_topic(
        raw, scoop_audit=scoop,
        physical_precheck={"temperature": "298 K", "concentration": "0.1 M"},
        gate_results=[],
    )
    anti_scoop = next(item for item in card.dimensions if item.name == "Anti-Scoop Confidence")
    assert anti_scoop.capped_score == 2
    assert "可读率不足 7/10" in (anti_scoop.cap_reason or "")


def test_exact_eighty_percent_fulltext_readability_meets_the_floor():
    from find_problem.topic_scorer import DIMENSION_WEIGHTS, score_topic

    raw = {
        "hypothesis_id": "H-readability-floor",
        "problem_id": "P-readability-floor",
        "scores": {name: 5 for name, _ in DIMENSION_WEIGHTS},
    }
    scoop = {
        "total_candidates_screened": 80,
        "blind_spot_dois": [],
        "fulltext_read_count": 8,
        "nearest_competitors": [{"fulltext_read": index < 8} for index in range(10)],
    }
    card = score_topic(
        raw, scoop_audit=scoop,
        physical_precheck={"temperature": "298 K", "concentration": "0.1 M"},
        gate_results=[],
    )
    anti_scoop = next(item for item in card.dimensions if item.name == "Anti-Scoop Confidence")
    assert anti_scoop.capped_score == 5
    assert anti_scoop.cap_reason is None



def test_publisher_aliases_are_normalized_without_a_doi():
    registry = VenueRegistry()
    assert registry.publisher_for("", "American Chemical Society") == "acs"
    assert registry.publisher_for("", "Royal Society of Chemistry") == "rsc"
    assert registry.publisher_for("", "Oxford University Press") == "oup"
    assert registry.resolve_publishers(["American Chemical Society"])[0] == ["acs"]

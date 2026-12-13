from __future__ import annotations

import json

from find_problem.schemas import PaperRecord, ScoopAuditSummary
from find_problem.search_engine import SearchEngine
from find_problem.venue_registry import (
    TIER1_FLAGSHIP, TIER2_HIGH_IMPACT, VenueRegistry,
)


class FakeResponse:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class RoutingSession:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.handler(url, kwargs)


def _oa_item(doi, title, journal, year=2025, cited=20, issn=None):
    source = {"display_name": journal}
    if issn:
        source["issn"] = [issn]
    return {
        "doi": "https://doi.org/" + doi,
        "title": title,
        "publication_year": year,
        "cited_by_count": cited,
        "type": "review",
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
            if "primary_location.source.issn:" in params.get("filter", ""):
                return FakeResponse({"results": [
                    _oa_item("10.1021/cr.1", "Review of surface chemistry", "Chem. Rev.", issn="0009-2665"),
                    _oa_item("10.1039/cs.1", "Review of materials chemistry", "Chem. Soc. Rev.", issn="0306-0012"),
                    _oa_item("10.1038/nrc.1", "Review of catalytic materials", "Nat. Rev. Chem.", issn="2397-3358"),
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
            offset = 0 if cursor == "*" else 25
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

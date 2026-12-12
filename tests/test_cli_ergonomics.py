import json

from find_problem import fetcher as fetcher_module
from find_problem.cli import main
from find_problem.schemas import FetchResult, PaperRecord
from find_problem.search_engine import SearchEngine


def test_fetch_merges_existing_results_and_replaces_same_doi(tmp_path, monkeypatch, capsys):
    output_dir = tmp_path / "fetched"
    output_dir.mkdir()
    summary_path = output_dir / "fetch_results.json"
    summary_path.write_text(json.dumps({
        "result_count": 2,
        "results": [
            {"doi": "10.1000/kept", "main_status": "OK"},
            {
                "doi": "https://doi.org/10.1000/updated",
                "main_status": "ACCESS_FAILED",
                "error_reason": "previous attempt",
            },
        ],
    }), encoding="utf-8")

    class FakeFetcher:
        def __init__(self, config=None):
            self.config = config

        def fetch(self, doi, target_dir, **kwargs):
            return FetchResult(
                doi=doi,
                main_status="OK",
                main_pdf_path=str(target_dir / "new.pdf"),
                method_used="test",
            )

    monkeypatch.setattr(fetcher_module, "LiteratureFetcher", FakeFetcher)
    result = main([
        "fetch", "--doi", "10.1000/updated",
        "--output-dir", str(output_dir),
    ])
    assert result == 0
    capsys.readouterr()

    saved = json.loads(summary_path.read_text(encoding="utf-8"))
    rows = saved["results"]
    assert saved["result_count"] == 2
    assert saved["success_count"] == 2
    assert [row["doi"] for row in rows] == ["10.1000/kept", "10.1000/updated"]
    assert rows[1]["main_status"] == "OK"
    assert rows[1]["main_pdf_path"].endswith("new.pdf")


def test_search_appends_history_when_run_id_is_reused(tmp_path, monkeypatch):
    engine = SearchEngine(config={}, run_root=tmp_path)

    def openalex(query, year_from, year_to, limit, reviews_only=False):
        return [PaperRecord(
            doi=f"10.2000/{query.replace(' ', '-')}",
            title=f"Result for {query}",
            source="OpenAlex",
        )]

    monkeypatch.setattr(engine, "_openalex", openalex)
    monkeypatch.setattr(engine, "_crossref", lambda *args, **kwargs: [])
    monkeypatch.setattr(engine, "_pubmed", lambda *args, **kwargs: [])
    monkeypatch.setattr(engine, "_europe_pmc", lambda *args, **kwargs: [])
    monkeypatch.setattr(engine, "_arxiv", lambda *args, **kwargs: [])

    engine.search("first query", run_id="same-run")
    engine.search("second query", run_id="same-run")

    run_dir = tmp_path / "same-run"
    latest = json.loads((run_dir / "search_results.json").read_text(encoding="utf-8"))
    history = [
        json.loads(line)
        for line in (run_dir / "search_history.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert latest["query"] == "second query"
    assert len(history) == 2
    assert [row["query"] for row in history] == ["first query", "second query"]
    assert history[0]["filters"] == history[1]["filters"]
    assert history[0]["result_dois"] == ["10.2000/first-query"]
    assert history[1]["result_dois"] == ["10.2000/second-query"]

from find_problem.schemas import (
    ExtractedPaper, FetchResult, OpenProblem, PaperSection, Provenance,
    ResolutionStatus, StatedLimitation,
)
from find_problem.gap_verifier import build_gap_verification_queries, evaluate_gap_resolution
from find_problem.review_miner import build_review_mining_llm_prompt, extract_open_problems_from_review
from find_problem.search_engine import SearchEngine


def provenance(doi="10.1000/review", section="Outlook", figure_table="NOT_REPORTED"):
    return Provenance(doi=doi, section=section, figure_table=figure_table)


def sample_problem():
    source = provenance()
    quote = (
        "The origin of the long-term degradation remains poorly understood under "
        "realistic cycling conditions."
    )
    return OpenProblem(
        problem_id="OP-test", statement=quote, field_context="Outlook",
        review_doi=source.doi, review_year=2022,
        provenance=source, source_excerpt=quote,
    )


def test_reviews_only_uses_provider_filters_and_metadata_fallbacks(tmp_path):
    engine = SearchEngine(session=object(), run_root=tmp_path)
    calls = []

    def fake_get_json(provider, url, params, headers=None):
        calls.append((provider, dict(params)))
        if provider == "OpenAlex":
            return {"results": [{
                "doi": "https://doi.org/10.1000/review", "title": "A technical review",
                "publication_year": 2025, "authorships": [], "locations": [],
                "abstract_inverted_index": {"review": [0]},
            }]}
        if provider == "Crossref":
            return {"message": {"items": [
                {"type": "journal-article", "title": ["A comprehensive review of the process"],
                 "DOI": "10.1000/crossref", "published-online": {"date-parts": [[2025]]}},
                {"type": "journal-article", "title": ["A new experimental result"],
                 "DOI": "10.1000/primary", "published-online": {"date-parts": [[2025]]}},
            ]}}
        if provider == "PubMed":
            return {"esearchresult": {"idlist": []}}
        if provider == "EuropePMC":
            return {"resultList": {"result": [
                {"title": "A perspective on the field", "pubTypeList": ["review"],
                 "doi": "10.1000/europe-review", "firstPublicationDate": "2025-01-01"},
                {"title": "A new experiment", "pubTypeList": ["research-article"],
                 "doi": "10.1000/europe-primary", "firstPublicationDate": "2025-01-01"},
            ]}}
        raise AssertionError(provider)

    engine._get_json = fake_get_json
    records = engine.search("battery degradation", reviews_only=True, max_results=20)
    assert {record.doi for record in records} == {
        "10.1000/review", "10.1000/crossref", "10.1000/europe-review"
    }
    openalex_params = [
        params for provider, params in calls if provider == "OpenAlex"
    ]
    # Citation enrichment is now a second OpenAlex request; inspect the review-search
    # request independently rather than assuming one call per provider.
    assert any("type:review" in params.get("filter", "") for params in openalex_params)
    assert any(
        params.get("select") == "doi,cited_by_count,primary_topic"
        for params in openalex_params
    )
    pubmed_params = next(params for provider, params in calls if provider == "PubMed")
    assert "Review[pt]" in pubmed_params["term"]
    assert len(records) == 3


def test_review_mining_prioritizes_outlook_and_preserves_verbatim_provenance():
    review_doi = "10.1000/review"
    outlook = provenance(review_doi, "Outlook", "Figure 4")
    introduction = provenance(review_doi, "Introduction")
    limitation = provenance(review_doi, "Limitations", "Table 2")
    outlook_sentence = (
        "The origin of the long-term degradation remains poorly understood under realistic "
        "cycling conditions."
    )
    limitation_sentence = (
        "A reproducible operando protocol remains a major challenge for comparing devices "
        "across different laboratories."
    )
    paper = ExtractedPaper(
        doi=review_doi,
        sections=[
            PaperSection(
                "Introduction",
                "This review aims to summarize the current state of the field. "
                "The outlook is broad and more work is needed.",
                introduction,
            ),
            PaperSection("Outlook", "The field has progressed rapidly. " + outlook_sentence, outlook),
        ],
        stated_limitations=[StatedLimitation(limitation_sentence, limitation)],
    )
    mined = extract_open_problems_from_review(paper, review_year=2024)
    assert len(mined) == 2
    assert mined[0].field_context == "Outlook"
    assert mined[0].source_excerpt == outlook_sentence
    assert mined[0].statement == outlook_sentence
    assert mined[0].provenance == outlook
    assert mined[1].provenance == limitation
    assert all(item.review_doi == review_doi for item in mined)


def test_review_mining_rejects_generic_future_work_courtesy_and_foreign_doi():
    review_doi = "10.1000/review"
    paper = ExtractedPaper(
        doi=review_doi,
        sections=[
            PaperSection(
                "Challenges",
                "Future work should continue to explore this general topic in future studies.",
                provenance(review_doi, "Challenges"),
            ),
            PaperSection(
                "Outlook",
                "A decisive question remains unresolved for long-duration industrial cycling "
                "under realistic operating conditions.",
                provenance("10.1000/unrelated", "Outlook"),
            ),
        ],
    )
    assert extract_open_problems_from_review(paper, review_year=2024) == []


def test_review_llm_prompt_requires_exact_local_spans():
    source = provenance()
    excerpt = "An important industrial bottleneck remains unresolved at practical scale."
    paper = ExtractedPaper(doi=source.doi, sections=[PaperSection("Challenges", excerpt, source)])
    prompt = build_review_mining_llm_prompt(paper)
    assert excerpt in prompt
    assert "verbatim" in prompt.lower()
    assert "provenance.doi, provenance.section, and provenance.figure_table unchanged" in prompt


def test_gap_queries_cover_inclusive_post_review_window():
    queries = build_gap_verification_queries(sample_problem(), current_year=2026)
    assert len(queries) == 3
    assert all("after:2021" in query for query in queries)
    assert any("mechanism" in query and "kinetics" in query for query in queries)
    assert any("resolved" in query and "selectivity" in query for query in queries)
    assert all(f'"{sample_problem().statement}"' not in query for query in queries)
    assert any('"degradation"' in query and '"cycling"' in query for query in queries)
    assert any('"Outlook"' in query for query in queries)


def test_gap_resolution_solved_requires_verbatim_quote_and_full_provenance():
    problem = sample_problem()
    doi = "10.1000/latest"
    source = provenance(doi, "Results", "Figure 3")
    excerpt = (
        "A validated degradation model now predicts the dominant pathway across the tested "
        "temperature and cycling range."
    )
    paper = ExtractedPaper(
        doi=doi, sections=[PaperSection("Results", "The study establishes that " + excerpt, source)]
    )
    result = evaluate_gap_resolution(problem, [paper], resolutions={
        problem.problem_id: {
            "status": "SOLVED",
            "answer_summary": "A validated model addresses the stated degradation mechanism.",
            "evidence": [{
                "doi": doi, "source_excerpt": excerpt, "provenance": source.to_dict(),
            }],
        }
    })
    assert result.status is ResolutionStatus.SOLVED
    assert result.provenance == [source]
    assert result.checked_dois == [doi]


def test_gap_resolution_partially_solved_status_is_preserved():
    problem = sample_problem()
    doi = "10.1000/latest"
    source = provenance(doi, "Discussion", "Table 1")
    excerpt = "The proposed route improves stability at moderate cycling rates."
    paper = ExtractedPaper(doi=doi, sections=[PaperSection("Discussion", excerpt, source)])
    result = evaluate_gap_resolution(problem, [paper], resolutions={
        "status": "PARTIALLY_SOLVED",
        "summary": "Partial progress only.",
        "evidence": [{"doi": doi, "excerpt": excerpt, "provenance": source.to_dict()}],
    })
    assert result.status is ResolutionStatus.PARTIALLY_SOLVED


def test_gap_resolution_unresolved_when_no_satisfactory_corroborated_answer():
    problem = sample_problem()
    paper = ExtractedPaper(
        doi="10.1000/latest",
        sections=[PaperSection(
            "Results",
            "The parameter was measured, but the underlying origin remains outside this study.",
            provenance("10.1000/latest", "Results"),
        )],
    )
    result = evaluate_gap_resolution(problem, [paper])
    assert result.status is ResolutionStatus.UNRESOLVED
    assert not result.provenance


def test_gap_resolution_blocked_when_all_key_latest_records_are_access_failed():
    problem = sample_problem()
    papers = [ExtractedPaper(doi="10.1000/latest-a"), ExtractedPaper(doi="10.1000/latest-b")]
    fetches = [
        FetchResult(doi="10.1000/latest-a", main_status="ACCESS_FAILED"),
        FetchResult(doi="10.1000/latest-b", main_status="ACCESS_FAILED"),
    ]
    result = evaluate_gap_resolution(problem, papers, fetches)
    assert result.status is ResolutionStatus.BLOCKED_ACCESS
    assert set(result.checked_dois) == {"10.1000/latest-a", "10.1000/latest-b"}


def test_gap_resolution_rejects_fabricated_quote_or_inconsistent_provenance():
    problem = sample_problem()
    doi = "10.1000/latest"
    source = provenance(doi, "Results", "Figure 1")
    paper = ExtractedPaper(
        doi=doi, sections=[PaperSection("Results", "The method is effective in the tested range.", source)]
    )
    result = evaluate_gap_resolution(problem, [paper], resolutions={
        "status": "SOLVED",
        "evidence": [{
            "doi": doi, "source_excerpt": "This paper solves every known limitation.",
            "provenance": source.to_dict(),
        }],
    })
    assert result.status is ResolutionStatus.UNRESOLVED


def test_review_gap_cli_arguments_are_available():
    from find_problem.cli import COMMAND_NAMES, build_parser
    parser = build_parser()
    assert {"mine-reviews", "verify-gaps"}.issubset(COMMAND_NAMES)
    assert parser.parse_args(["search", "--query", "battery", "--reviews-only"]).reviews_only
    assert parser.parse_args([
        "mine-reviews", "--extracted-paper", "paper.json", "--review-year", "2024"
    ]).review_year == 2024
    assert parser.parse_args([
        "mine-reviews", "--extracted-paper", "paper.json",
        "--emit-llm-prompt", "prompt.txt",
    ]).emit_llm_prompt == "prompt.txt"
    assert parser.parse_args(["verify-gaps", "--problems", "problems.json"]).problems == "problems.json"


def test_mine_reviews_cli_writes_open_problem_json(tmp_path, capsys):
    import json
    from find_problem.cli import main

    doi = "10.1000/cli-review"
    quote = "A stable operando benchmark remains a major challenge across different laboratories."
    paper = ExtractedPaper(
        doi=doi,
        sections=[PaperSection("Outlook", quote, provenance(doi, "Outlook", "Figure 2"))],
    )
    source = tmp_path / "extracted.json"
    source.write_text(json.dumps(paper.to_dict()), encoding="utf-8")
    output = tmp_path / "open_problems.json"

    assert main([
        "mine-reviews", "--extracted-paper", str(source),
        "--review-year", "2024", "--output", str(output),
    ]) == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["problem_count"] == 1
    assert payload["problems"][0]["source_excerpt"] == quote
    assert "open_problems.json" in capsys.readouterr().out


def test_verify_gaps_cli_writes_query_plan_when_no_recent_corpus_exists(tmp_path, monkeypatch):
    import json
    from find_problem.cli import main

    monkeypatch.chdir(tmp_path)
    problem = sample_problem()
    source = tmp_path / "open_problems.json"
    source.write_text(json.dumps({"problems": [problem.to_dict()]}), encoding="utf-8")
    output = tmp_path / "gap_report.json"

    assert main([
        "verify-gaps", "--problems", str(source),
        "--run-id", "review-gap-plan", "--output", str(output),
    ]) == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["mode"] == "query_plan"
    assert report["query_plan"][0]["year_from"] == 2022
    assert len(report["query_plan"][0]["queries"]) == 3


def test_verify_gaps_cli_marks_all_failed_fetches_as_blocked_access(tmp_path, monkeypatch):
    import json
    from find_problem.cli import main

    monkeypatch.chdir(tmp_path)
    problem = sample_problem()
    source = tmp_path / "open_problems.json"
    source.write_text(json.dumps({"problems": [problem.to_dict()]}), encoding="utf-8")
    run_dir = tmp_path / "runs" / "review-gap-blocked"
    run_dir.mkdir(parents=True)
    (run_dir / "fetch_results.json").write_text(json.dumps({"results": [
        {"doi": "10.1000/fail-a", "main_status": "ACCESS_FAILED"},
        {"doi": "10.1000/fail-b", "main_status": "ACCESS_FAILED"},
    ]}), encoding="utf-8")
    output = tmp_path / "gap_report.json"

    assert main([
        "verify-gaps", "--problems", str(source),
        "--run-id", "review-gap-blocked", "--output", str(output),
    ]) == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["mode"] == "evaluation"
    assert report["results"][0]["status"] == "BLOCKED_ACCESS"
    assert set(report["results"][0]["checked_dois"]) == {"10.1000/fail-a", "10.1000/fail-b"}


def test_gap_resolution_does_not_accept_case_changed_excerpt_as_verbatim():
    problem = sample_problem()
    doi = "10.1000/latest-case"
    source = provenance(doi, "Results", "Paragraph 2")
    exact = "The new protocol reduces degradation during long-duration cycling."
    paper = ExtractedPaper(doi=doi, sections=[PaperSection("Results", exact, source)])
    result = evaluate_gap_resolution(problem, [paper], resolutions={
        "status": "SOLVED",
        "evidence": [{
            "doi": doi,
            "source_excerpt": exact.upper(),
            "provenance": source.to_dict(),
        }],
    })
    assert result.status is ResolutionStatus.UNRESOLVED


def test_review_mining_captures_expanded_disagreement_and_barrier_signals():
    review_doi = "10.1000/review-signals"
    sentences = [
        "The mechanism remains controversial for long-duration electrochemical cycling under realistic conditions.",
        "The catalytic pathway remains debated across different operando measurements and environments.",
        "The origin of degradation remains elusive under realistic cycling conditions.",
        "An ambiguity in active-site assignment complicates interpretation of operando spectra.",
        "The active phase assignment remains ambiguous across multiple spectroscopic methods.",
        "A discrepancy between measured kinetics and calculations persists under operating conditions.",
        "Contradictory reports prevent consensus about the dominant catalytic pathway.",
        "It is difficult to distinguish active intermediates under working conditions.",
        "The impurity effect hinders reliable comparison across catalyst studies.",
        "A critical barrier is the unstable operando reference during cycling.",
        "A key challenge is assigning the active site during turnover.",
        "There is an urgent need for reliable operando benchmarks during cycling.",
        "The role of surface reconstruction is far from clear under bias.",
        "The mechanism is still debated under realistic electrochemical environments.",
    ]
    paper = ExtractedPaper(
        doi=review_doi,
        sections=[PaperSection(
            "Challenges", " ".join(sentences), provenance(review_doi, "Challenges")
        )],
    )
    mined = extract_open_problems_from_review(paper, review_year=2025)
    assert len(mined) == len(sentences)
    assert {item.source_excerpt for item in mined} == set(sentences)


def test_mine_reviews_cli_can_export_constrained_llm_prompt(tmp_path, capsys):
    import json
    from find_problem.cli import main

    doi = "10.1000/prompt-export"
    quote = "A reproducible operando benchmark remains a major challenge during cycling."
    paper = ExtractedPaper(
        doi=doi,
        sections=[PaperSection("Outlook", quote, provenance(doi, "Outlook", "Figure 1"))],
    )
    source = tmp_path / "extracted.json"
    source.write_text(json.dumps(paper.to_dict()), encoding="utf-8")
    output = tmp_path / "open_problems.json"
    prompt_path = tmp_path / "agent" / "review_mining_prompt.txt"

    assert main([
        "mine-reviews", "--extracted-paper", str(source),
        "--review-year", "2025", "--output", str(output),
        "--emit-llm-prompt", str(prompt_path),
    ]) == 0
    prompt = prompt_path.read_text(encoding="utf-8")
    assert quote in prompt
    assert "HARD QUOTATION / PROVENANCE RULES" in prompt
    assert "provenance.doi, provenance.section, and provenance.figure_table unchanged" in prompt
    assert "llm_prompt_file" in capsys.readouterr().out

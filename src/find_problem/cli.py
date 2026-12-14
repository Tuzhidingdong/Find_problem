"""Executable CLI for search, retrieval, extraction, falsification, and readiness checks."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CommandHandler = Callable[[argparse.Namespace], int]
COMMAND_NAMES = ("search", "scoop-scan", "resolve-blindspots", "fetch", "check-publishers", "extract", "audit", "doctor", "mine-reviews", "verify-gaps", "loop", "report", "run")


def _load_config(path: str | None) -> dict[str, Any]:
    """Load an optional YAML config. A missing default config means use defaults."""
    if not path:
        return {}
    config_path = Path(path).expanduser()
    if not config_path.is_file():
        return {}
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - covered by doctor in minimal installs
        raise RuntimeError("PyYAML is required to read the source configuration") from exc
    payload = yaml.safe_load(config_path.read_text(encoding="utf-8-sig")) or {}
    if not isinstance(payload, dict):
        raise ValueError(f"configuration must contain a YAML mapping: {config_path}")
    return payload


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _safe_stem(value: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value)).strip("._-")
    return stem[:100] or "report"


def _search(args: argparse.Namespace) -> int:
    try:
        from find_problem.search_engine import SearchEngine

        config = _load_config(args.config)
        configured_limit = (config.get("search") or {}).get("default_limit", 20)
        limit = args.limit if args.limit is not None else int(configured_limit)
        if limit < 1:
            raise ValueError("--limit must be greater than zero")
        run_id = args.run_id or (
            datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        )
        engine = SearchEngine(config=config, run_root=args.output_root)
        search_options = {
            "year_from": args.year_from,
            "year_to": args.year_to,
            "journal": args.journal,
            "max_results": limit,
            "run_id": run_id,
            "output_root": args.output_root,
        }
        # Preserve injected legacy SearchEngine handlers unless the opt-in flag is set.
        if bool(getattr(args, "reviews_only", False)):
            search_options["reviews_only"] = True
        if not bool(getattr(args, "include_preprints", True)):
            search_options["include_preprints"] = False
        if getattr(args, "publishers", None):
            search_options["publishers"] = [
                value.strip() for value in str(args.publishers).split(",") if value.strip()
            ]
        if getattr(args, "snowball_doi", None):
            search_options["snowball_dois"] = list(args.snowball_doi)
        if bool(getattr(args, "reviews_only", False)):
            search_options["flagship_reviews_first"] = not bool(
                getattr(args, "no_flagship_reviews_first", False)
            )
        records = engine.search(args.query, **search_options)
        result_path = Path(args.output_root) / run_id / "search_results.json"
        print(json.dumps({
            "run_id": run_id,
            "result_count": len(records),
            "results_file": str(result_path),
            "provider_errors": engine.last_errors,
            "results": [record.to_dict() for record in records],
        }, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"search: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


def _manifest_items(payload: Any) -> list[dict[str, Any]]:
    """Accept a top-level list or a mapping containing cases/items."""
    if isinstance(payload, list):
        raw_items = payload
    elif isinstance(payload, dict):
        if "cases" in payload:
            raw_items = payload["cases"]
        elif "items" in payload:
            raw_items = payload["items"]
        elif "doi" in payload:
            raw_items = [payload]
        else:
            raise ValueError("manifest must be a list or contain a 'cases' or 'items' list")
    else:
        raise ValueError("manifest must be a JSON/YAML list or mapping")

    if isinstance(raw_items, dict):
        raw_items = [
            ({"doi": key, **value} if isinstance(value, dict) else {"doi": key})
            for key, value in raw_items.items()
        ]
    if not isinstance(raw_items, list):
        raise ValueError("manifest 'cases'/'items' must be a list or mapping")

    items: list[dict[str, Any]] = []
    for index, item in enumerate(raw_items):
        if isinstance(item, str):
            item = {"doi": item}
        if not isinstance(item, dict) or not str(item.get("doi", "")).strip():
            raise ValueError(f"manifest entry {index} must be an object containing a DOI")
        items.append(item)
    if not items:
        raise ValueError("manifest contains no DOI entries")
    return items


def _fetch(args: argparse.Namespace) -> int:
    try:
        from find_problem.fetcher import LiteratureFetcher
        from find_problem.schemas import FetchResult, PaperRecord
        from find_problem.search_engine import normalize_doi

        config = _load_config(args.config)
        output_dir = Path(args.output_dir)
        fetcher = LiteratureFetcher(config=config)
        if args.doi:
            entries = [{"doi": args.doi}]
        else:
            manifest_path = Path(args.manifest).expanduser()
            if not manifest_path.is_file():
                raise FileNotFoundError(f"manifest not found: {manifest_path}")
            # YAML is a superset of JSON and permits the same manifest in either format.
            import yaml
            manifest_payload = yaml.safe_load(manifest_path.read_text(encoding="utf-8-sig"))
            entries = _manifest_items(manifest_payload)

        results = []
        allowed_paper_fields = {
            "doi", "title", "authors", "journal", "year", "abstract",
            "urls", "open_access_pdf", "si_urls", "source", "is_preprint",
        }
        for entry in entries:
            doi = str(entry["doi"]).strip()
            paper_data = entry.get("paper") if isinstance(entry.get("paper"), dict) else entry
            paper_fields = {
                key: value for key, value in paper_data.items() if key in allowed_paper_fields
            } if isinstance(paper_data, dict) else {}
            paper = PaperRecord.from_dict({"doi": doi, **paper_fields}) if len(paper_fields) > 1 else None
            try:
                fetch_options = {
                    "paper": paper,
                    "include_si": args.include_si,
                    "require_pdf": args.require_pdf,
                    "oa_only": args.oa_only,
                    "max_vpn_downloads": args.max_vpn_downloads,
                }
                if getattr(args, "allow_vpn_pdf", False):
                    fetch_options["allow_vpn_pdf"] = True
                cdp_html = bool(
                    getattr(args, "cdp_html", False) or getattr(args, "save_figures", False)
                )
                save_figures = bool(getattr(args, "save_figures", False))
                # Keep the injected/legacy fetcher call contract unchanged unless a new
                # CDP feature is explicitly requested.
                if cdp_html or save_figures:
                    fetch_options.update({
                        "cdp_html": cdp_html,
                        "save_figures": save_figures,
                    })
                result = fetcher.fetch(doi, output_dir, **fetch_options)
            except Exception as exc:
                result = FetchResult(
                    doi=doi,
                    main_status="ACCESS_FAILED",
                    error_reason=f"fetch_failed:{type(exc).__name__}",
                )
            results.append(result.to_dict())

        batch_result_count = len(results)
        batch_success_count = sum(item["main_status"] == "OK" for item in results)
        summary_path = output_dir / "fetch_results.json"

        # Keep the run's prior retrieval history and replace only matching DOI rows.
        previous_rows: list[dict[str, Any]] = []
        if summary_path.is_file():
            previous_payload = json.loads(summary_path.read_text(encoding="utf-8-sig"))
            if isinstance(previous_payload, list):
                previous_rows = previous_payload
            elif isinstance(previous_payload, dict):
                candidate_rows = previous_payload.get("results", [])
                if isinstance(candidate_rows, list):
                    previous_rows = candidate_rows

        merged_rows: list[dict[str, Any]] = []
        doi_positions: dict[str, int] = {}
        for item in [*previous_rows, *results]:
            if not isinstance(item, dict):
                continue
            doi_key = normalize_doi(item.get("doi"))
            if doi_key and doi_key in doi_positions:
                merged_rows[doi_positions[doi_key]] = item
            else:
                if doi_key:
                    doi_positions[doi_key] = len(merged_rows)
                merged_rows.append(item)

        succeeded = sum(item.get("main_status") == "OK" for item in merged_rows)
        summary = {
            "result_count": len(merged_rows),
            "success_count": succeeded,
            "failed_count": len(merged_rows) - succeeded,
            "results": merged_rows,
        }
        _write_json(summary_path, summary)
        summary["results_file"] = str(summary_path)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if batch_success_count == batch_result_count else 1
    except Exception as exc:
        print(f"fetch: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


def _extract(args: argparse.Namespace) -> int:
    try:
        from find_problem.extractor import LiteratureExtractor

        html_path = getattr(args, "html", None)
        figures_dir = getattr(args, "figures_dir", None)
        export_dir = getattr(args, "export_wechat_bundle", None)
        if not args.pdf and not args.xml and not html_path:
            raise ValueError("provide at least one of --pdf, --xml, or --html")
        input_paths = [args.pdf, args.xml, html_path, *(args.si_pdf or [])]
        missing = [str(path) for path in input_paths if path and not Path(path).expanduser().is_file()]
        if missing:
            raise FileNotFoundError("input file(s) not found: " + ", ".join(missing))

        output = Path(args.output).expanduser()
        if output.suffix.lower() == ".json":
            output_json = output
        else:
            output_json = output / f"{_safe_stem(args.doi)}.json"
        paper = LiteratureExtractor().extract(
            args.doi,
            pdf_path=args.pdf,
            xml_path=args.xml,
            html_path=html_path,
            figures_dir=figures_dir,
            si_pdf_paths=args.si_pdf,
            output_json=output_json,
        )
        bundle_path = None
        if export_dir:
            if not html_path:
                raise ValueError("--export-wechat-bundle requires --html")
            from find_problem.wechat_parity import export_wechat_bundle
            bundle = export_wechat_bundle(
                html_path, export_dir, figures_dir=figures_dir, doi=args.doi,
            )
            bundle_path = str(Path(export_dir).expanduser() / "full_paper_bundle.json")
        print(json.dumps({
            "doi": paper.doi,
            "section_count": len(paper.sections),
            "figure_table_count": len(paper.figures_tables),
            "quantitative_claim_count": len(paper.quantitative_claims),
            "limitation_count": len(paper.stated_limitations),
            "output_file": str(output_json),
            "wechat_bundle_file": bundle_path,
        }, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"extract: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


def _matching_provenance(paper: Any, excerpt: str) -> Any | None:
    """Return provenance only when the supplied excerpt is present in an extracted source."""
    normalized = re.sub(r"\s+", " ", excerpt).strip().casefold()
    if not normalized:
        return None
    for collection, text_key in (
        ("sections", "text"),
        ("figures_tables", "caption"),
        ("quantitative_claims", "claim"),
        ("stated_limitations", "text"),
    ):
        for source in getattr(paper, collection, []) or []:
            source_text = re.sub(
                r"\s+", " ", str(getattr(source, text_key, "") or "")
            ).strip().casefold()
            if normalized in source_text:
                provenance = getattr(source, "provenance", None)
                if provenance is not None:
                    return provenance
    return None


def _audit_markdown(report: dict[str, Any]) -> str:
    gate = report["provenance_gate"]
    matrix = report["falsification"]
    mining = report["anomaly_mining"]
    lines = [
        f"# Scientific falsification audit: {report['hypothesis_id']}",
        "",
        f"- **Claim:** {report['claim']}",
        f"- **Target system:** {report['target_system']}",
        f"- **Provenance gate:** {'PASS' if gate['passed'] else 'FAIL'}",
        f"- **Checked claims:** {gate['checked_claims']}",
        f"- **Detected anomalies:** {len(mining['anomalies'])}",
        f"- **Quantitative benchmarks:** {len(mining['benchmarks'])}",
        f"- **Cross-paper contradictions:** {len(mining['contradictions'])}",
        "",
        "## Adversarial search plan",
        "",
    ]
    for vector in matrix["query_plan"]["attack_vectors"]:
        lines.extend([f"### {vector['title']}", "", vector["objective"], ""])
        lines.extend(f"- {query}" for query in vector["queries"])
        lines.append("")
    lines.extend(["## Counter-evidence supplied", ""])
    if report["counter_evidence"]:
        lines.extend(f"- {item}" for item in report["counter_evidence"])
    else:
        lines.append("- None supplied.")
    lines.extend(["", "## Provenance violations", ""])
    if gate["violations"]:
        for violation in gate["violations"]:
            lines.append(
                f"- **{violation['code']}** — {violation['message']} "
                f"(DOI: {violation['doi'] or 'NOT_REPORTED'})"
            )
    else:
        lines.append("- None.")
    lines.extend([
        "",
        "## Decision",
        "",
        (
            "The provenance gate passed for the submitted claim."
            if gate["passed"]
            else "The provenance gate failed. Do not promote this claim to a verified dossier."
        ),
        "",
        "The adversarial matrix is a search plan, not evidence that the searches have been completed.",
        "",
    ])
    return "\n".join(lines)


def _audit(args: argparse.Namespace) -> int:
    try:
        from find_problem.anomaly_miner import mine_anomalies
        from find_problem.falsification_engine import run_falsification_audit
        from find_problem.provenance_gate import verify_claims
        from find_problem.schemas import ExtractedPaper

        corpus = []
        if args.extracted_paper:
            paper_path = Path(args.extracted_paper).expanduser()
            if not paper_path.is_file():
                raise FileNotFoundError(f"extracted paper not found: {paper_path}")
            paper_data = json.loads(paper_path.read_text(encoding="utf-8-sig"))
            corpus.append(ExtractedPaper.from_dict(paper_data))

        source_excerpt = args.source_excerpt or args.claim
        provenance = _matching_provenance(corpus[0], source_excerpt) if corpus else None
        gate_claim: dict[str, Any] = {"claim": args.claim}
        if provenance is not None:
            gate_claim["provenance"] = provenance.to_dict()
            gate_claim["evidence"] = source_excerpt
        gate_report = verify_claims([gate_claim], corpus)

        mining = mine_anomalies(corpus)
        findings = {}
        if args.evidence:
            findings["direct_counterexamples"] = {
                "status": "PENDING",
                "decision": "PENDING",
                "evidence": list(args.evidence),
                "notes": "User-supplied counter-evidence; source inspection is not yet marked complete.",
            }
        target_system = args.target_system or "unspecified target system"
        matrix = run_falsification_audit(
            args.claim, target_system, findings=findings,
        )
        report = {
            "hypothesis_id": args.hypothesis_id,
            "claim": args.claim,
            "target_system": target_system,
            "counter_evidence": list(args.evidence),
            "anomaly_mining": mining.to_dict(),
            "falsification": matrix.to_dict(),
            "provenance_gate": gate_report.to_dict(),
        }

        output_dir = Path(args.output_dir).expanduser()
        stem = _safe_stem(args.hypothesis_id) + "_audit_report"
        json_path = output_dir / f"{stem}.json"
        markdown_path = output_dir / f"{stem}.md"
        _write_json(json_path, report)
        markdown_path.parent.mkdir(parents=True, exist_ok=True)
        markdown_path.write_text(_audit_markdown(report), encoding="utf-8")
        print(json.dumps({
            "provenance_gate": "PASS" if gate_report.passed else "FAIL",
            "json_report": str(json_path),
            "markdown_report": str(markdown_path),
            "anomaly_count": len(mining.anomalies),
            "benchmark_count": len(mining.benchmarks),
        }, ensure_ascii=False, indent=2))
        return 0 if gate_report.passed else 1
    except Exception as exc:
        print(f"audit: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1



def _mine_reviews(args: argparse.Namespace) -> int:
    """Extract local review open-problem candidates with source spans and provenance."""
    try:
        from find_problem.review_miner import (
            build_review_mining_llm_prompt, extract_open_problems_from_review,
        )
        from find_problem.schemas import ExtractedPaper

        source_path = Path(args.extracted_paper).expanduser()
        if not source_path.is_file():
            raise FileNotFoundError(f"extracted paper not found: {source_path}")
        paper = ExtractedPaper.from_dict(json.loads(source_path.read_text(encoding="utf-8-sig")))
        review_year = args.review_year or datetime.now(timezone.utc).year
        problems = extract_open_problems_from_review(paper, review_year=review_year)
        prompt_path = None
        if getattr(args, "emit_llm_prompt", None):
            prompt_path = Path(args.emit_llm_prompt).expanduser()
            prompt_path.parent.mkdir(parents=True, exist_ok=True)
            temporary_prompt = prompt_path.with_suffix(prompt_path.suffix + ".tmp")
            temporary_prompt.write_text(
                build_review_mining_llm_prompt(paper), encoding="utf-8"
            )
            temporary_prompt.replace(prompt_path)
        run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        output_path = (
            Path(args.output).expanduser()
            if args.output else Path("runs") / run_id / "open_problems.json"
        )
        _write_json(output_path, {
            "review_doi": paper.doi,
            "review_year": review_year,
            "problem_count": len(problems),
            "problems": [item.to_dict() for item in problems],
            # Keep the source paper alongside mined problems so later gates can verify
            # original review excerpts without trusting detached LLM-provided metadata.
            "review_paper": paper.to_dict(),
        })
        print(json.dumps({
            "review_doi": paper.doi,
            "problem_count": len(problems),
            "output_file": str(output_path),
            "llm_prompt_file": str(prompt_path) if prompt_path else None,
        }, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"mine-reviews: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


def _read_optional_json(paths: Sequence[Path]) -> tuple[Any | None, Path | None]:
    for path in paths:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8-sig")), path
    return None, None


def _verify_gaps(args: argparse.Namespace) -> int:
    """Emit a post-review search plan or evaluate locally extracted later literature."""
    try:
        from find_problem.gap_verifier import build_gap_verification_queries, evaluate_gap_resolution
        from find_problem.schemas import ExtractedPaper, FetchResult, OpenProblem

        source = Path(args.problems).expanduser()
        if not source.is_file():
            raise FileNotFoundError(f"open problems file not found: {source}")
        payload = json.loads(source.read_text(encoding="utf-8-sig"))
        raw = payload if isinstance(payload, list) else (
            payload.get("problems", payload.get("items", [])) if isinstance(payload, dict) else None
        )
        if not isinstance(raw, list) or not raw:
            raise ValueError("problems JSON must be a non-empty list or contain a problems list")
        problems = [OpenProblem.from_dict(item) for item in raw]

        run_id = args.run_id or (
            datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        )
        if Path(run_id).name != run_id or run_id in (".", "..") or "/" in run_id or "\\" in run_id:
            raise ValueError("--run-id must be a single safe path component")
        run_root = Path(getattr(args, "output_root", "runs")).expanduser() / run_id
        # Standard workflow runs keep the recent corpus under recent/; retain the
        # original flat layout as a backward-compatible fallback.
        artifact_dir = run_root / "recent" if (run_root / "recent").is_dir() else run_root
        extracted, extracted_path = _read_optional_json([
            artifact_dir / "recent_extracted_papers.json",
            artifact_dir / "latest_extracted_papers.json",
            artifact_dir / "extracted_papers.json",
        ])
        fetched, fetch_path = _read_optional_json([artifact_dir / "fetch_results.json"])
        resolutions, _ = _read_optional_json([artifact_dir / "gap_resolutions.json"])

        paper_rows = extracted if isinstance(extracted, list) else (
            extracted.get("papers", extracted.get("results", []))
            if isinstance(extracted, dict) else []
        )
        fetch_rows = fetched if isinstance(fetched, list) else (
            fetched.get("results", []) if isinstance(fetched, dict) else []
        )
        recent_papers = [ExtractedPaper.from_dict(row) for row in paper_rows]
        fetch_results = [FetchResult.from_dict(row) for row in fetch_rows]
        current_year = datetime.now(timezone.utc).year
        query_plan = [{
            "problem_id": problem.problem_id,
            "queries": build_gap_verification_queries(problem, current_year=current_year),
            "year_from": int(str(problem.review_year)[:4]),
            "year_to": current_year,
        } for problem in problems]

        all_fetches_blocked = bool(fetch_results) and all(
            str(getattr(item.main_status, "value", item.main_status)).upper()
            in {"ACCESS_FAILED", "AUTH_EXPIRED"}
            for item in fetch_results
        )
        evaluate_now = extracted_path is not None or (fetch_path is not None and all_fetches_blocked)
        report: dict[str, Any] = {
            "run_id": run_id,
            "mode": "evaluation" if evaluate_now else "query_plan",
            "query_plan": query_plan,
            "problems": [problem.to_dict() for problem in problems],
            "review_paper": payload.get("review_paper") if isinstance(payload, dict) else None,
            "recent_papers": [paper.to_dict() for paper in recent_papers],
            "fetch_results": [item.to_dict() for item in fetch_results],
        }
        if evaluate_now:
            report["results"] = [
                evaluate_gap_resolution(
                    problem, recent_papers, fetch_results or None, resolutions=resolutions,
                ).to_dict()
                for problem in problems
            ]
        else:
            report["note"] = (
                "No recent extracted-paper corpus was found. Run the planned searches, fetch "
                "and extract post-review literature into this run directory, then rerun."
            )
        output_path = Path(args.output).expanduser() if args.output else run_dir / "gap_report.json"
        _write_json(output_path, report)
        print(json.dumps({
            "run_id": run_id,
            "mode": report["mode"],
            "problem_count": len(problems),
            "output_file": str(output_path),
        }, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"verify-gaps: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1



def _read_json_file(path_value: str | Path) -> Any:
    path = Path(path_value).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"JSON input not found: {path}")
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _json_rows(payload: Any, *keys: str) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in keys:
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return []


def _extracted_paper_rows(payload: Any, source: str) -> list[dict[str, Any]]:
    """Accept one ExtractedPaper or a collection wrapper from a corpus JSON file."""
    if isinstance(payload, dict) and isinstance(payload.get("doi"), str):
        return [payload]
    rows = _json_rows(payload, "papers", "results", "recent_extracted_papers", "recent_papers", "extracted_papers")
    if rows and all(isinstance(row, dict) for row in rows):
        return rows
    raise ValueError(
        f"{source} must contain one ExtractedPaper object or a papers/results list"
    )


def _loop_init(args: argparse.Namespace) -> int:
    """Initialize one persisted loop for every fully verified UNRESOLVED gap."""
    try:
        from find_problem.hypothesis_loop import init_loop, save_loop_state
        from find_problem.provenance_gate import verify_open_problem
        from find_problem.schemas import (
            ExtractedPaper, FetchResult, GapCheckResult, OpenProblem, ResolutionStatus,
        )

        gap_payload = _read_json_file(args.gap_report)
        if not isinstance(gap_payload, dict):
            raise ValueError("gap report must be a JSON object")
        if gap_payload.get("mode") != "evaluation":
            raise ValueError("gap report must contain evaluated latest-literature results; query_plan is not sufficient")
        problem_rows = _json_rows(gap_payload, "problems", "open_problems")
        result_rows = _json_rows(gap_payload, "results", "gap_checks")
        if not problem_rows or not result_rows:
            raise ValueError("gap report must include both original problems and evaluated results")
        problems = [OpenProblem.from_dict(row) for row in problem_rows]
        results = {row.get("problem_id"): GapCheckResult.from_dict(row) for row in result_rows}
        review_data = gap_payload.get("review_paper")
        if review_data is None:
            candidate = Path(args.gap_report).expanduser().parent / "review_paper.json"
            if candidate.is_file():
                review_data = _read_json_file(candidate)
        review_paper = ExtractedPaper.from_dict(review_data) if isinstance(review_data, dict) else None
        recent_papers = [
            ExtractedPaper.from_dict(row)
            for row in _json_rows(gap_payload, "recent_papers")
        ]
        fetch_results = [
            FetchResult.from_dict(row)
            for row in _json_rows(gap_payload, "fetch_results")
        ]

        output_dir = Path(args.output_dir).expanduser()
        initialized: list[str] = []
        rejected: dict[str, list[str]] = {}
        for problem in problems:
            result = results.get(problem.problem_id)
            if result is None or result.status is not ResolutionStatus.UNRESOLVED:
                continue
            gate = verify_open_problem(
                problem, result, review_paper, recent_papers, fetch_results,
            )
            if not gate.passed:
                rejected[problem.problem_id] = [item.code for item in gate.violations]
                continue
            state_path = output_dir / f"{_safe_stem(problem.problem_id)}.loop.json"
            state = init_loop(problem, max_attempts=args.max_attempts, state_path=state_path)
            state._gap_check_result = result.to_dict()
            state._review_paper = review_paper.to_dict()
            state._recent_papers = [paper.to_dict() for paper in recent_papers]
            state._fetch_results = [item.to_dict() for item in fetch_results]
            save_loop_state(state, state_path)
            initialized.append(str(state_path))

        print(json.dumps({
            "initialized_count": len(initialized),
            "initialized_states": initialized,
            "rejected_problems": rejected,
            "skipped_non_unresolved": [
                problem.problem_id for problem in problems
                if problem.problem_id not in results
                or results[problem.problem_id].status is not ResolutionStatus.UNRESOLVED
            ],
        }, ensure_ascii=False, indent=2))
        # Fail visibly when no candidate could be admitted; do not create empty loops.
        return 0 if initialized else 1
    except Exception as exc:
        print(f"loop init: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1



def _scoop_scan(args: argparse.Namespace) -> int:
    """Run multi-query metadata recall, rank competitors, and retrieve public/WebVPN HTML."""
    try:
        from find_problem.fetcher import LiteratureFetcher
        from find_problem.hypothesis_loop import load_loop_state
        from find_problem.scoop_scanner import run_scoop_scan
        from find_problem.search_engine import SearchEngine

        state = load_loop_state(args.state)
        if state.status.value != "ITERATING":
            raise ValueError("scoop-scan requires a loop in ITERATING state")
        if any(item.hypothesis_id == args.hypothesis_id for item in state.attempts):
            raise ValueError(f"hypothesis_id has already been submitted: {args.hypothesis_id}")
        if args.limit_per_query < 1 or args.top_k < 1:
            raise ValueError("--limit-per-query and --top-k must be greater than zero")

        config = _load_config(getattr(args, "config", "config/sources.yaml"))
        output = Path(args.output).expanduser() if args.output else (
            Path(args.state).expanduser().with_name(f"{args.hypothesis_id}.scoop_audit.json")
        )
        search_root = output.parent / f"{output.stem}_search_runs"
        search_engine = SearchEngine(config=config, run_root=search_root)
        # Preserve configured WebVPN cookies for Tier2 HTML; each scoop fetch explicitly
        # disables WebVPN PDFs in _retrieve_competitor_fulltext.
        fulltext_fetcher = LiteratureFetcher(config=config)
        summary = run_scoop_scan(
            hypothesis_id=args.hypothesis_id, claim=args.claim, mechanism=args.mechanism,
            target_system=args.target_system, as_of_year=datetime.now(timezone.utc).year,
            limit_per_query=args.limit_per_query, top_k=args.top_k,
            field_context=state.open_problem.field_context,
            search_engine=search_engine, fulltext_fetcher=fulltext_fetcher,
            output_dir=output.parent / f"{output.stem}_fulltext",
            cdp_html=bool(getattr(args, "cdp_html", False)),
        )
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(summary.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({
            "hypothesis_id": args.hypothesis_id,
            "queries_executed": len(summary.queries_executed),
            "total_candidates_screened": summary.total_candidates_screened,
            "preprint_candidates_screened": summary.preprint_candidates_screened,
            "nearest_competitors": len(summary.nearest_competitors),
            "blind_spot_dois": summary.blind_spot_dois,
            "coverage_sufficient": summary.coverage_sufficient,
            "output_file": str(output),
        }, ensure_ascii=False, indent=2))
        return 0 if len(summary.queries_executed) >= 4 else 1
    except Exception as exc:
        print(f"scoop-scan: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


def _triage_records(payload: Any) -> list[dict[str, Any]]:
    """Read a triage array or a JSON wrapper containing triage records."""
    rows = _json_rows(payload, "triage", "items", "records", "triaged_non_competing")
    if isinstance(payload, dict) and "doi" in payload:
        rows = [payload]
    if not isinstance(payload, list) and not rows:
        raise ValueError("triage JSON must be a list or contain triage/items/records entries")
    if not all(isinstance(row, dict) for row in rows):
        raise ValueError("triage JSON entries must be objects")
    for row in rows:
        if (
            not str(row.get("doi") or "").strip()
            or row.get("category") not in {"off_domain", "background_theory"}
            or not str(row.get("reason") or "").strip()
        ):
            raise ValueError(
                "each triage entry requires doi, category=off_domain|background_theory, and non-empty reason"
            )
    return rows


def _resolve_blindspots(args: argparse.Namespace) -> int:
    """Resolve only verified full-text reads or conservatively approved manual triage."""
    try:
        from find_problem.scoop_scanner import resolve_blindspots

        audit = _read_json_file(args.scoop_audit)
        if not isinstance(audit, dict):
            raise ValueError("--scoop-audit must contain a JSON object")
        triage_records = _triage_records(_read_json_file(args.triage)) if args.triage else None
        fetcher = None
        retry_fetch = bool(getattr(args, "retry_fetch", False))
        # Triage is deliberately local-only unless the operator opts into another fetch.
        if not args.triage or retry_fetch:
            from find_problem.fetcher import LiteratureFetcher

            config = _load_config(getattr(args, "config", "config/sources.yaml"))
            fetcher = LiteratureFetcher(config=config)
        output_dir = Path(args.output_dir).expanduser()
        resolved = resolve_blindspots(
            audit, fulltext_fetcher=fetcher,
            cdp_html=bool(getattr(args, "cdp_html", False)),
            triage_records=triage_records, output_dir=output_dir,
            as_of_year=datetime.now(timezone.utc).year,
        )
        output_path = Path(args.output).expanduser()
        _write_json(output_path, resolved)
        print(json.dumps({
            "output_file": str(output_path),
            "fulltext_resolved_dois": resolved.get("fulltext_resolved_dois", []),
            "headless_html_resolved_dois": resolved.get("headless_html_resolved_dois", []),
            "triaged_non_competing": resolved.get("triaged_non_competing", []),
            "blind_spot_dois": resolved.get("blind_spot_dois", []),
        }, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"resolve-blindspots: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


def _loop_submit(args: argparse.Namespace) -> int:
    """Run the four-vector audit and both provenance gates, then persist one attempt."""
    try:
        from find_problem.falsification_engine import run_falsification_audit
        from find_problem.hypothesis_loop import (
            build_next_hypothesis_prompt, load_loop_state, record_attempt,
        )
        from find_problem.provenance_gate import (
            _merge_gate_reports, verify_hypothesis_evidence, verify_open_problem,
            verify_scoop_audit,
        )
        from find_problem.schemas import ExtractedPaper, ProposalNarrative
        from find_problem.topic_scorer import score_topic

        state = load_loop_state(args.state)
        corpus_rows: list[dict[str, Any]] = []

        extracted_inputs = getattr(args, "extracted_paper", None) or []
        if isinstance(extracted_inputs, (str, Path)):
            extracted_inputs = [extracted_inputs]
        for paper_path_value in extracted_inputs:
            paper_path = Path(paper_path_value).expanduser()
            if not paper_path.is_file():
                raise FileNotFoundError(f"extracted paper not found: {paper_path}")
            corpus_rows.extend(
                _extracted_paper_rows(_read_json_file(paper_path), str(paper_path))
            )

        corpus_dir_value = getattr(args, "corpus_dir", None)
        if corpus_dir_value:
            corpus_dir = Path(corpus_dir_value).expanduser()
            if not corpus_dir.is_dir():
                raise FileNotFoundError(f"corpus directory not found: {corpus_dir}")
            for paper_path in sorted(corpus_dir.glob("*.json")):
                corpus_rows.extend(
                    _extracted_paper_rows(_read_json_file(paper_path), str(paper_path))
                )

        corpus_json_value = getattr(args, "corpus_json", None)
        if corpus_json_value:
            corpus_path = Path(corpus_json_value).expanduser()
            if not corpus_path.is_file():
                raise FileNotFoundError(f"corpus JSON not found: {corpus_path}")
            corpus_rows.extend(
                _extracted_paper_rows(_read_json_file(corpus_path), str(corpus_path))
            )

        if not corpus_rows:
            raise ValueError(
                "provide at least one paper via --extracted-paper, --corpus-dir, or --corpus-json"
            )
        corpus = [ExtractedPaper.from_dict(row) for row in corpus_rows]

        raw_findings = _read_json_file(args.findings) if args.findings else {}
        findings_payload = raw_findings if isinstance(raw_findings, dict) else {}
        findings = findings_payload.get("findings", findings_payload)
        if not isinstance(findings, dict):
            raise ValueError("--findings must contain a findings mapping keyed by the four attack vectors")

        raw_scores = _read_json_file(args.gate_scores) if args.gate_scores else {}
        score_payload = raw_scores if isinstance(raw_scores, dict) else {}
        scores = score_payload.get("scores", score_payload)
        if not isinstance(scores, dict):
            raise ValueError("--gate-scores must contain a score mapping")
        matrix = run_falsification_audit(
            args.claim,
            args.target_system,
            findings=findings,
            gate_scores=scores,
            gate_rationales=score_payload.get("gate_rationales", score_payload.get("rationales", {})),
            gate_evidence=score_payload.get("gate_evidence", score_payload.get("evidence", {})),
        )
        audit_result = matrix.to_dict()
        physical_precheck = (
            findings_payload.get("physical_precheck")
            or score_payload.get("physical_precheck")
        )
        prediction = (
            findings_payload.get("falsifiable_experimental_prediction")
            or findings_payload.get("experimental_prediction")
            or score_payload.get("falsifiable_experimental_prediction")
        )
        if physical_precheck is not None:
            audit_result["physical_precheck"] = physical_precheck
            audit_result["physical_precheck_summary"] = physical_precheck
            if isinstance(physical_precheck, dict) and physical_precheck.get("passed") is False:
                audit_result["overall_survives"] = False
        if prediction is not None:
            audit_result["falsifiable_experimental_prediction"] = prediction

        review_gate = verify_open_problem(
            state.open_problem,
            getattr(state, "_gap_check_result", None),
            getattr(state, "_review_paper", None),
            getattr(state, "_recent_papers", []),
            getattr(state, "_fetch_results", []),
        )
        hypothesis_gate = verify_hypothesis_evidence(
            findings, corpus,
            review_doi=state.open_problem.review_doi,
        )
        gate_reports = [review_gate, hypothesis_gate]
        scoop_audit_payload = None
        scoop_audit_path = getattr(args, "scoop_audit", None)
        if scoop_audit_path:
            scoop_audit_payload = _read_json_file(scoop_audit_path)
            if not isinstance(scoop_audit_payload, dict):
                raise ValueError("--scoop-audit must contain a JSON object")
            if str(scoop_audit_payload.get("hypothesis_id", "")) != str(args.hypothesis_id):
                raise ValueError("--scoop-audit hypothesis_id must match --hypothesis-id")
            gate_reports.append(verify_scoop_audit(
                scoop_audit_payload, mechanism=args.mechanism,
            ))
        combined_gate = _merge_gate_reports(gate_reports)
        provenance_report = combined_gate.to_dict()
        if scoop_audit_payload is not None:
            audit_result["scoop_audit"] = scoop_audit_payload
        audit_result["provenance_report"] = provenance_report
        audit_result["provenance_gate"] = provenance_report
        audit_result["overall_survives"] = (
            audit_result.get("overall_survives") is True and combined_gate.passed
        )


        topic_scores_payload = None
        topic_scores_path = getattr(args, "topic_scores", None)
        if topic_scores_path:
            topic_scores_payload = _read_json_file(topic_scores_path)
        elif isinstance(score_payload.get("topic_scores"), dict):
            topic_scores_payload = score_payload["topic_scores"]
        topic_scorecard = None
        if topic_scores_payload is not None:
            if not isinstance(topic_scores_payload, dict):
                raise ValueError("--topic-scores must contain a JSON object")
            if isinstance(topic_scores_payload.get("topic_scores"), dict):
                topic_scores_payload = topic_scores_payload["topic_scores"]
            topic_score_input = dict(topic_scores_payload)
            topic_score_input.setdefault("hypothesis_id", args.hypothesis_id)
            topic_score_input.setdefault("problem_id", state.problem_id)
            topic_scorecard = score_topic(
                topic_score_input,
                scoop_audit=scoop_audit_payload,
                physical_precheck=physical_precheck,
                gate_results=audit_result.get("finalist_gates", []),
            )

        proposal_narrative = None
        narrative_path = getattr(args, "narrative", None)
        if narrative_path:
            narrative_payload = _read_json_file(narrative_path)
            if isinstance(narrative_payload, dict) and isinstance(
                narrative_payload.get("proposal_narrative"), dict
            ):
                narrative_payload = narrative_payload["proposal_narrative"]
            proposal_narrative = ProposalNarrative.from_dict(narrative_payload)

        state._pending_attempt_details = {
            "hypothesis_id": args.hypothesis_id,
            "physical_precheck": physical_precheck,
            "physical_precheck_summary": physical_precheck,
            "experimental_prediction": prediction,
            "provenance_report": provenance_report,
            "scoop_audit": scoop_audit_payload,
            "topic_scorecard": topic_scorecard.to_dict() if topic_scorecard else None,
            "proposal_narrative": proposal_narrative.to_dict() if proposal_narrative else None,
            "audit_report_path": None,
        }
        if scoop_audit_payload is not None:
            state._scoop_audit = scoop_audit_payload
        state = record_attempt(
            state,
            statement=args.claim,
            mechanism_summary=args.mechanism,
            target_system=args.target_system,
            audit_result=audit_result,
            provenance_passed=combined_gate.passed,
        )
        response = {
            "problem_id": state.problem_id,
            "hypothesis_id": args.hypothesis_id,
            "attempt_count": len(state.attempts),
            "status": state.status.value,
            "finalist_hypothesis_id": state.finalist_hypothesis_id,
            "kill_stage": state.attempts[-1].kill_stage,
            "kill_reason": state.attempts[-1].kill_reason,
            "provenance_passed": combined_gate.passed,
            "topic_scorecard": topic_scorecard.to_dict() if topic_scorecard else None,
        }
        if state.status.value == "ITERATING":
            response["next_prompt"] = build_next_hypothesis_prompt(state)
        print(json.dumps(response, ensure_ascii=False, indent=2))
        return 0 if state.status.value == "SURVIVED" else 1
    except Exception as exc:
        print(f"loop submit: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1



def _run_init(args: argparse.Namespace) -> int:
    """Create a standardized workspace for one research topic."""
    try:
        from find_problem.workflow import init_run

        result = init_run(
            args.topic,
            mode=args.mode,
            run_id=args.run_id,
            output_root=Path(args.output_root),
            review_years=args.review_years,
            max_attempts=args.max_attempts,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"run init: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


def _run_status(args: argparse.Namespace) -> int:
    """Report the deterministic phase and next executable command templates."""
    try:
        from find_problem.workflow import inspect_run_status

        run_id = args.run_id
        if Path(run_id).name != run_id or run_id in {".", ".."} or "/" in run_id or "\\" in run_id:
            raise ValueError("--run-id must be a single safe path component")
        result = inspect_run_status(Path(args.output_root).expanduser() / run_id)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"run status: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


def _run_finalize(args: argparse.Namespace) -> int:
    """Finalize terminal hypothesis loops into the proposal-ready dossier."""
    try:
        from find_problem.workflow import finalize_run

        run_id = args.run_id
        if Path(run_id).name != run_id or run_id in {".", ".."} or "/" in run_id or "\\" in run_id:
            raise ValueError("--run-id must be a single safe path component")
        result = finalize_run(Path(args.output_root).expanduser() / run_id)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"run finalize: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


def _run_dispatch(args: argparse.Namespace) -> int:
    return int(args.run_handler(args))



def _report(args: argparse.Namespace) -> int:
    """Render all loop states, promoting only verified survivors."""
    try:
        from find_problem.hypothesis_loop import load_loop_state, render_final_report

        loops_dir = Path(args.loops_dir).expanduser()
        if not loops_dir.is_dir():
            raise FileNotFoundError(f"loops directory not found: {loops_dir}")
        states = [
            load_loop_state(path)
            for path in sorted(loops_dir.glob("*.loop.json"))
        ]
        report_format = getattr(args, "format", "dossier")
        if report_format == "dossier":
            from find_problem.dossier_renderer import render_research_dossier

            report = render_research_dossier(states)
        else:
            report = render_final_report(states)
        output = Path(args.output).expanduser()
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = output.with_suffix(output.suffix + ".tmp")
        temporary.write_text(report, encoding="utf-8")
        temporary.replace(output)
        print(json.dumps({
            "loop_count": len(states),
            "finalist_count": sum(state.status.value == "SURVIVED" for state in states),
            "output_file": str(output),
            "no_finalist": "**NO_FINALIST**" in report,
        }, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"report: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


def _loop_dispatch(args: argparse.Namespace) -> int:
    return int(args.loop_handler(args))


def _doctor(args: argparse.Namespace) -> int:
    """Inspect local dependencies and configured UCAS session without exposing cookies."""
    import importlib.util

    config_path = Path(args.config).expanduser() if args.config else Path("config/sources.yaml")
    config_exists = config_path.is_file()
    config: dict[str, Any] = {}
    if args.config and not config_exists:
        print(f"doctor: config file not found: {config_path}", file=sys.stderr)
        return 1
    if config_exists:
        try:
            config = _load_config(str(config_path))
        except Exception as exc:
            print(f"doctor: cannot read config: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1

    def available(module: str) -> bool:
        try:
            return importlib.util.find_spec(module) is not None
        except (ImportError, ValueError, ModuleNotFoundError):
            return False

    modules = {
        "requests": available("requests"),
        "pypdf": available("pypdf"),
        "pyyaml": available("yaml"),
        "pymupdf": available("fitz") or available("pymupdf"),
        "playwright": available("playwright"),
    }
    vpn_cfg = config.get("vpn") if isinstance(config.get("vpn"), dict) else {}
    quota_report: dict[str, Any]
    try:
        from find_problem.fetcher import VpnQuotaLedger

        quota_limit = int(vpn_cfg.get("daily_limit", 10))
        quota_path = vpn_cfg.get("quota_file") or "runs/vpn_quota.json"
        quota_report = VpnQuotaLedger(quota_path, quota_limit).usage()
    except Exception as exc:
        quota_report = {
            "date": datetime.now(timezone.utc).date().isoformat(),
            "used": None,
            "limit": vpn_cfg.get("daily_limit", 10),
            "error": f"{type(exc).__name__}: {exc}",
        }

    try:
        from find_problem.vpn_session import VpnSession

        vpn = VpnSession(vpn_cfg)
        cookie_path = vpn.cookie_file
        heartbeat_path = vpn.heartbeat_status_file
        if cookie_path is None:
            vpn_status = "NOT_CONFIGURED"
        elif not cookie_path.is_file():
            vpn_status = "COOKIE_FILE_MISSING"
        else:
            vpn.ensure_authenticated()
            vpn_status = vpn.auth_state
    except Exception as exc:
        cookie_path = None
        heartbeat_path = None
        vpn_status = f"CHECK_FAILED:{type(exc).__name__}"

    required_ok = all(modules[name] for name in ("requests", "pypdf", "pyyaml"))
    report = {
        "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "python_supported": sys.version_info >= (3, 10),
        "modules": modules,
        "vpn": {
            "status": vpn_status,
            "cookie_file": str(cookie_path) if cookie_path is not None else None,
            "heartbeat_status_file": (
                str(heartbeat_path) if heartbeat_path is not None else None
            ),
            "quota": quota_report,
        },
        "paths": {
            "config": str(config_path) if config_exists or args.config else None,
            "config_exists": config_exists,
            "working_directory": str(Path.cwd()),
        },
        "environment_paths": {
            name: os.environ[name]
            for name in (
                "FIND_PROBLEM_WEBVPN_COOKIE_FILE",
                "UCAS_WEBVPN_COOKIE_FILE",
                "FIND_PROBLEM_VPN_HEARTBEAT_STATUS",
            )
            if os.environ.get(name)
        },
    }
    ready = report["python_supported"] and required_ok
    print("doctor: OK" if ready else "doctor: MISSING_REQUIRED_DEPENDENCY")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if ready else 1


DEFAULT_PUBLISHER_SAMPLES: dict[str, str] = {
    "acs": "10.1021/acscentsci.3c01173",
    "rsc": "10.1039/D4SC04519J",
    "elsevier": "10.1016/j.heliyon.2024.e25776",
    "wiley": "10.1002/ece3.11698",
    "nature": "10.1038/s41467-026-78161-0",
    "springer": "10.1007/s00216-026-06781-y",
    "science": "10.1126/sciadv.adx3420",
    "aip": "10.1063/5.0216374",
    "oup": "10.1093/nar/gkaf203",
    "mdpi": "10.3390/ma18235412",
}
PUBLISHER_DIAGNOSTIC_METHODS = {
    "Tier1_OA_HTML", "Tier2_WebVPN_HTML", "Tier2_Headless_HTML",
}


def _publisher_sample_rows(args: argparse.Namespace) -> list[dict[str, str]]:
    from find_problem.fetcher import identify_publisher
    from find_problem.search_engine import normalize_doi

    requested = [
        item.strip().casefold()
        for item in str(getattr(args, "publishers", "") or "").split(",")
        if item.strip()
    ] or list(DEFAULT_PUBLISHER_SAMPLES)
    aliases = {"springer-nature": "springer", "science/pnas": "science"}
    requested = list(dict.fromkeys(aliases.get(item, item) for item in requested))
    unknown = sorted(set(requested) - set(DEFAULT_PUBLISHER_SAMPLES))
    if unknown:
        raise ValueError("unsupported publisher key(s): " + ", ".join(unknown))

    samples: list[dict[str, str]] = []
    manifest_path = getattr(args, "sample_manifest", None)
    if manifest_path:
        payload = _read_json_file(manifest_path)
        if isinstance(payload, dict) and not any(
            key in payload for key in ("cases", "items", "doi", "samples")
        ):
            raw_rows: list[Any] = []
            for publisher, value in payload.items():
                values = value if isinstance(value, list) else [value]
                for item in values:
                    raw_rows.append(
                        {"publisher": publisher, **item}
                        if isinstance(item, dict)
                        else {"publisher": publisher, "doi": item}
                    )
        elif isinstance(payload, dict) and isinstance(payload.get("samples"), list):
            raw_rows = payload["samples"]
        else:
            raw_rows = _manifest_items(payload)

        for index, row in enumerate(raw_rows):
            if isinstance(row, str):
                row = {"doi": row}
            if not isinstance(row, dict):
                raise ValueError(f"sample manifest entry {index} must be a DOI or object")
            doi = normalize_doi(str(row.get("doi") or row.get("DOI") or ""))
            if not doi or "/" not in doi:
                raise ValueError(f"sample manifest entry {index} has an invalid DOI")
            publisher = aliases.get(
                str(row.get("publisher") or row.get("publisher_key") or "").casefold(),
                str(row.get("publisher") or row.get("publisher_key") or "").casefold(),
            )
            if not publisher:
                publisher = identify_publisher(doi)
            if publisher not in requested:
                continue
            samples.append({"publisher": publisher, "doi": doi})
    else:
        samples = [
            {"publisher": publisher, "doi": DEFAULT_PUBLISHER_SAMPLES[publisher]}
            for publisher in requested
        ]

    present = {item["publisher"] for item in samples}
    missing = [publisher for publisher in requested if publisher not in present]
    if missing:
        raise ValueError(
            "sample manifest has no DOI for selected publisher(s): " + ", ".join(missing)
        )
    return samples


def _check_publishers(args: argparse.Namespace) -> int:
    """Probe publisher full-text HTML with a hard zero-WebVPN-PDF policy."""
    try:
        from find_problem.extractor import LiteratureExtractor
        from find_problem.fetcher import LiteratureFetcher, is_valid_article_html

        config = _load_config(args.config)
        fetcher = LiteratureFetcher(config=config)
        output_path = Path(args.output).expanduser()
        html_dir = output_path.parent / ".publisher_check_html"
        html_dir.mkdir(parents=True, exist_ok=True)
        extractor = LiteratureExtractor()
        rows: list[dict[str, Any]] = []

        for sample in _publisher_sample_rows(args):
            publisher, doi = sample["publisher"], sample["doi"]
            row: dict[str, Any] = {
                "publisher": publisher, "doi": doi, "method": "FAILED",
                "valid_html": False, "extracted_sections": 0,
                "extracted_words": 0, "figures": 0, "error_reason": None,
            }
            try:
                result = fetcher.fetch(
                    doi, html_dir / publisher,
                    include_si=False,
                    require_pdf=False,
                    allow_vpn_pdf=False,
                    oa_only=False,
                    max_vpn_downloads=0,
                    html_only=True,
                )
                method = str(getattr(result, "method_used", "") or "")
                html_path = getattr(result, "main_html_path", None)
                main_ok = str(getattr(result, "main_status", "")) in ("OK", "MainFetchStatus.OK")
                html_bytes = Path(html_path).read_bytes() if html_path else b""
                valid_html = bool(main_ok and html_bytes and is_valid_article_html(html_bytes))
                row["valid_html"] = valid_html
                if valid_html:
                    row["method"] = method if method in PUBLISHER_DIAGNOSTIC_METHODS else "FAILED"
                    extracted = extractor.extract(doi, html_path=html_path)
                    substantive_sections = [
                        section for section in extracted.sections
                        if section.title.casefold() not in (
                            "title", "supplementary information links",
                        )
                    ]
                    row["extracted_sections"] = len(substantive_sections)
                    row["extracted_words"] = sum(
                        len(section.text.split()) for section in substantive_sections
                    )
                    row["figures"] = len(extracted.figures_tables)
                    if not substantive_sections or row["extracted_words"] < 500:
                        row["method"] = "FAILED"
                        row["error_reason"] = "extracted_words_below_500"
                        diagnostic = (
                            getattr(result, "error_reason", None)
                            or getattr(fetcher, "_last_html_failure_reason", None)
                        )
                        if diagnostic:
                            row["error_reason"] += f"; {diagnostic}"
                else:
                    row["method"] = "FAILED"
                    row["error_reason"] = (
                        getattr(result, "error_reason", None)
                        or "no_valid_full_text_html"
                    )
            except Exception as exc:
                row["method"] = "FAILED"
                row["error_reason"] = f"{type(exc).__name__}: {exc}"
            rows.append(row)

        report = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "quota_policy": {
                "allow_vpn_pdf": False,
                "max_vpn_downloads": 0,
                "html_only": True,
                "include_si_pdf": False,
            },
            "results": rows,
            "summary": {
                "publishers_checked": len(rows),
                "valid_html": sum(bool(item["valid_html"]) for item in rows),
                "successful_extractions": sum(item["method"] != "FAILED" for item in rows),
                "failed": sum(item["method"] == "FAILED" for item in rows),
            },
        }
        _write_json(output_path, report)
        columns = (
            "Publisher", "DOI", "Method", "Valid HTML", "Extracted Sections",
            "Extracted Words", "Figures", "Error Reason",
        )
        print(" | ".join(columns))
        print("-+-".join("-" * len(column) for column in columns))
        for item in rows:
            values = (
                item["publisher"], item["doi"], item["method"],
                "YES" if item["valid_html"] else "NO",
                str(item["extracted_sections"]), str(item["extracted_words"]),
                str(item["figures"]), str(item["error_reason"] or ""),
            )
            print(" | ".join(values))
        print(f"\nJSON report: {output_path}")
        print(json.dumps(report["summary"], ensure_ascii=False))
        return 0 if report["summary"]["failed"] == 0 else 1
    except Exception as exc:
        print(f"check-publishers: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1



def build_parser(handlers: Mapping[str, CommandHandler] | None = None) -> argparse.ArgumentParser:
    """Build the CLI with working defaults and an injectable handler override seam."""
    defaults: dict[str, CommandHandler] = {
        "search": _search,
        "scoop-scan": _scoop_scan,
        "resolve-blindspots": _resolve_blindspots,
        "fetch": _fetch,
        "check-publishers": _check_publishers,
        "extract": _extract,
        "audit": _audit,
        "doctor": _doctor,
        "mine-reviews": _mine_reviews,
        "verify-gaps": _verify_gaps,
        "loop": _loop_dispatch,
        "loop-init": _loop_init,
        "loop-submit": _loop_submit,
        "report": _report,
        "run": _run_dispatch,
        "run-init": _run_init,
        "run-status": _run_status,
        "run-finalize": _run_finalize,
    }
    defaults.update(dict(handlers or {}))

    parser = argparse.ArgumentParser(
        prog="find-problem",
        description="Discover scientific anomalies and adversarially test candidate explanations.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    search = subparsers.add_parser("search", help="search scholarly sources for anomaly-linked papers")
    search.add_argument("--query", required=True, help="specific anomaly or contradiction to investigate")
    search.add_argument("--config", default="config/sources.yaml", help="source configuration YAML")
    search.add_argument("--limit", type=int, default=None)
    search.add_argument("--year-from", type=int)
    search.add_argument("--year-to", type=int)
    search.add_argument("--journal")
    search.add_argument("--run-id")
    search.add_argument("--output-root", default="runs")
    search.add_argument("--reviews-only", action="store_true",
                         help="restrict results to review/perspective/outlook-style publications; flagship ISSN pass runs first")
    search.add_argument(
        "--publishers",
        help="comma-separated publisher keys (acs,rsc,elsevier,nature,wiley,springer,...) to filter",
    )
    search.add_argument(
        "--snowball-doi", action="append", default=[],
        help="seed DOI for OpenAlex forward-citation snowball; repeat for multiple seeds",
    )
    search.add_argument(
        "--no-flagship-reviews-first", action="store_true",
        help="disable the Tier 1/Tier 2 ISSN-first pass when --reviews-only is enabled",
    )
    search.add_argument("--include-preprints", dest="include_preprints", action="store_true", default=True,
                        help="include arXiv and Crossref posted-content preprints (default)")
    search.add_argument("--no-include-preprints", dest="include_preprints", action="store_false",
                        help="exclude preprint records")
    search.set_defaults(handler=defaults["search"])

    fetch = subparsers.add_parser("fetch", help="retrieve an article and its supplementary information")
    source = fetch.add_mutually_exclusive_group(required=True)
    source.add_argument("--doi")
    source.add_argument("--manifest", help="JSON/YAML file with cases/items containing DOIs")
    fetch.add_argument("--config", default="config/sources.yaml", help="source configuration YAML")
    fetch.add_argument("--output-dir", default="runs/fetched")
    fetch.add_argument("--include-si", action=argparse.BooleanOptionalAction, default=True)
    fetch.add_argument("--oa-only", action="store_true",
                       help="use only open-access sources; disable WebVPN and Edge CDP")
    fetch.add_argument("--require-pdf", action="store_true",
                       help="require a verified PDF; PMC XML alone is not sufficient")
    fetch.add_argument("--allow-vpn-pdf", action="store_true", default=False,
                       help="opt in to WebVPN main-text and SI PDF downloads; default uses zero VPN PDF quota")
    fetch.add_argument("--max-vpn-downloads", type=int, default=None,
                       help="override the daily WebVPN download-attempt limit")
    fetch.add_argument("--cdp-html", action="store_true",
                       help="attach to an existing Edge CDP session and harvest rendered article HTML")
    fetch.add_argument("--save-figures", action="store_true",
                       help="save article figures from the rendered Edge page as WeChat-named PNG assets")
    fetch.set_defaults(handler=defaults["fetch"])

    check_publishers = subparsers.add_parser(
        "check-publishers", help="diagnose publisher online full-text HTML and extraction quality"
    )
    check_publishers.add_argument("--config", default="config/sources.yaml")
    check_publishers.add_argument(
        "--publishers",
        default="acs,rsc,elsevier,wiley,nature,springer,science,aip,oup,mdpi",
        help="comma-separated publisher keys",
    )
    check_publishers.add_argument(
        "--sample-manifest", help="JSON file with publisher/DOI samples"
    )
    check_publishers.add_argument(
        "--output", default="runs/publisher_check.json",
        help="write detailed JSON diagnostics to this path",
    )
    check_publishers.set_defaults(handler=defaults["check-publishers"])

    extract = subparsers.add_parser("extract", help="extract sections, figures, values, and limitations")
    extract.add_argument("--doi", required=True)
    extract.add_argument("--pdf", help="path to the retrieved main PDF")
    extract.add_argument("--xml", help="path to a PMC/JATS XML article")
    extract.add_argument("--html", help="path to a publisher full-text HTML article")
    extract.add_argument("--figures-dir", help="directory containing rendered figure PNG assets")
    extract.add_argument("--export-wechat-bundle", help="write figures/, full_text_extracted.md and full_paper_bundle.json")
    extract.add_argument("--si-pdf", action="append", default=[], help="SI PDF path; may be repeated")
    extract.add_argument("--output", default="runs/extracted", help="output directory or JSON file")
    extract.set_defaults(handler=defaults["extract"])

    audit = subparsers.add_parser("audit", help="run adversarial falsification and provenance checks")
    audit.add_argument("--hypothesis-id", required=True)
    audit.add_argument("--claim", required=True)
    audit.add_argument("--target-system")
    audit.add_argument("--evidence", action="append", default=[], help="counter-evidence; repeatable")
    audit.add_argument("--source-excerpt", help="verbatim source span supporting the claim")
    audit.add_argument("--extracted-paper", help="optional ExtractedPaper JSON input")
    audit.add_argument("--output-dir", default="runs/audits")
    audit.set_defaults(handler=defaults["audit"])

    mine = subparsers.add_parser("mine-reviews", help="extract review-derived open research problems")
    mine.add_argument("--extracted-paper", required=True, help="local ExtractedPaper JSON")
    mine.add_argument("--review-year", type=int, help="review publication year; defaults to current year")
    mine.add_argument("--output", help="output JSON path; defaults to runs/<run_id>/open_problems.json")
    mine.add_argument(
        "--emit-llm-prompt", help="write the constrained local-span second-pass prompt to this path"
    )
    mine.set_defaults(handler=defaults["mine-reviews"])

    verify = subparsers.add_parser("verify-gaps", help="verify review-derived gaps against later literature")
    verify.add_argument("--problems", required=True, help="open_problems.json")
    verify.add_argument("--run-id", help="run directory with extracted later papers and fetch outcomes")
    verify.add_argument("--output-root", default="runs", help="run workspace root")
    verify.add_argument("--output", help="output JSON path; defaults to runs/<run_id>/gap_report.json")
    verify.set_defaults(handler=defaults["verify-gaps"])

    scoop = subparsers.add_parser(
        "scoop-scan", help="run wide-net multi-database and Top-K full-text novelty screening"
    )
    scoop.add_argument("--state", required=True, help="hypothesis loop state JSON")
    scoop.add_argument("--hypothesis-id", required=True)
    scoop.add_argument("--claim", required=True)
    scoop.add_argument("--mechanism", required=True)
    scoop.add_argument("--target-system", required=True)
    scoop.add_argument("--limit-per-query", type=int, default=25)
    scoop.add_argument("--top-k", type=int, default=10)
    scoop.add_argument("--output", help="output scoop_audit.json path")
    scoop.add_argument("--config", default="config/sources.yaml", help="source configuration YAML")
    scoop.add_argument(
        "--cdp-html", action="store_true",
        help="legacy compatibility flag; isolated headless HTML retrieval is automatic",
    )
    scoop.set_defaults(handler=defaults["scoop-scan"])

    resolve = subparsers.add_parser(
        "resolve-blindspots", help="resolve Top-K blind spots via HTTP/headless HTML or audited triage"
    )
    resolve.add_argument("--scoop-audit", required=True, help="existing scoop_audit.json")
    resolve.add_argument("--output", required=True, help="write the updated audit JSON here")
    resolve.add_argument("--cdp-html", action="store_true",
                         help="legacy compatibility flag; isolated headless HTML is automatic")
    resolve.add_argument("--config", default="config/sources.yaml", help="source configuration YAML")
    resolve.add_argument("--triage", help="JSON list of {doi, category, reason} exclusion decisions")
    resolve.add_argument(
        "--retry-fetch", action="store_true",
        help="also retry full-text retrieval when --triage is supplied",
    )
    resolve.add_argument("--output-dir", default="runs/blindspot_resolution")
    resolve.set_defaults(handler=defaults["resolve-blindspots"])

    loop = subparsers.add_parser("loop", help="initialize and submit autonomous hypothesis iterations")
    loop_actions = loop.add_subparsers(dest="loop_action", required=True)
    loop_init = loop_actions.add_parser("init", help="initialize loops for verified UNRESOLVED problems")
    loop_init.add_argument("--gap-report", required=True, help="evaluated gap_report.json with source artifacts")
    loop_init.add_argument("--output-dir", default="runs/loops")
    loop_init.add_argument("--max-attempts", type=int, default=3)
    loop_init.set_defaults(loop_handler=defaults["loop-init"])
    loop_submit = loop_actions.add_parser("submit", help="screen and persist one hypothesis attempt")
    loop_submit.add_argument("--state", required=True, help="hypothesis loop state JSON")
    loop_submit.add_argument("--hypothesis-id", required=True)
    loop_submit.add_argument("--claim", required=True)
    loop_submit.add_argument("--mechanism", required=True)
    loop_submit.add_argument("--target-system", required=True)
    loop_submit.add_argument("--scoop-audit", help="scoop-scan JSON audit for this hypothesis")
    loop_submit.add_argument(
        "--extracted-paper", action="append", default=[],
        help="local ExtractedPaper JSON for hypothesis provenance; repeat for multiple papers",
    )
    loop_submit.add_argument(
        "--corpus-dir", help="load every *.json ExtractedPaper file in this directory",
    )
    loop_submit.add_argument(
        "--corpus-json", help="JSON file containing one or more extracted papers",
    )
    loop_submit.add_argument("--findings", help="four-vector findings JSON")
    loop_submit.add_argument("--gate-scores", help="three finalist gate scores and evidence JSON (may include topic_scores)")
    loop_submit.add_argument("--topic-scores", help="JSON file containing the six-dimension topic scores")
    loop_submit.add_argument("--narrative", help="structured proposal_narrative.json with DOI-backed claims")
    loop_submit.set_defaults(loop_handler=defaults["loop-submit"])
    loop.set_defaults(handler=defaults["loop"])

    report_parser = subparsers.add_parser("report", help="render survivor-only final hypothesis report")
    report_parser.add_argument("--loops-dir", required=True)
    report_parser.add_argument("--output", required=True)
    report_parser.add_argument(
        "--format", choices=("summary", "dossier"), default="dossier",
        help="report format; dossier is the full proposal-ready report (default)",
    )
    report_parser.set_defaults(handler=defaults["report"])


    run_parser = subparsers.add_parser(
        "run", help="initialize, inspect, and finalize a standardized research workflow"
    )
    run_actions = run_parser.add_subparsers(dest="run_action", required=True)
    run_init = run_actions.add_parser("init", help="create the standardized run workspace")
    run_init.add_argument("--topic", required=True, help="research topic")
    run_init.add_argument("--mode", choices=("theory", "experiment", "hybrid"), default="theory")
    run_init.add_argument("--run-id")
    run_init.add_argument("--output-root", default="runs")
    run_init.add_argument("--review-years", type=int, default=3)
    run_init.add_argument("--max-attempts", type=int, default=3)
    run_init.set_defaults(run_handler=defaults["run-init"])
    run_status = run_actions.add_parser("status", help="inspect run artifacts and next steps")
    run_status.add_argument("--run-id", required=True)
    run_status.add_argument("--output-root", default="runs")
    run_status.set_defaults(run_handler=defaults["run-status"])
    run_finalize = run_actions.add_parser("finalize", help="render the final Research Dossier")
    run_finalize.add_argument("--run-id", required=True)
    run_finalize.add_argument("--output-root", default="runs")
    run_finalize.set_defaults(run_handler=defaults["run-finalize"])
    run_parser.set_defaults(handler=defaults["run"])

    doctor = subparsers.add_parser("doctor", help="check local runtime and UCAS WebVPN readiness")
    doctor.add_argument("--config", help="optional source config YAML path")
    doctor.set_defaults(handler=defaults["doctor"])
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    handlers: Mapping[str, CommandHandler] | None = None,
) -> int:
    """CLI entry point. Supplied handlers override defaults for tests and integrations."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = build_parser(handlers)
    args = parser.parse_args(argv)
    if args.command in COMMAND_NAMES:
        return int(args.handler(args))
    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

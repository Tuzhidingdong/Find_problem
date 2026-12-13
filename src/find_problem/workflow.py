"""Standard run workspace, deterministic phase detection, and dossier finalization."""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

PHASES = (
    "PHASE_1_REVIEWS",
    "PHASE_2_GAP_CHECK",
    "PHASE_3_HYPOTHESIS_LOOP",
    "PHASE_4_FINAL_REPORT",
    "COMPLETED",
)
RUN_DIRECTORIES = ("reviews", "recent", "loops", "scoop", "reports")
DEFAULT_TOP_K = 10
DEFAULT_LIMIT_PER_QUERY = 25


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _safe_run_id(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("run_id must be a non-empty string")
    value = value.strip()
    if value in {".", ".."} or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}", value):
        raise ValueError("run_id must be a safe path component using letters, digits, '.', '_' or '-'")
    return value


def _read_json(path: Path) -> Any | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _rows(payload: Any, *keys: str) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, Mapping):
        for key in keys:
            value = payload.get(key)
            if isinstance(value, list):
                return value
    return []


def _status(value: Any) -> str:
    return str(getattr(value, "value", value or "")).upper()


def _gap_reports(run_dir: Path) -> list[tuple[Path, Mapping[str, Any]]]:
    found: list[tuple[Path, Mapping[str, Any]]] = []
    for path in sorted((run_dir / "recent").glob("gap_report_*.json")) + sorted(
        (run_dir / "recent").glob("gap_report.json")
    ):
        payload = _read_json(path)
        if isinstance(payload, Mapping) and payload.get("mode") == "evaluation":
            found.append((path, payload))
    # Also accept the earlier single-file layout for existing runs.
    legacy = run_dir / "gap_report.json"
    if not found and legacy.is_file():
        payload = _read_json(legacy)
        if isinstance(payload, Mapping) and payload.get("mode") == "evaluation":
            found.append((legacy, payload))
    return found


def _unresolved_problem_ids(gap_reports: list[tuple[Path, Mapping[str, Any]]]) -> set[str]:
    result: set[str] = set()
    for _, payload in gap_reports:
        for row in _rows(payload, "results", "gap_checks"):
            if isinstance(row, Mapping) and _status(row.get("status")) == "UNRESOLVED":
                problem_id = row.get("problem_id")
                if isinstance(problem_id, str) and problem_id.strip():
                    result.add(problem_id.strip())
    return result



def _gap_coverage(gap_reports: list[tuple[Path, Mapping[str, Any]]]) -> tuple[bool, list[str]]:
    expected: set[str] = set()
    evaluated: set[str] = set()
    for _, payload in gap_reports:
        for row in _rows(payload, "problems", "open_problems"):
            if isinstance(row, Mapping) and isinstance(row.get("problem_id"), str):
                expected.add(row["problem_id"].strip())
        for row in _rows(payload, "results", "gap_checks"):
            if isinstance(row, Mapping) and isinstance(row.get("problem_id"), str):
                evaluated.add(row["problem_id"].strip())
    missing = sorted(expected - evaluated)
    return bool(gap_reports) and bool(expected) and not missing, missing


def _loop_payloads(run_dir: Path) -> list[tuple[Path, Mapping[str, Any]]]:
    result = []
    for path in sorted((run_dir / "loops").glob("*.loop.json")):
        payload = _read_json(path)
        if isinstance(payload, Mapping):
            result.append((path, payload))
    return result


def _attempt_ids(payload: Mapping[str, Any]) -> list[str]:
    attempts = payload.get("attempts", [])
    if not isinstance(attempts, list):
        return []
    return [
        str(row.get("hypothesis_id"))
        for row in attempts
        if isinstance(row, Mapping) and row.get("hypothesis_id")
    ]


def _phase_commands(run_dir: Path, manifest: Mapping[str, Any], phase: str,
                    missing: list[str], unresolved_count: int) -> list[str]:
    run_id = str(manifest["run_id"])
    topic = json.dumps(str(manifest["topic"]), ensure_ascii=False)
    root = str(run_dir)
    reviews = f"{root}/reviews"
    recent = f"{root}/recent"
    loops = f"{root}/loops"
    scoop = f"{root}/scoop"
    commands: list[str] = []

    if phase == "PHASE_1_REVIEWS":
        if "review_search" in missing:
            year_to = datetime.now(timezone.utc).year
            year_from = max(1900, year_to - int(manifest["review_years"]) + 1)
            commands.append(
                f"find-problem search --query {topic} --reviews-only --year-from {year_from} "
                f"--year-to {year_to} --run-id {run_id} --output-root {run_dir.parent}"
            )
        if "review_fetch" in missing:
            commands.extend([
                f"find-problem fetch --manifest {reviews}/review_fetch_manifest.json "
                f"--output-dir {reviews} --oa-only",
                f"find-problem fetch --manifest {reviews}/review_vpn_html_fallback_manifest.json "
                f"--output-dir {reviews}",
            ])
        if "review_extraction" in missing or "review_problem_mining" in missing:
            commands.extend([
                f"find-problem extract --doi <REVIEW_DOI> --xml <LOCAL_XML> "
                f"--output {reviews}/extracted",
                f"find-problem mine-reviews --extracted-paper {reviews}/extracted/<REVIEW>.json "
                f"--review-year <YEAR> --output {reviews}/open_problems_<REVIEW>.json",
            ])
    elif phase == "PHASE_2_GAP_CHECK":
        if "recent_fetch" in missing:
            commands.extend([
                f"find-problem search --query \"<PROBLEM_SPECIFIC_SEARCH_TERMS>\" "
                f"--year-from <REVIEW_YEAR_PLUS_ONE> --year-to {datetime.now(timezone.utc).year} "
                f"--run-id <PROBLEM_ID> --output-root {recent}/searches",
                f"find-problem fetch --manifest {recent}/recent_fetch_manifest.json "
                f"--output-dir {recent} --oa-only",
                f"find-problem fetch --manifest {recent}/recent_vpn_html_fallback_manifest.json "
                f"--output-dir {recent}",
            ])
        if "recent_extract" in missing:
            commands.append(
                f"find-problem extract --doi <RECENT_DOI> --xml <LOCAL_XML> "
                f"--output {recent}/extracted"
            )
            source_dir = str(run_dir / "recent" / "extracted")
            corpus_path = str(run_dir / "recent" / "recent_extracted_papers.json")
            commands.append(
                "python -c \"import json,pathlib; "
                f"d=pathlib.Path({source_dir!r}); "
                "rows=[json.loads(p.read_text(encoding='utf-8-sig')) "
                "for p in sorted(d.glob('*.json'))]; "
                f"pathlib.Path({corpus_path!r}).write_text("
                "json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')\""
            )
        if "gap_evaluation" in missing:
            commands.append(
                f"find-problem verify-gaps --problems {reviews}/open_problems_<REVIEW>.json "
                f"--run-id {run_id} --output-root {run_dir.parent} "
                f"--output {recent}/gap_report_<REVIEW>.json"
            )
    elif phase == "PHASE_3_HYPOTHESIS_LOOP":
        if "loop_initialization" in missing:
            for path in sorted((run_dir / "recent").glob("gap_report*.json")):
                payload = _read_json(path)
                if isinstance(payload, Mapping) and payload.get("mode") == "evaluation":
                    commands.append(
                        f"find-problem loop init --gap-report {path} --output-dir {loops} "
                        f"--max-attempts {manifest['max_attempts']}"
                    )
            if not commands:
                commands.append(
                    f"find-problem loop init --gap-report {recent}/gap_report_<REVIEW>.json "
                    f"--output-dir {loops} --max-attempts {manifest['max_attempts']}"
                )
        else:
            for path, payload in _loop_payloads(run_dir):
                state = str(payload.get("status", "ITERATING")).upper()
                problem_key = re.sub(r"[^A-Za-z0-9._-]+", "_", str(payload.get("problem_id", "problem"))).strip("._-")
                attempt_ids = _attempt_ids(payload)
                for hypothesis_id in attempt_ids:
                    stem = f"{problem_key}__{hypothesis_id}"
                    audit = scoop + f"/{stem}.scoop_audit.json"
                    resolved = scoop + f"/{stem}.resolved.scoop_audit.json"
                    if not Path(resolved).is_file():
                        if not Path(audit).is_file():
                            commands.append(
                                f"find-problem scoop-scan --state {path} --hypothesis-id {hypothesis_id} "
                                f"--claim \"<CLAIM>\" --mechanism \"<MECHANISM>\" "
                                f"--target-system \"<TARGET_SYSTEM>\" --limit-per-query {manifest['limit_per_query']} "
                                f"--top-k {manifest['top_k']} --output {audit}"
                            )
                        commands.append(
                            f"find-problem resolve-blindspots --scoop-audit {audit} "
                            f"--output {resolved} --output-dir {scoop}/{stem}_resolution"
                        )
                if state == "ITERATING":
                    new_stem = f"{problem_key}__<NEW_HYPOTHESIS_ID>"
                    new_audit = scoop + f"/{new_stem}.scoop_audit.json"
                    new_resolved = scoop + f"/{new_stem}.resolved.scoop_audit.json"
                    commands.extend([
                        f"find-problem scoop-scan --state {path} --hypothesis-id <NEW_HYPOTHESIS_ID> "
                        f"--claim \"<CLAIM>\" --mechanism \"<MECHANISM>\" "
                        f"--target-system \"<TARGET_SYSTEM>\" --limit-per-query {manifest['limit_per_query']} "
                        f"--top-k {manifest['top_k']} --output {new_audit}",
                        f"find-problem resolve-blindspots --scoop-audit {new_audit} "
                        f"--output {new_resolved} --output-dir {scoop}/{new_stem}_resolution",
                        f"find-problem loop submit --state {path} --hypothesis-id <NEW_HYPOTHESIS_ID> "
                        f"--claim \"<CLAIM>\" --mechanism \"<MECHANISM>\" "
                        f"--target-system \"<TARGET_SYSTEM>\" --scoop-audit {new_resolved} "
                        f"--corpus-dir {recent}/extracted --findings <FOUR_VECTOR_FINDINGS.json> "
                        f"--gate-scores <GATE_SCORES.json> --topic-scores <TOPIC_SCORES.json> "
                        f"--narrative <PROPOSAL_NARRATIVE.json>",
                    ])
        if not commands and unresolved_count:
            commands.append(
                f"find-problem loop init --gap-report {recent}/gap_report_<REVIEW>.json "
                f"--output-dir {loops} --max-attempts {manifest['max_attempts']}"
            )
    elif phase == "PHASE_4_FINAL_REPORT":
        commands.append(f"find-problem run finalize --run-id {run_id} --output-root {run_dir.parent}")
    return commands


def init_run(
    topic: str,
    *,
    mode: str = "theory",
    run_id: str | None = None,
    output_root: Path = Path("runs"),
    review_years: int = 3,
    max_attempts: int = 3,
) -> dict[str, Any]:
    """Create a standardized run workspace and immutable-by-default manifest."""
    if not isinstance(topic, str) or not topic.strip():
        raise ValueError("topic must be a non-empty string")
    if mode not in {"theory", "experiment", "hybrid"}:
        raise ValueError("mode must be one of: theory, experiment, hybrid")
    for name, value in (("review_years", review_years), ("max_attempts", max_attempts)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{name} must be an integer >= 1")
    resolved_run_id = _safe_run_id(run_id or (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    ))
    root = Path(output_root).expanduser()
    run_dir = root / resolved_run_id
    if run_dir.exists() and any(run_dir.iterdir()):
        raise FileExistsError(f"run directory already exists and is not empty: {run_dir}")
    for directory in RUN_DIRECTORIES:
        (run_dir / directory).mkdir(parents=True, exist_ok=True)
    manifest = {
        "run_id": resolved_run_id,
        "topic": topic.strip(),
        "mode": mode,
        "review_years": review_years,
        "max_attempts": max_attempts,
        "top_k": DEFAULT_TOP_K,
        "limit_per_query": DEFAULT_LIMIT_PER_QUERY,
        "created_at": _utc_now(),
    }
    _write_json(run_dir / "run_manifest.json", manifest)
    return {
        "run_id": resolved_run_id,
        "run_dir": str(run_dir),
        "manifest_file": str(run_dir / "run_manifest.json"),
        "manifest": manifest,
        "directories": {name: str(run_dir / name) for name in RUN_DIRECTORIES},
    }


def inspect_run_status(run_dir: Path) -> dict[str, Any]:
    """Infer the current run phase from durable artifacts, with stable next-command templates."""
    run_dir = Path(run_dir).expanduser()
    manifest_path = run_dir / "run_manifest.json"
    manifest = _read_json(manifest_path)
    if not isinstance(manifest, Mapping):
        raise FileNotFoundError(f"run manifest not found or invalid: {manifest_path}")
    for name in RUN_DIRECTORIES:
        (run_dir / name).mkdir(parents=True, exist_ok=True)

    reviews_dir = run_dir / "reviews"
    recent_dir = run_dir / "recent"
    search_files = [
        path for path in (
            run_dir / "search_results.json",
            reviews_dir / "search_results.json",
        ) if path.is_file()
    ] + sorted(reviews_dir.glob("search_results_*.json"))
    review_fetch = any(
        path.is_file() for path in (
            reviews_dir / "fetch_results.json",
            reviews_dir / "review_fetch_results.json",
        )
    )
    review_extractions = sorted((reviews_dir / "extracted").glob("*.json"))
    # Also accept a flat extraction directory for runs created by early workflow drafts.
    if not review_extractions:
        review_extractions = sorted(reviews_dir.glob("extracted_*.json"))
    mined_files = sorted(reviews_dir.glob("open_problems_*.json"))
    if (reviews_dir / "open_problems.json").is_file():
        mined_files.append(reviews_dir / "open_problems.json")
    review_target_count = 2

    completed: list[str] = []
    missing: list[str] = []
    if search_files:
        completed.append("review_search")
    else:
        missing.append("review_search")
    if review_fetch:
        completed.append("review_fetch")
    else:
        missing.append("review_fetch")
    if len(review_extractions) >= review_target_count:
        completed.append("review_extraction")
    else:
        missing.append("review_extraction")
    if len(mined_files) >= review_target_count:
        completed.append("review_problem_mining")
    else:
        missing.append("review_problem_mining")

    review_phase_complete = not missing
    gap_reports = _gap_reports(run_dir)
    unresolved_ids = _unresolved_problem_ids(gap_reports)
    gap_coverage_complete, uncovered_problem_ids = _gap_coverage(gap_reports)
    recent_corpus = recent_dir / "recent_extracted_papers.json"
    recent_fetch = recent_dir / "fetch_results.json"
    recent_extract_complete = recent_corpus.is_file()
    recent_fetch_complete = recent_fetch.is_file()

    if not review_phase_complete:
        phase = "PHASE_1_REVIEWS"
    elif not (recent_extract_complete and recent_fetch_complete and gap_coverage_complete):
        phase = "PHASE_2_GAP_CHECK"
        if recent_fetch_complete:
            completed.append("recent_fetch")
        else:
            missing.append("recent_fetch")
        if recent_extract_complete:
            completed.append("recent_extraction")
        else:
            missing.append("recent_extraction")
        if gap_coverage_complete:
            completed.append("gap_evaluation")
        else:
            missing.append("gap_evaluation")
        if uncovered_problem_ids:
            missing.append("uncovered_gap_results")
    else:
        completed.extend(["recent_fetch", "recent_extraction", "gap_evaluation"])
        loops = _loop_payloads(run_dir)
        loop_by_problem = {
            str(payload.get("problem_id")): payload
            for _, payload in loops if payload.get("problem_id")
        }
        missing_loop_ids = sorted(unresolved_ids - set(loop_by_problem))
        terminal = {"SURVIVED", "EXHAUSTED"}
        all_terminal = bool(loops) and all(
            str(payload.get("status", "")).upper() in terminal for _, payload in loops
        )
        expected_resolved = {
            re.sub(r"[^A-Za-z0-9._-]+", "_", str(payload.get("problem_id", "problem"))).strip("._-")
            + "__" + hypothesis_id
            for _, payload in loops for hypothesis_id in _attempt_ids(payload)
        }
        actual_resolved = {
            path.name.replace(".resolved.scoop_audit.json", "")
            for path in (run_dir / "scoop").glob("*.resolved.scoop_audit.json")
        }
        audits_complete = expected_resolved.issubset(actual_resolved)
        if (unresolved_ids or loops) and (missing_loop_ids or not all_terminal or not audits_complete):
            phase = "PHASE_3_HYPOTHESIS_LOOP"
            if loops:
                completed.append("loop_initialization")
            else:
                missing.append("loop_initialization")
            if missing_loop_ids:
                missing.append("uninitialized_unresolved_problems")
            if audits_complete and expected_resolved:
                completed.extend(["scoop_scan", "resolve_blindspots"])
            else:
                missing.extend(["scoop_scan", "resolve_blindspots"])
            if all_terminal:
                completed.append("hypothesis_loop")
            else:
                missing.append("hypothesis_loop")
        else:
            phase = "PHASE_4_FINAL_REPORT"

    report_path = run_dir / "reports" / "research_dossier.md"
    if phase == "PHASE_4_FINAL_REPORT" and report_path.is_file():
        phase = "COMPLETED"
        completed.append("research_dossier")
    if phase in {"PHASE_4_FINAL_REPORT", "COMPLETED"} and phase != "COMPLETED":
        missing = [item for item in missing if item != "research_dossier"]
        missing.append("research_dossier")

    commands = _phase_commands(run_dir, manifest, phase, missing, len(unresolved_ids))
    return {
        "run_id": manifest["run_id"],
        "run_dir": str(run_dir),
        "phase": phase,
        "completed": sorted(set(completed)),
        "missing": sorted(set(missing)),
        "unresolved_problem_count": len(unresolved_ids),
        "loop_count": len(_loop_payloads(run_dir)),
        "next_commands": commands,
        "next_step_cli_commands": commands,
        "report_file": str(report_path) if report_path.is_file() else None,
    }


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _score(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return -1.0
    return float(value)


def _dimension_score(card: Mapping[str, Any], direct_key: str, dimension_name: str) -> float:
    direct = card.get(direct_key)
    if isinstance(direct, (int, float)) and not isinstance(direct, bool):
        return float(direct)
    wanted = "".join(character for character in dimension_name.casefold() if character.isalnum())
    dimensions = card.get("dimensions", [])
    if isinstance(dimensions, list):
        for row in dimensions:
            if not isinstance(row, Mapping):
                continue
            actual = "".join(
                character for character in str(row.get("name", "")).casefold()
                if character.isalnum()
            )
            if actual == wanted:
                return _score(row.get("capped_score"))
    return -1.0


def _safe_count(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _survivor_key(item: tuple[Any, Any, Mapping[str, Any]]) -> tuple[Any, ...]:
    state, attempt, details = item
    card = _mapping(details.get("topic_scorecard"))
    scoop = _mapping(details.get("scoop_audit"))
    blindspots = scoop.get("blind_spot_dois", [])
    return (
        _score(card.get("weighted_total")),
        _dimension_score(card, "anti_scoop_capped_score", "Anti-Scoop Confidence"),
        _dimension_score(card, "novelty_capped_score", "Novelty & Paradigm Shift"),
        -len(blindspots) if isinstance(blindspots, list) else 0,
        _safe_count(scoop.get("total_candidates_screened")),
        str(getattr(attempt, "hypothesis_id", "")),
    )


def finalize_run(run_dir: Path) -> dict[str, Any]:
    """Render the proposal dossier from terminal loops and return a compact decision summary."""
    run_dir = Path(run_dir).expanduser()
    manifest = _read_json(run_dir / "run_manifest.json")
    if not isinstance(manifest, Mapping):
        raise FileNotFoundError(f"run manifest not found or invalid: {run_dir / 'run_manifest.json'}")

    from .hypothesis_loop import load_loop_state
    from .dossier_renderer import render_research_dossier

    loop_paths = sorted((run_dir / "loops").glob("*.loop.json"))
    states = [load_loop_state(path) for path in loop_paths]
    non_terminal = [
        state.problem_id for state in states
        if _status(state.status) not in {"SURVIVED", "EXHAUSTED"}
    ]
    if non_terminal:
        raise ValueError("cannot finalize while hypothesis loops are still active: " + ", ".join(non_terminal))

    report = render_research_dossier(states)
    report_path = run_dir / "reports" / "research_dossier.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = report_path.with_suffix(report_path.suffix + ".tmp")
    temporary.write_text(report, encoding="utf-8")
    temporary.replace(report_path)

    survivors: list[tuple[Any, Any, Mapping[str, Any]]] = []
    for state in states:
        if _status(state.status) != "SURVIVED" or not state.finalist_hypothesis_id:
            continue
        attempt = next(
            (item for item in state.attempts
             if item.hypothesis_id == state.finalist_hypothesis_id and item.verdict == "SURVIVED"),
            None,
        )
        if attempt is None:
            continue
        details = _mapping(getattr(state, "_attempt_details", {})).get(attempt.hypothesis_id, {})
        survivors.append((state, attempt, _mapping(details)))
    survivors.sort(key=_survivor_key, reverse=True)

    top: dict[str, Any] | None = None
    if survivors:
        state, attempt, details = survivors[0]
        scorecard = _mapping(details.get("topic_scorecard"))
        recommendation = scorecard.get("recommendation")
        if recommendation not in {"RECOMMEND", "CAUTION", "HOLD"}:
            recommendation = "HOLD"
        top = {
            "problem_id": state.problem_id,
            "hypothesis_id": attempt.hypothesis_id,
            "topic": attempt.statement,
            "total_score": scorecard.get("weighted_total"),
            "recommendation": recommendation,
        }

    audits: dict[str, Mapping[str, Any]] = {}
    scoop_dir = run_dir / "scoop"
    for path in sorted(scoop_dir.glob("*.scoop_audit.json")):
        if ".resolved." in path.name:
            key = path.name.replace(".resolved.scoop_audit.json", "")
            audits[key] = _mapping(_read_json(path))
        else:
            key = path.name.replace(".scoop_audit.json", "")
            audits.setdefault(key, _mapping(_read_json(path)))
    blind_spot_dois: set[str] = set()
    for audit in audits.values():
        values = audit.get("blind_spot_dois", [])
        if isinstance(values, list):
            blind_spot_dois.update(str(item) for item in values if item)
    if not audits:
        for state in states:
            for details in _mapping(getattr(state, "_attempt_details", {})).values():
                values = _mapping(details).get("scoop_audit", {})
                dois = _mapping(values).get("blind_spot_dois", [])
                if isinstance(dois, list):
                    blind_spot_dois.update(str(item) for item in dois if item)

    summary = {
        "run_id": manifest["run_id"],
        "topic": manifest["topic"],
        "mode": manifest["mode"],
        "loop_count": len(states),
        "survivor_count": len(survivors),
        "top_1": top,
        "top_1_topic": top["topic"] if top else None,
        "total_score": top["total_score"] if top else None,
        "recommendation": top["recommendation"] if top else "HOLD",
        "remaining_blind_spot_count": len(blind_spot_dois),
        "report_file": str(report_path),
    }
    summary_path = run_dir / "reports" / "research_dossier.summary.json"
    _write_json(summary_path, summary)
    summary["summary_file"] = str(summary_path)
    return summary

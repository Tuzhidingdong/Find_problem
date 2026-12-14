from __future__ import annotations

import json
from pathlib import Path

from find_problem.hypothesis_loop import init_loop, save_loop_state
from find_problem.schemas import (
    HypothesisAttempt,
    HypothesisLoopState,
    LoopStatus,
    OpenProblem,
    Provenance,
)
from find_problem.workflow import finalize_run, init_run, inspect_run_status


def _problem() -> OpenProblem:
    return OpenProblem(
        problem_id="P-001",
        statement="A review-identified mechanism remains unresolved.",
        field_context="Physical chemistry of hydrated mineral interfaces.",
        review_doi="10.1000/review.1",
        review_year=2025,
        provenance=Provenance(
            doi="10.1000/review.1",
            section="Challenges",
            figure_table="NOT_REPORTED",
        ),
        source_excerpt="The mechanism remains unresolved under mixed-solvent conditions.",
    )


def _complete_review_intake(run_dir: Path) -> None:
    reviews = run_dir / "reviews"
    (run_dir / "search_results.json").write_text(
        json.dumps({"results": []}), encoding="utf-8"
    )
    (reviews / "fetch_results.json").write_text(
        json.dumps({"results": []}), encoding="utf-8"
    )
    extracted = reviews / "extracted"
    extracted.mkdir(parents=True, exist_ok=True)
    for index in range(2):
        (extracted / f"review_{index + 1}.json").write_text(
            json.dumps({"doi": f"10.1000/review.{index + 1}"}), encoding="utf-8"
        )
        (reviews / f"open_problems_review_{index + 1}.json").write_text(
            json.dumps({"problems": []}), encoding="utf-8"
        )


def _complete_gap_check(run_dir: Path) -> None:
    recent = run_dir / "recent"
    (recent / "fetch_results.json").write_text(
        json.dumps({"results": []}), encoding="utf-8"
    )
    (recent / "recent_extracted_papers.json").write_text("[]", encoding="utf-8")
    payload = {
        "mode": "evaluation",
        "problems": [_problem().to_dict()],
        "results": [
            {
                "problem_id": "P-001",
                "status": "UNRESOLVED",
                "search_window": "2025-01-01 to 2026-12-13",
                "checked_dois": ["10.1000/checked.1"],
                "answer_summary": "No inspected paper resolves the stated mechanism.",
                "provenance": [],
            }
        ],
    }
    (recent / "gap_report_review_1.json").write_text(
        json.dumps(payload), encoding="utf-8"
    )


def test_run_init_creates_manifest_and_standard_directories(tmp_path: Path) -> None:
    result = init_run(
        "Hydrogen isotope exchange in calcium sulfate hydrates",
        mode="hybrid",
        run_id="isotope-study",
        output_root=tmp_path,
    )
    run_dir = tmp_path / "isotope-study"
    manifest = json.loads((run_dir / "run_manifest.json").read_text(encoding="utf-8"))

    assert result["run_id"] == "isotope-study"
    assert manifest == {
        "run_id": "isotope-study",
        "topic": "Hydrogen isotope exchange in calcium sulfate hydrates",
        "mode": "hybrid",
        "review_years": 3,
        "max_attempts": 3,
        "top_k": 10,
        "limit_per_query": 25,
        "created_at": manifest["created_at"],
    }
    assert all((run_dir / name).is_dir() for name in (
        "reviews", "recent", "loops", "scoop", "reports"
    ))


def test_run_status_advances_deterministically_through_all_phases(
    tmp_path: Path,
) -> None:
    created = init_run("A test research topic", run_id="phase-run", output_root=tmp_path)
    run_dir = Path(created["run_dir"])

    assert inspect_run_status(run_dir)["phase"] == "PHASE_1_REVIEWS"

    _complete_review_intake(run_dir)
    assert inspect_run_status(run_dir)["phase"] == "PHASE_2_GAP_CHECK"

    _complete_gap_check(run_dir)
    status = inspect_run_status(run_dir)
    assert status["phase"] == "PHASE_3_HYPOTHESIS_LOOP"
    assert status["unresolved_problem_count"] == 1
    assert any("loop init" in command for command in status["next_commands"])

    loop_path = run_dir / "loops" / "P-001.loop.json"
    state = init_loop(_problem(), max_attempts=3, state_path=loop_path)
    status = inspect_run_status(run_dir)
    assert status["phase"] == "PHASE_3_HYPOTHESIS_LOOP"
    assert any("scoop-scan" in command for command in status["next_commands"])
    assert any("resolve-blindspots" in command for command in status["next_commands"])

    state.attempts.append(HypothesisAttempt(
        attempt_index=1,
        hypothesis_id="H1_v1",
        statement="A solvent-mediated interfacial pathway controls isotope exchange.",
        mechanism_summary="Interfacial hydrogen-bond network restructuring.",
        target_system="Calcium sulfate hydrate in mixed H2O/D2O solvent.",
        verdict="KILLED",
        kill_stage="FALSIFICATION_MATRIX",
        kill_reason="Offline state-machine fixture.",
    ))
    state.status = LoopStatus.EXHAUSTED
    save_loop_state(state, loop_path)
    (run_dir / "scoop" / "P-001__H1_v1.resolved.scoop_audit.json").write_text(
        json.dumps({"hypothesis_id": "H1_v1", "blind_spot_dois": []}),
        encoding="utf-8",
    )

    assert inspect_run_status(run_dir)["phase"] == "PHASE_4_FINAL_REPORT"

    summary = finalize_run(run_dir)
    report_path = run_dir / "reports" / "research_dossier.md"
    assert report_path.is_file()
    assert "NO_FINALIST" in report_path.read_text(encoding="utf-8")
    assert summary["survivor_count"] == 0
    assert summary["top_1"] is None
    assert summary["recommendation"] == "HOLD"
    assert (run_dir / "reports" / "research_dossier.summary.json").is_file()
    assert inspect_run_status(run_dir)["phase"] == "COMPLETED"


def test_finalize_returns_ranked_top_one_and_remaining_blindspots(
    tmp_path: Path,
) -> None:
    created = init_run("A test research topic", run_id="final-run", output_root=tmp_path)
    run_dir = Path(created["run_dir"])
    problem = _problem()
    killed_attempt = HypothesisAttempt(
        attempt_index=1,
        hypothesis_id="H0_v1",
        statement="An earlier hypothesis was falsified.",
        mechanism_summary="A disproven alternative mechanism.",
        target_system="Calcium sulfate hydrate in mixed H2O/D2O solvent.",
        verdict="KILLED",
        kill_stage="FALSIFICATION_MATRIX",
        kill_reason="The counter-evidence rejects this attempt.",
    )
    attempt = HypothesisAttempt(
        attempt_index=2,
        hypothesis_id="H1_v1",
        statement="The interfacial solvent network is the rate-controlling driver.",
        mechanism_summary="Solvent-network-controlled proton/deuteron transfer.",
        target_system="Calcium sulfate hydrate in mixed H2O/D2O solvent.",
        verdict="SURVIVED",
    )
    state = HypothesisLoopState(
        problem_id=problem.problem_id,
        open_problem=problem,
        status=LoopStatus.SURVIVED,
        attempts=[killed_attempt, attempt],
        finalist_hypothesis_id="H1_v1",
    )
    state._attempt_details = {
        "H1_v1": {
            "topic_scorecard": {
                "weighted_total": 86.5,
                "recommendation": "RECOMMEND",
                "dimensions": [],
            },
            "scoop_audit": {
                "total_candidates_screened": 120,
                "blind_spot_dois": ["10.1000/unread.1", "10.1000/unread.2"],
            },
        }
    }
    loop_path = run_dir / "loops" / "P-001.loop.json"
    save_loop_state(state, loop_path)
    (run_dir / "scoop" / "P-001__H1_v1.resolved.scoop_audit.json").write_text(
        json.dumps({"hypothesis_id": "H1_v1", "total_candidates_screened": 120,
                    "blind_spot_dois": ["10.1000/unread.1"]}),
        encoding="utf-8",
    )
    (run_dir / "scoop" / "P-001__H0_v1.scoop_audit.json").write_text(
        json.dumps({"hypothesis_id": "H0_v1", "blind_spot_dois": [
            "10.1000/killed-original.1", "10.1000/killed-original.2",
        ]}), encoding="utf-8",
    )
    (run_dir / "scoop" / "P-001__H0_v1.resolved.scoop_audit.json").write_text(
        json.dumps({"hypothesis_id": "H0_v1", "blind_spot_dois": [
            "10.1000/killed-resolved.1", "10.1000/killed-resolved.2",
            "10.1000/killed-resolved.3",
        ]}), encoding="utf-8",
    )

    summary = finalize_run(run_dir)

    assert summary["survivor_count"] == 1
    assert summary["top_1"]["hypothesis_id"] == "H1_v1"
    assert summary["top_1_topic"] == attempt.statement
    assert summary["total_score"] == 86.5
    assert summary["recommendation"] == "RECOMMEND"
    assert summary["remaining_blind_spot_count"] == 1
    report = (run_dir / "reports" / "research_dossier.md").read_text(encoding="utf-8")
    survivor_row = next(line for line in report.splitlines() if "| H1_v1 |" in line)
    assert survivor_row.rstrip().endswith("| 1 |")
    assert "killed-resolved" not in report


def test_run_cli_exposes_init_and_status_commands(tmp_path: Path, capsys) -> None:
    from find_problem.cli import main

    assert main([
        "run", "init", "--topic", "CLI topic", "--run-id", "cli-run",
        "--output-root", str(tmp_path),
    ]) == 0
    initialized = json.loads(capsys.readouterr().out)
    assert initialized["run_id"] == "cli-run"
    assert (tmp_path / "cli-run" / "run_manifest.json").is_file()

    assert main([
        "run", "status", "--run-id", "cli-run", "--output-root", str(tmp_path),
    ]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["phase"] == "PHASE_1_REVIEWS"
    assert status["next_commands"]

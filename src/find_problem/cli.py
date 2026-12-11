"""Command-line entry point and stable handler interfaces for staged implementation."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

CommandHandler = Callable[[argparse.Namespace], int]
COMMAND_NAMES = ("search", "fetch", "extract", "audit", "doctor")


def _not_implemented(command: str) -> CommandHandler:
    def handler(_args: argparse.Namespace) -> int:
        print(
            f"{command}: NOT_IMPLEMENTED (handler is an integration seam for the next agent stage)",
            file=sys.stderr,
        )
        return 2

    return handler


def _doctor(args: argparse.Namespace) -> int:
    """Check only local runtime prerequisites; no network access is attempted."""
    if sys.version_info < (3, 10):
        print("doctor: Python >=3.10 is required", file=sys.stderr)
        return 1
    if args.config is not None and not Path(args.config).is_file():
        print(f"doctor: config file not found: {args.config}", file=sys.stderr)
        return 1
    print(f"doctor: OK (Python {sys.version_info.major}.{sys.version_info.minor})")
    return 0


def build_parser(handlers: Mapping[str, CommandHandler] | None = None) -> argparse.ArgumentParser:
    """Build the CLI; downstream stages inject their handlers by command name.

    Agent 2 can provide search, fetch and extract handlers. Agent 3 can
    provide audit. Injected handlers receive the parsed argparse Namespace and
    return a process exit code. Omitted handlers fail explicitly as NOT_IMPLEMENTED.
    """
    injected = dict(handlers or {})
    parser = argparse.ArgumentParser(
        prog="find-problem",
        description="Discover scientific anomalies and adversarially test candidate explanations.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    search = subparsers.add_parser("search", help="search scholarly sources for anomaly-linked papers")
    search.add_argument("--query", required=True, help="specific anomaly or contradiction to investigate")
    search.add_argument("--config", default="config/sources.yaml", help="source configuration YAML")
    search.add_argument("--limit", type=int, default=20)
    search.set_defaults(handler=injected.get("search", _not_implemented("search")))

    fetch = subparsers.add_parser("fetch", help="retrieve an article and its supplementary information")
    fetch.add_argument("--doi", required=True)
    fetch.add_argument("--output-dir", default="runs/fetched")
    fetch.add_argument("--include-si", action=argparse.BooleanOptionalAction, default=True)
    fetch.set_defaults(handler=injected.get("fetch", _not_implemented("fetch")))

    extract = subparsers.add_parser("extract", help="extract sections, figures, values, and limitations")
    extract.add_argument("--doi", required=True)
    extract.add_argument("--pdf", required=True, help="path to the already retrieved main PDF")
    extract.add_argument("--si-pdf", action="append", default=[], help="SI PDF path; may be repeated")
    extract.add_argument("--output", default="runs/extracted")
    extract.set_defaults(handler=injected.get("extract", _not_implemented("extract")))

    audit = subparsers.add_parser("audit", help="run adversarial falsification on a hypothesis")
    audit.add_argument("--hypothesis-id", required=True)
    audit.add_argument("--claim", required=True)
    audit.add_argument("--evidence", action="append", default=[], help="counter-evidence input; repeatable")
    audit.add_argument("--extracted-paper", help="optional ExtractedPaper JSON input")
    audit.set_defaults(handler=injected.get("audit", _not_implemented("audit")))

    doctor = subparsers.add_parser("doctor", help="check local runtime readiness")
    doctor.add_argument("--config", help="optional source config path to check")
    doctor.set_defaults(handler=injected.get("doctor", _doctor))
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    handlers: Mapping[str, CommandHandler] | None = None,
) -> int:
    """CLI entry point. The handlers mapping is the documented integration point."""
    parser = build_parser(handlers)
    args = parser.parse_args(argv)
    if args.command in COMMAND_NAMES:
        return int(args.handler(args))
    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

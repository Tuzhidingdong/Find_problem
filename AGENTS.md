# Agent instructions

## Context loading
- Read `.opencode/skills/find-problem/SKILL.md` before conducting or evaluating a research-discovery run.
- Read the narrowest relevant module and tests; do not recursively load the whole repository.
- Treat `schemas.py` as the interchange contract between search/fetch/extraction and audit stages.

## Work boundaries
- Keep search, retrieval, extraction, and falsification as separate stages with explicit typed
  inputs/outputs. Do not hide failed retrieval behind inferred or synthesized content.
- Preserve the six-step protocol, Review-First / latest-literature two-phase entry gate, and all
  fail-closed provenance requirements in `.opencode/skills/find-problem/SKILL.md`.
- The execution Agent autonomously generates and screens up to `max_attempts` hypotheses for
  each `UNRESOLVED` problem. After any rejection/block, record its stage and reason and add the
  mechanistic direction to `banned_directions` before proposing a genuinely different route.
- Do not run the hypothesis loop for `SOLVED` or `BLOCKED_ACCESS` problems; narrow and reverify
  `PARTIALLY_SOLVED` problems first. Final user-facing reports show only `SURVIVED` hypotheses
  plus minimal aggregate elimination statistics.
- Make targeted changes, add regression tests, and do not modify unrelated files.
- Runtime outputs belong under `runs/`; never commit PDFs, credentials, cookies, session data,
  browser profiles, or private API configuration.

## Evidence and reporting
- Distinguish `ACCESS_FAILED` (resource could not be accessed) from `NOT_REPORTED` (the source
  was inspected but did not report the requested datum).
- Every scientific claim must retain DOI, section, and figure/table provenance. Do not fabricate
  missing citation metadata or quantitative values.
- Report actual execution and source-access status. A planned operation is not a completed one.

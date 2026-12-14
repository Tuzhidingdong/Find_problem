# Find_problem

A standalone Python toolkit for discovering scientifically important research problems and
attempting to falsify candidate explanations before they are promoted as finalists.

The project is intentionally initialized as a small `src/`-layout package. The research protocol
lives in [`.opencode/skills/find-problem/SKILL.md`](.opencode/skills/find-problem/SKILL.md); machine-readable interchange contracts live in
[`src/find_problem/schemas.py`](src/find_problem/schemas.py). Search/fetch/extraction and audit
engines are separate implementation stages and are not claimed to be operational in this scaffold.

## 多 Skill 目录约定

仓库支持多个并行 Skill。新增 Skill 时统一放置在
`.opencode/skills/<skill-name>/SKILL.md`；每个 Skill 目录的 frontmatter
必须独立声明自己的 `name` 与非空 `description`。

## Requirements and installation

- Python 3.10 or newer
- No mandatory third-party runtime dependencies

```bash
python -m pip install -e ".[test]"
pytest tests/test_schemas_and_cli.py
```

## CLI

```text
find-problem search  --query "..." [--config config/sources.yaml] [--limit 20]
find-problem fetch   --doi 10.xxxx/example [--output-dir runs/fetched] [--include-si]
find-problem extract --doi 10.xxxx/example --pdf paper.pdf [--si-pdf supplement.pdf]
find-problem audit   --hypothesis-id H1 --claim "..." [--evidence "..."]
find-problem doctor  [--config config/sources.yaml]
```

`doctor` checks the local Python runtime. The `search`, `fetch`, `extract`, and `audit` commands
are explicit integration seams for the next implementation stages; until their handlers are
provided they exit non-zero with `NOT_IMPLEMENTED` rather than pretending that work succeeded.

Review discovery defaults to an ISSN-first Tier 1 / Tier 2 venue pass when `--reviews-only`
is set, then broadens to the full review corpus. Citation counts, venue tier, and publisher
identity are retained in search output.

```bash
# Discover high-authority review articles (flagship venues first, then full-corpus fallback).
find-problem search --query "electrocatalyst reconstruction" --reviews-only --limit 50

# Restrict metadata results to selected publisher DOI prefixes.
find-problem search --query "electrocatalyst reconstruction" --publishers acs,rsc,elsevier,nature,wiley,springer --limit 100

# Add forward citation tracking from one or more review / seed-paper DOIs.
find-problem search --query "electrocatalyst reconstruction" --snowball-doi 10.1021/example --limit 100
```

For source configuration, copy `config/sources.example.yaml` to a local `config/sources.yaml`.
Keep API keys in environment variables. Never commit credentials, cookies, browser state, fetched
PDFs, or run artifacts.

## Research safety contract

Follow the six mandatory gates in `.opencode/skills/find-problem/SKILL.md`: anomaly-first framing; quantitative scale and
timescale checks; system irreplacability; mandatory adversarial searches; all three finalist gates;
and fail-closed provenance. Unsupported values are `NOT_REPORTED`; inaccessible resources are
`ACCESS_FAILED`. Never manufacture citations, measurements, or supplementary-information details.

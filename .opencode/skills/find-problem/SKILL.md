---
name: find-problem
description: 科研问题发现与对抗性证伪工作流：从权威综述挖掘未解科学问题，经最新文献与施引网络查重，迭代提出科学假设并执行宽网防撞车查新与红队证伪，最终输出可审计的 Research Dossier 立项报告。
---

# Find_problem — Scientific Problem Discovery & Adversarial Falsification Skill

This Skill is a mandatory operating protocol, not optional guidance. Apply the six steps in order
for every discovery run. A candidate cannot be promoted by skipping a step or treating missing
evidence as supportive evidence.

## Autonomous One-Line Invocation（默认自动化契约）

用户只需提供一个研究主题，例如“硫酸钙水合物中的氢/氘同位素交换机制”。只要出现明确的研究主题，执行 Agent 就必须启动本 Skill 的完整工作流；不得要求用户编写长指令、拼接 CLI、提供 DOI 清单或回答琐碎配置问题。只有用户明确指定研究类型时才覆盖默认模式：纯理论计算映射为 **theory**，实验映射为 **experiment**，计算与实验结合映射为 **hybrid**。未指定时一律使用 **theory**。

默认参数固定如下，除非用户明确覆盖：
- **review_years=3**：优先筛选最近三年文献。
- 默认执行 `search --reviews-only --limit 50`，自动先走 Tier 1 / Tier 2 旗舰综述刊 ISSN 定向 Pass A，再走全库综述 Pass B；优先选择 **2–3 篇** Tier 1 / Tier 2 高相关综述。若旗舰刊召回不足，再以全库结果补齐；必须逐篇阅读全文、提取原文未解问题，不以搜索摘要替代。
- **max_attempts=3**：每条通过最新文献核验的 UNRESOLVED 问题最多尝试三条实质不同的假设。
- **mode** 决定验证路线：theory 优先给出可复现计算、模型/参数敏感性与基准验证；experiment 给出样品、变量、对照、表征和可量化证伪阈值；hybrid 必须将计算预测与实验对照闭环对应。
- **scoop-scan --limit-per-query 25 --top-k 10**；四组以上机制定向查询的目标候选池为 **60–100 篇**。以唯一 DOI / 标题去重后的真实候选数为准，不得把请求条数当作实际筛查数。
- 全程默认纯 HTTP 无头：先 OA/PMC，再使用 VpnSession 读取已配置 WebVPN Cookie 的全文 HTML。**严禁自动启动 Edge、弹出浏览器窗口、创建浏览器配置文件或要求用户处理浏览器弹窗。** 不得将 CDP/浏览器读取作为自动 fallback。
- 最终输出固定为 **dossier** 格式，文件路径为 **reports/research_dossier.md**。

启动命令：

    find-problem run init --topic "<研究主题>" --mode theory --review-years 3 --max-attempts 3

运行过程中以 **find-problem run status --run-id <run_id>** 读取持久化状态机；每完成一个阶段都重新检查状态，只执行当前阶段的下一步。run status 返回的 next_commands 是当前目录状态下的命令模板。Agent 必须将模板中的 DOI、文件路径、假设内容等占位符替换为已实际检索/提取的内容，不得把占位符当成参数直接提交。不得虚构文献、DOI、原文摘录、实验数据或审计结论。

### Phase 0 → Phase 4 状态机执行表

| 阶段 | 进入条件与动作 | 必须落盘的产物 | 推进条件 |
|---|---|---|---|
| **Phase 0 — 初始化** | 执行 run init；记录主题、模式、默认参数。 | run_manifest.json；reviews/、recent/、loops/、scoop/、reports/。 | 初始化成功后执行 run status。 |
| **Phase 1 — 权威综述与问题挖掘** | `search --reviews-only --limit 50`（默认旗舰综述优先）→ 选择 2–3 篇 Tier 1 / Tier 2 高相关综述 → fetch → extract → 每篇分别 mine-reviews。首次抓取使用 OA-only；必要时对已入选文献通过 VpnSession HTTP Cookie HTML 读取。 | search_results.json；reviews/fetch_results.json；reviews/extracted/*.json；reviews/open_problems_*.json。 | 搜索、抓取、提取和问题挖掘均完成；至少两篇综述完成逐篇提取。然后执行 run status。 |
| **Phase 2 — 最新文献查重** | 对每条综述未解问题执行关键词检索，并对综述 DOI 及关键种子论文使用 `--snowball-doi <DOI>` 做 OpenAlex 前向施引追踪；限定综述发表之后的年份窗口。单问题目标筛查 **≥20 篇**，再 fetch → extract → 汇总最新语料 → verify-gaps。只允许充分检查后判为 UNRESOLVED 的问题进入下一阶段；SOLVED 移除，PARTIALLY_SOLVED 先缩窄残余问题，BLOCKED_ACCESS 暂停。 | recent/recent_extracted_papers.json；recent/fetch_results.json；recent/gap_report_*.json（必须是 mode=evaluation）。 | 每条问题均有可审计的评估结论及来源记录。然后执行 run status。 |
| **Phase 3 — 假设迭代与红队查新** | 对评估通过的每条问题执行 loop init。Agent 自主生成实质不同的假设；每次提交前必须执行 scoop-scan → resolve-blindspots → loop submit，目标候选池 **≥60–100 篇**（四组以上独立检索式，每组默认最多 25 篇），并对 Top-K 竞品逐篇读取全文；逐条保存四向反证、三项 Finalist Gates、量级/时间尺度预检、独立 Red-Team 和完整 DOI 溯源。未幸存则按状态机生成下一条不同假设，最多三次。 | loops/*.loop.json；scoop/*.scoop_audit.json；scoop/*.resolved.scoop_audit.json 及盲区解析产物。 | 每条 loop 进入 SURVIVED 或 EXHAUSTED；任何 ITERATING、证据阻断或未完成红队审计都不能被视为完成。然后执行 run status。 |
| **Phase 4 — 最终立项报告** | 所有 loop 终态后执行 find-problem run finalize --run-id <run_id>。内部复用 render_research_dossier，不重新评分、不绕过幸存门禁。 | reports/research_dossier.md；reports/research_dossier.summary.json。 | run status 返回 COMPLETED。 |

**Phase 3 硬规则：每次新建 `run_id` 后，必须对该 run 中的每条假设真实执行本轮 `scoop-scan`，并将本轮生成的审计文件写入该 run 自己的 `scoop/` 目录。严禁从任何历史 run 目录复制、链接、改名或复用旧的 `scoop_audit.json`，也不得因目标文件已存在而跳过扫描；本轮扫描失败或未完成时，必须停止后续 `resolve-blindspots` / `loop submit`，不得用历史结果替代。**

标准阶段命令骨架（路径以 run status 返回值为准）：

    find-problem search --query "<研究主题>" --reviews-only --limit 50 --run-id <run_id> --output-root runs
    find-problem fetch --manifest runs/<run_id>/reviews/review_fetch_manifest.json --output-dir runs/<run_id>/reviews --oa-only
    find-problem fetch --manifest runs/<run_id>/reviews/review_vpn_html_fallback_manifest.json --output-dir runs/<run_id>/reviews
    find-problem extract --doi <DOI> --xml <本地XML> --output runs/<run_id>/reviews/extracted
    find-problem mine-reviews --extracted-paper runs/<run_id>/reviews/extracted/<文献>.json --review-year <年份> --output runs/<run_id>/reviews/open_problems_<文献>.json

    find-problem search --query "<问题检索式>" --year-from <综述发表年+1> --year-to <当前年> --snowball-doi <综述DOI> --limit 100 --run-id <problem_id> --output-root runs/<run_id>/recent/searches
    find-problem fetch --manifest runs/<run_id>/recent/recent_fetch_manifest.json --output-dir runs/<run_id>/recent --oa-only
    find-problem fetch --manifest runs/<run_id>/recent/recent_vpn_html_fallback_manifest.json --output-dir runs/<run_id>/recent
    find-problem extract --doi <DOI> --xml <本地XML> --output runs/<run_id>/recent/extracted
    find-problem verify-gaps --problems runs/<run_id>/reviews/open_problems_<综述>.json --run-id <run_id> --output-root runs --output runs/<run_id>/recent/gap_report_<综述>.json

    find-problem loop init --gap-report runs/<run_id>/recent/gap_report_<综述>.json --output-dir runs/<run_id>/loops --max-attempts 3
    find-problem scoop-scan --state runs/<run_id>/loops/<problem>.loop.json --hypothesis-id <H1_v1> --claim "<假设>" --mechanism "<机理>" --target-system "<目标体系>" --limit-per-query 25 --top-k 10 --output runs/<run_id>/scoop/<problem_id>__<H1_v1>.scoop_audit.json
    find-problem resolve-blindspots --scoop-audit runs/<run_id>/scoop/<problem_id>__<H1_v1>.scoop_audit.json --output runs/<run_id>/scoop/<problem_id>__<H1_v1>.resolved.scoop_audit.json --output-dir runs/<run_id>/scoop/<problem_id>__<H1_v1>_resolution
    find-problem loop submit --state runs/<run_id>/loops/<problem>.loop.json --hypothesis-id <H1_v1> --claim "<假设>" --mechanism "<机理>" --target-system "<目标体系>" --scoop-audit runs/<run_id>/scoop/<problem_id>__<H1_v1>.resolved.scoop_audit.json --corpus-dir runs/<run_id>/recent/extracted --findings <四向反证.json> --gate-scores <三门槛与物理预检.json> --topic-scores <六维评分.json> --narrative <proposal_narrative.json>

    find-problem run finalize --run-id <run_id>

上面的 --xml 仅为示例；若实际检索结果是 HTML 或 PDF，使用对应的 --html 或 --pdf 参数。每篇综述单独挖掘、每份 gap report 单独初始化 loop，以确保 review_paper 与问题来源一一对应。汇总最新提取语料时只合并真实 ExtractedPaper JSON，不得合成或改写来源字段。

### 最终用户汇报：固定三段式

最终只汇报以下三段，不输出冗长执行日志，也不展示已淘汰假设的长清单：

1. **Executive Summary — 评分与立项总览。** 给出幸存数、Top-1、加权总分、RECOMMEND / CAUTION / HOLD 建议和简洁排名表；无幸存者时明确写明 NO_FINALIST，不得用未通过门禁的假设填补 Top-1。
2. **Top-1 完整立项核心。** 基于 Dossier 展示研究背景、权威综述锚点、最新研究进展、科学假设与机理、相对 SOTA 的创新点、科学意义，以及可执行的计算或实验验证路线和明确证伪阈值。缺少证据的字段必须标为 NOT_REPORTED。
3. **真实盲区与通道状态。** 汇总尚未读到全文的 Top-K DOI、剩余盲区数量、已完成/未完成检索通道和访问限制。WebVPN Cookie 失效或认证过期时，明确提示用户刷新/更新 Cookie 后重试；继续保留 ACCESS_FAILED，不启动、不弹出 Edge，也不把访问失败当作新颖性证据。

## Required run record

Maintain a structured record for each candidate containing:

- `problem_id`, the review-derived open-problem statement, field context, review DOI/year, exact
  source excerpt, and Step 1B resolution status;
- the latest-literature search window, checked DOIs, answer summary, and provenance;
- `hypothesis_id` and a concise hypothesis statement for every attempted direction;
- the relevant problem context and any observed anomaly/conditions used by the later physical checks;
- order-of-magnitude and timescale calculations, assumptions, units, and source provenance;
- the system-specific features claimed to be indispensable;
- the four mandatory counter-evidence search tracks and their outcomes;
- pass/fail/blocked results for each finalist gate;
- a provenance record for every factual or quantitative claim.

Use `NOT_REPORTED` when a source was inspected and does not provide a requested datum. Use
`ACCESS_FAILED` when the source, document, figure, or supplementary file could not be accessed.
Do not convert either status into a guessed value, a negative result, or evidence in favor of a
hypothesis.

## Quota-Aware Triage Rule (mandatory)

1. Run bibliographic search and screen abstracts plus open-access availability before requesting
   full-text downloads. The initial retrieval pass MUST use the fetch command with the OA-only flag;
   this mode disables both UCAS WebVPN and the Edge CDP fallback.
2. Reuse verified local PDF / PMC XML / publisher article HTML cache entries before making
   network requests. PMC XML and valid publisher full-text HTML are sufficient for reading and
   extraction unless a PDF is explicitly required. Online HTML reading and PMC XML cost **0 PDF
   quota**.
3. For shortlisted decisive papers, try public publisher full-text HTML first, then the UCAS
   WebVPN online full-text HTML reader. The standard fetch path MUST NOT download WebVPN main-text
   PDFs or SI PDFs: do not pass `--allow-vpn-pdf`. Both are disabled by default and consume **0
   PDF quota**. Only when the owner explicitly authorizes WebVPN PDF acquisition may the operator
   add `--allow-vpn-pdf`; use `--require-pdf` only when a verified main PDF is genuinely required
   (this flag also explicitly permits the WebVPN PDF fallback).
4. The daily quota counts **only verified PDF files actually downloaded through WebVPN**. HTTP
   errors, timeouts, authentication failures, redirects/login pages, corrupt/non-PDF responses,
   PMC XML, and public/WebVPN full-text HTML consume **0 PDF quota**. Check the remaining quota
   before each explicitly authorized WebVPN PDF request and record usage only after the downloaded
   bytes pass PDF validation. Never bypass, reset, or silently override the local quota ledger.
   Without explicit PDF authorization, stop after the public and WebVPN HTML routes fail and report
   `html_paywall_or_unsupported_route`; do not attempt main-text or SI PDF downloads.

## Default retrieval: pure HTTP headless

1. The default and preferred retrieval path is fully headless HTTP: local cache, PMC XML,
   public publisher full-text HTML (`Tier1_OA_HTML`), then `VpnSession` with a WebVPN cookie JSON
   for `Tier2_WebVPN_HTML`. This default path has a hard zero-WebVPN-PDF policy.
2. Never open a **visible** browser window, create a visible/persistent Edge profile, take over the
   user's everyday Edge, trigger a remote-debugging approval dialog, or ask the user to log in
   manually. The execution Agent must not open browser windows on its own initiative.
3. An explicitly authorized, **fully background** `headless=True` renderer (Playwright Chromium or
   hidden Edge with an isolated temporary profile and injected existing WebVPN cookies) is
   permitted only as an opt-in last resort (`retrieval.enable_headless_print_pdf: true`, e.g.
   `_elsevier_headless_print_pdf` for `Page.printToPDF` export). It must never use
   `headless=False`, never call `connect_over_cdp` on a user browser, never print cookie values,
   and its generated `%PDF-` artifact costs **0 WebVPN PDF quota**.
4. `--cdp-html` is an opt-in path only after the user has explicitly enabled a debug port
   and authorized the session. It is never a default fallback for missing HTML.

## Optional rendered publisher HTML through an authorized Edge CDP session

1. Only when the user explicitly requests browser rendering (and has enabled a debug
   endpoint) may the find-problem fetch --cdp-html command attach to the already-running
   Edge instance at FIND_PROBLEM_EDGE_CDP_ENDPOINT (default http://127.0.0.1:9222). The
   reader reuses an existing browser context and UCAS WebVPN session; it must never launch,
   kill, or re-profile Edge and must never log cookies, authorization headers, proxy tokens,
   or session values.
2. HTML rendering, DOM inspection, figure image retrieval, and element screenshots are not
   PDF downloads and consume **0 PDF quota**. A rendered page must pass the same fail-closed
   article validator as the HTTP HTML reader; login, authentication, abstract-only, and
   paywall pages are ACCESS_FAILED, not full text.
3. Use --save-figures with CDP HTML reading to save figure PNGs as
   figures/fig_<N>_full_pdf.png. Retain the verbatim standalone caption and DOM bounding boxes.
   Do not infer PDF page numbers or render DPI from browser coordinates.
4. When --include-si is enabled, extract SI links from the rendered DOM, de-proxy known UCAS
   WebVPN prefixes to canonical publisher URLs, and try each public URL through the non-VPN
   HTTP session first. Only after the public request fails may an authenticated WebVPN SI PDF
   request be attempted, and only when PDF quota remains. Count quota only after the response
   passes the verified-PDF check.
5. To export downstream-compatible artifacts, use
   find-problem extract --doi DOI --html PATH --figures-dir DIR --export-wechat-bundle OUT_DIR.
   It writes figures/, full_text_extracted.md, and full_paper_bundle.json with WeChat_bat
   extractor version 2.2.0 keys, figure fields, filenames, and section structures. HTML
   sources explicitly use zero sentinels for inapplicable PDF page number and render DPI;
   these are not claims of PDF pagination.

## Step 1 — Review-First Problem Intake & Latest-Literature Gap Verification

This is a mandatory two-phase entry gate. Do not brainstorm mechanisms or start hypothesis
screening until a candidate has passed both phases.

### Step 1A — Review-First (authoritative review intake)

1. Search for and read authoritative, field-defining review articles published within the most
   recent **2–3 years**. Prefer high-quality reviews in reputable journals or authoritative
   disciplinary venues; record the search date and explain the authority/relevance of each review.
2. Extract only problems that the review itself explicitly identifies as unresolved, open,
   outstanding, or a major limitation requiring further research. Do not turn generic future-work
   boilerplate, your own speculation, or a review author's unsupported implication into an open
   problem.
3. Create one candidate record per distinct problem. Every record MUST include:
   - a stable `problem_id` and a precise, self-contained problem statement;
   - `field_context` explaining the field and the scope in which the gap applies;
   - the review DOI and publication year;
   - provenance identifying the exact review DOI and section/subsection;
   - a verbatim `source_excerpt` from that section that explicitly establishes the open problem.
4. Preserve the exact wording of the excerpt, including qualifiers and scope. Do not fabricate
   quotations, section names, DOI values, or publication years. If the review cannot be read or
   its section cannot be verified, do not create a review-backed `OpenProblem` from a search
   snippet or abstract alone; mark the intake blocked and report the access boundary.
5. Keep separate statements separate when they have different physical premises or answerability.
   Merge duplicates only when their scope and underlying question are demonstrably the same.

### Step 1B — Latest-Literature Gap Verification

For every Step 1A candidate, search the literature published **after that review's publication**
through the current search date. The verification window must be explicit and recorded in
`search_window`; record every inspected DOI in `checked_dois` and attach provenance to the
evidence used for the decision.

Assign exactly one `ResolutionStatus`:

- `SOLVED`: post-review literature provides a clear, evidence-backed answer to the stated
  question. Record the decisive DOI(s) and answer summary, then remove the problem from the
  hypothesis pipeline.
- `PARTIALLY_SOLVED`: later work answers a material part of the question but leaves a narrower
  residue. State what is answered and what remains open. Refine the residual question into a
  separately scoped problem and repeat Step 1B; do not treat the original broad question as
  `UNRESOLVED`.
- `BLOCKED_ACCESS`: access, authentication, network, or document-rendering failure prevents
  inspection of decisive post-review work. Fail closed: do not infer that the question remains
  open, and do not send it to hypothesis generation until the evidence can be checked.
- `UNRESOLVED`: the relevant post-review literature has been inspected sufficiently and no
  satisfactory answer to the stated question is found. Record the searched databases/terms,
  search date, checked DOIs, access limits, and why the inspected evidence does not resolve it.

A search result, title, abstract, citation count, or inaccessible full text is not proof that a
problem is solved or unresolved. Distinguish an inspected negative result from missing access.
Only verified `UNRESOLVED` problems may enter Step 2 and the Hypothesis Iteration Loop.

## Step 2 — Order-of-Magnitude & Timescale Pre-Check (mandatory physics gate)

Before proposing or ranking a mechanism, perform both checks below. Show equations, units,
assumptions, parameter ranges, and provenance; an unquantified assertion is not a completed check.

### 2A. Concentration / energy dominance

- Determine whether the proposed active species/field is an **active scalar** (its concentration,
  energy, flux, or coupling can materially control the process) or a **passive scalar** (it is
  transported or observed but is not shown to control the process).
- Compare the candidate driver with the dominant background species, energy reservoir, competing
  pathway, and relevant thermal/mechanical/chemical scale.
- Estimate dimensionless ratios or explicit order-of-magnitude comparisons (for example,
  concentration ratio, chemical-potential/energy ratio, flux ratio, or coupling strength).
- State the threshold at which the candidate could plausibly dominate and whether measured values
  cross it. Do not label a species active solely because it is detectable or correlated.

### 2B. Characteristic-timescale alignment

- Estimate the characteristic time for the proposed mechanism and the observed process using
  independently justified parameters (for example, diffusion, reaction, exchange, transport,
  relaxation, nucleation, or residence time as applicable).
- Compare the timescales on a common basis and state whether the proposed process is fast enough
  and persists long enough to explain the anomaly.
- Include uncertainty or a defensible range where inputs vary. Do not compare unlike quantities
  without stating the conversion or physical meaning.

If a required parameter cannot be established, mark it `NOT_REPORTED`; if the source needed to
establish it cannot be accessed, mark it `ACCESS_FAILED`. A candidate with a missing decisive
scale or timescale is `BLOCKED_PRECHECK`, not a finalist. Do not fill gaps with typical values
unless clearly labeled as external estimates with their own provenance and sensitivity analysis.

## Step 3 — System Irreplaceability Check

1. List the physical, chemical, biological, geological, or instrumental features that are unique
   to the target system and that the proposed explanation actually uses.
2. Compare those features with the closest adjacent-field systems and existing mechanisms.
3. Ask whether the hypothesis survives unchanged after replacing the target system with a familiar
   template from an adjacent field.
4. Reject a candidate when its novelty is only renamed terminology, parameter tuning, or a direct
   template transfer that does not depend on an indispensable feature of the target system.
5. Record the specific system feature that makes the problem irreducible to the adjacent-field
   prototype. If no such feature can be demonstrated, mark `REJECTED_TEMPLATE_TRANSFER`.

## Step 4 — Adversarial Falsification Search (mandatory; all tracks required)

Search for evidence against the candidate, not merely for supporting citations. Every run must
explicitly inspect and record all four tracks:

1. **Blank and negative controls:** blank samples, null conditions, inactive controls, sham
   treatments, contamination checks, baseline/background subtraction, and reported null results.
2. **Extreme limits and boundary conditions:** zero/vanishing and high-concentration limits,
   high/low temperature or pressure, limiting geometries, saturation, conservation constraints,
   and parameter regimes where the mechanism should fail.
3. **Prior scoops and near-prior art:** earlier papers, reviews, patents, preprints, theses, and
   supplementary information that may already state the same mechanism, anomaly, or prediction.
4. **Adjacent-field prototypes:** established explanations or demonstrations in neighboring
   disciplines that could make the candidate a template transfer rather than a paradigm shift.

For each track, record search terms, sources/databases, search date, inspected records, relevant
counter-evidence, provenance, and outcome. A completed search with no counter-evidence is not
proof of absence. If a source or SI file cannot be accessed, mark that item `ACCESS_FAILED` and
leave the track unresolved. If the relevant datum is not supplied by an accessible source, mark it
`NOT_REPORTED`. Do not treat missing access as a clean falsification search.

If an earlier work already establishes the same essential mechanism or prediction, mark the
candidate `SCOOPED` and cite the prior work. If direct evidence contradicts a required premise,
mark `FALSIFIED`. Otherwise retain `OPEN` until the evidence supports a defensible verdict.

### Independent Red-Team Separation (Red-Team Separation; mandatory)

- The original review DOI is intake context only. It is **never external evidence** for any of
  the four adversarial-search vectors, and must not be counted as a searched prior-art,
  counterexample, or independent corroboration source. Every adversarial evidence DOI must be
  independent of `OpenProblem.review_doi`; cite and inspect the actual external paper, patent,
  preprint, thesis, or other primary record.
- In particular, `direct_counterexamples` and `recent_theoretical_scoops` must contain
  independently sourced evidence. Re-quoting the review's own gap statement, summary, or
  reference list without inspecting the cited external work is not a completed attack.
- Before `loop submit`, perform a separate one-vote review as a skeptical journal referee /
  red-team reviewer. Focus specifically on **SCOOPED**: search the exact proposed causal
  mechanism and its essential predictions, including classic characterization methods and
  established measurement protocols. Ask whether an earlier paper already demonstrated the
  same mechanism, even if it used different terminology or a neighboring application.
- If an inspected independent paper or classic method already establishes the same essential
  mechanism or prediction, the red-team verdict is `SCOOPED` and is an unconditional kill for
  that attempt. Record the decisive DOI and exact source span, persist the failed direction,
  and continue the bounded loop with a genuinely different `H_v2`. Do not soften the verdict,
  relabel the same mechanism, or let positive finalist scores overrule this veto.
- A `NO_KILL` decision must state what the closest counterexample / prior-art record was and
  why it did not kill the hypothesis, or provide a non-empty `counter_evidence_checked`
  record. Generic statements such as "no contradictory evidence found" are insufficient.

## Step 5 — Three Finalist Gates (all three must pass)

A candidate may be presented as a **finalist** only when all gates below pass independently:

- **Gate A — Explains an existing unexplained anomaly:** The hypothesis explains the Step 1
  observation better than the stated baseline and does not merely restate the observation.
  Identify which evidence the explanation accounts for and which remains unexplained.
- **Gate B — Fundamental paradigm shift:** The hypothesis changes a governing assumption,
  causal assignment, dominant variable, or accepted mechanism. Incremental parameter adjustment,
  a new label, or an adjacent-field template does not pass.
- **Gate C — Sharp falsifiable experimental prediction:** State a measurable outcome, the variable
  to manipulate, the predicted direction or quantitative range, the conditions, the control, and
  an observation that would falsify the hypothesis. A vague call for “more experiments” fails.

Record `PASS`, `FAIL`, or `BLOCKED` for each gate with supporting provenance. All three must be
`PASS`; `BLOCKED` is not a pass. A finalist must also have completed Step 4 without unresolved
mandatory search tracks and must not be `FALSIFIED` or `SCOOPED`.

## Step 6 — Fail-Closed Provenance (applies to every step)

1. Never fabricate or silently infer a citation, DOI, author, year, number, unit, figure/table
   label, section name, quote, or supplementary-information (SI) detail.
2. Every factual claim, mechanistic premise, quantitative value, counter-evidence item, and gate
   decision must carry provenance with all three fields: `DOI`, `section`, and `figure/table`.
   Use the literal `NOT_REPORTED` for a field absent from an inspected source. If the source could
   not be inspected, use `ACCESS_FAILED` and do not assert the claim as source-supported.
3. Distinguish `ACCESS_FAILED` (the information source could not be reached/read) from
   `NOT_REPORTED` (the accessible source did not state the information). Distinguish both from a
   documented negative result.
4. Preserve source wording and units when extracting values. Any conversion or calculation must
   retain the input values, formula, assumptions, and provenance for every input.
5. A search snippet, abstract-only record, inaccessible PDF, or unavailable SI is not evidence that
   the unseen full text or SI contains a particular result. State the access boundary explicitly.
6. Never fill missing SI details from the main article, another paper, model memory, or plausible
   conventions. Record SI as `ACCESS_FAILED` or `NOT_FOUND` as appropriate.
7. When a required provenance field or decisive source is absent, fail closed: downgrade the claim
   to unverified, block the affected gate, and do not promote the candidate.

## Hypothesis Iteration Loop (mandatory for every UNRESOLVED problem)

Run an independent, bounded loop for each problem whose Step 1B status is `UNRESOLVED`.
The execution Agent owns candidate generation and iteration; do not stop after the first failed
hypothesis or ask the user to invent replacement mechanisms.

1. Initialize `HypothesisLoopState` with the problem's `OpenProblem`, `max_attempts = 3`,
   `status = ITERATING`, empty `attempts`, and empty `banned_directions`.
2. Autonomously propose a concrete candidate hypothesis and record a one-based
   `attempt_index`, `hypothesis_id`, statement, mechanism summary, and target system in a
   `HypothesisAttempt`.
3. **Before every new hypothesis is submitted**, execute
   `find-problem scoop-scan --state <loop.json> --hypothesis-id <id> --claim "<claim>" --mechanism "<mechanism>" --target-system "<system>"`.
   Run at least four independent, mechanism-directed query families across OpenAlex,
   Crossref posted-content (ChemRxiv, bioRxiv, and Research Square where indexed), arXiv,
   and enabled scholarly indexes. Retain executed queries, screened-candidate counts, and
   preprint counts in `scoop_audit.json`.
4. Rank the broad recall set and attempt full-text retrieval for every Top-K nearest competitor.
   Compare each accessible full text with the exact causal mechanism and predicted observations.
   Record per-paper `overlap_summary` and `key_difference`; list every inaccessible or
   extraction-failed DOI in `blind_spot_dois`. An access failure is never clean negative evidence.
   Pass the record to `loop submit --scoop-audit <scoop_audit.json>`. High-confidence survival
   is rejected when no query was executed or no query independently relates to the mechanism.
5. A candidate becomes a survivor only after it passes the quantitative pre-check, system
   irreplaceability check, all four adversarial-search tracks, all three finalist gates, and the
   fail-closed provenance gate. Set the loop to `SURVIVED`, record its
   `finalist_hypothesis_id`, and stop iterating that problem.
6. If any stage rejects, falsifies, scoops, or blocks the candidate from promotion, record the
   attempt's `verdict`, `kill_stage`, `kill_reason`, and `audit_report_path`. Add the
   specific failed mechanistic direction and its reason to `banned_directions` before generating
   another candidate. Do not retry the same mechanism with cosmetic wording, renamed terminology,
   or parameter-only changes; the next attempt must use a genuinely different causal/mechanistic
   path and must be checked against the banned list.
7. A `BLOCKED` gate is an operational exclusion for this run, not scientific proof that the
   mechanism is false. Record the access/evidence failure explicitly in the kill reason and
   banned-direction entry so the same uncheckable route is not silently retried; it may be
   reconsidered only when the blocking evidence becomes accessible.
8. Continue until one candidate is `SURVIVED` or the number of attempts reaches
   `max_attempts`. If all allowed attempts are eliminated or blocked, set status to
   `EXHAUSTED`; do not silently increase the attempt budget or lower a gate.
9. A problem marked `SOLVED` or `BLOCKED_ACCESS` never enters this loop. A
   `PARTIALLY_SOLVED` problem must first be narrowed to a well-defined residual gap and pass
   Step 1B as `UNRESOLVED`.

The final user-facing report MUST present only hypotheses whose loop status is `SURVIVED`.
Include at most a minimal aggregate elimination summary (for example, attempts screened and
counts by rejection stage/verdict); do not expose a long catalogue of failed candidate mechanisms.
If every loop is `EXHAUSTED`, state plainly that no hypothesis survived the required checks.
Do not promote an `ITERATING`, `EXHAUSTED`, `BLOCKED_ACCESS`, or otherwise unverified candidate.

## Completion report

Return (a) each surviving `OpenProblem` and its review provenance, (b) its latest-literature
verification summary, (c) the surviving hypothesis with the Step 2–6 calculations, system
irreplaceability result, four adversarial-search tracks, three finalist-gate statuses, and full
claim provenance, and (d) a minimal aggregate count of eliminated attempts by stage/verdict.
Show only `SURVIVED` hypotheses, not failed candidate details. If no loop survives, report
**no surviving hypothesis** (and whether the attempt budget was exhausted) rather than relaxing
the protocol.


## Structured Proposal Narrative and Research Dossier (mandatory for survivors)

Before submitting a candidate that is intended to become `SURVIVED`, create a
`proposal_narrative.json` and pass it with `loop submit --narrative proposal_narrative.json`.
The file is a structured, source-grounded proposal package, not free-form model prose:

- `background`, `innovation`, and `significance` are lists of
  `{ "text": "...", "dois": ["10...."] }` claim objects.
- `state_of_the_art.summary` uses the same cited-claim shape.
  `state_of_the_art.prior_works` is a list whose every entry contains
  `doi`, `approach`, `key_finding`, and `limitation`.
- `verification_plan` is a list of milestones. Each entry must include
  `step`, `software_method`, `control_design`, `milestone`,
  `falsification_threshold`, and a non-empty `dois` list.

Every factual claim in the narrative must carry its supporting DOI list. Do not invent
DOIs, article findings, quantitative parameters, or paid-access status. The DOI must be
present in the inspected local literature corpus or in another explicitly verified source;
a DOI string alone is not proof that a paper supports the claim. Preserve section and
figure/table coordinates wherever the evidence gate supplies them. Compare every accessible
Top-K competitor paper-by-paper, recording its approach, key finding, limitation,
full-text access status, overlap, and key difference. Keep unread or extraction-failed
Top-K DOI records in the blind-spot list; never call an unread paper evidence of novelty.

The normal final deliverable is the full dossier:
`find-problem report --loops-dir <loops_dir> --output <report.md> --format dossier`.
Use `--format summary` only when a compact survivor overview is explicitly requested.
Absent narrative fields or absent source data must render as `NOT_REPORTED`; do not
fill them from model memory or plausible assumptions. The dossier's final DOI/section/
figure-table table may contain only source coordinates that passed the applicable
provenance gate.

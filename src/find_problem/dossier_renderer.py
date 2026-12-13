"""Proposal-ready, provenance-aware research dossier renderer."""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from typing import Any

from .schemas import HypothesisLoopState, LoopStatus


def _value(value: Any, default: str = "NOT_REPORTED") -> str:
    if value is None or value == "":
        return default
    return str(getattr(value, "value", value))


def _cell(value: Any) -> str:
    return _value(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _survivors(states: list[HypothesisLoopState]) -> list[tuple[Any, Any, Mapping[str, Any]]]:
    survivors = []
    for state in states:
        status = _value(getattr(state, "status", ""))
        finalist_id = getattr(state, "finalist_hypothesis_id", None)
        if status != LoopStatus.SURVIVED.value or not finalist_id:
            continue
        attempt = next(
            (
                item for item in state.attempts
                if item.hypothesis_id == finalist_id and item.verdict == "SURVIVED"
            ),
            None,
        )
        if attempt is None:
            continue
        details = _mapping(getattr(state, "_attempt_details", {})).get(finalist_id, {})
        survivors.append((state, attempt, _mapping(details)))
    survivors.sort(key=_survivor_sort_key, reverse=True)
    return survivors


def _score_total(card: Mapping[str, Any]) -> float:
    value = card.get("weighted_total")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return -1.0
    return float(value)


def _dimension_capped_score(card: Mapping[str, Any], dimension_name: str, direct_key: str) -> float:
    direct = card.get(direct_key)
    if isinstance(direct, (int, float)) and not isinstance(direct, bool):
        return float(direct)
    wanted = "".join(character for character in dimension_name.casefold() if character.isalnum())
    for item in _dimensions(card):
        actual = "".join(
            character for character in str(item.get("name", "")).casefold() if character.isalnum()
        )
        value = item.get("capped_score")
        if actual == wanted and isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return -1.0


def _safe_count(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _survivor_sort_key(item: tuple[Any, Any, Mapping[str, Any]]) -> tuple[Any, ...]:
    state, attempt, details = item
    card = _mapping(details.get("topic_scorecard"))
    scoop = _scoop(details)
    blindspots = scoop.get("blind_spot_dois", [])
    blindspot_count = len(blindspots) if isinstance(blindspots, list) else 0
    return (
        _score_total(card),
        _dimension_capped_score(card, "Anti-Scoop Confidence", "anti_scoop_capped_score"),
        _dimension_capped_score(card, "Novelty & Paradigm Shift", "novelty_capped_score"),
        -blindspot_count,
        _safe_count(scoop.get("total_candidates_screened")),
        str(getattr(attempt, "hypothesis_id", "")),
    )


def _dimensions(card: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    values = card.get("dimensions", [])
    return [item for item in values if isinstance(item, Mapping)] if isinstance(values, list) else []


def _short(text: Any, limit: int = 140) -> str:
    value = _cell(text)
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _render_claims(lines: list[str], rows: Any) -> None:
    if not isinstance(rows, list) or not rows:
        lines.append("- NOT_REPORTED")
        return
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        claim = row.get("text", "NOT_REPORTED")
        dois = row.get("dois", [])
        doi_text = ", ".join(str(doi) for doi in dois) if isinstance(dois, list) else "NOT_REPORTED"
        lines.append(f"- {_cell(claim)} (DOI: {_cell(doi_text)})")


def _scoop(details: Mapping[str, Any]) -> Mapping[str, Any]:
    candidate = details.get("scoop_audit")
    return candidate if isinstance(candidate, Mapping) else {}


def _audit(details: Mapping[str, Any]) -> Mapping[str, Any]:
    return _mapping(details.get("audit_result"))


def _provenance_rows(state: Any, details: Mapping[str, Any], audit: Mapping[str, Any]) -> list[dict[str, str]]:
    """Return only coordinates carried by the review, gap gate, or verified hypothesis gate."""
    rows: dict[tuple[str, str, str], dict[str, str]] = {}

    def add(value: Any) -> None:
        if isinstance(value, Mapping):
            doi = value.get("doi")
            section = value.get("section")
            figure = value.get("figure_table")
            if all(isinstance(item, str) and item.strip() for item in (doi, section, figure)):
                key = (doi.strip(), section.strip(), figure.strip())
                rows[key] = {"doi": key[0], "section": key[1], "figure_table": key[2]}
            for child in value.values():
                if isinstance(child, (Mapping, list, tuple)):
                    add(child)
        elif isinstance(value, (list, tuple)):
            for child in value:
                add(child)

    review = getattr(getattr(state, "open_problem", None), "provenance", None)
    if review is not None and callable(getattr(review, "to_dict", None)):
        add(review.to_dict())
    add(getattr(state, "_gap_check_result", {}))
    if details.get("provenance_passed") is True:
        add(audit.get("matrix", []))
        add(audit.get("provenance_report", audit.get("provenance_gate", {})))
    return [rows[key] for key in sorted(rows)]


def _render_scorecard(lines: list[str], card: Mapping[str, Any]) -> None:
    lines.extend([
        "| 维度 | 原始分 | 封顶后 | 权重 | 主要依据 | 封顶原因 |",
        "|---|---:|---:|---:|---|---|",
    ])
    dims = _dimensions(card)
    if not dims:
        lines.append("| NOT_REPORTED | — | — | — | NOT_REPORTED | NOT_REPORTED |")
    for item in dims:
        evidence = ", ".join(map(str, item.get("evidence_dois", [])))
        rationale = str(item.get("rationale") or "NOT_REPORTED")
        if evidence:
            rationale += f"（DOI: {evidence}）"
        lines.append(
            f"| {_cell(item.get('name'))} | {_cell(item.get('raw_score'))} | "
            f"{_cell(item.get('capped_score'))} | {_cell(item.get('weight'))} | "
            f"{_cell(rationale)} | {_cell(item.get('cap_reason') or '—')} |"
        )
    lines.append("")
    lines.append(
        f"- **加权总分：** {_cell(card.get('weighted_total'))}/100；"
        f"**立项建议：** {_cell(card.get('recommendation'))}"
    )
    risks = card.get("blocking_risks", [])
    if isinstance(risks, list) and risks:
        lines.append("- **主要风险：**")
        lines.extend(f"  - {_cell(risk)}" for risk in risks)
    else:
        lines.append("- **主要风险：** NOT_REPORTED")


def _render_state_of_art(lines: list[str], narrative: Mapping[str, Any]) -> None:
    section = _mapping(narrative.get("state_of_the_art"))
    lines.append("**研究进展综述：**")
    _render_claims(lines, section.get("summary"))
    lines.extend([
        "",
        "| 代表文献 DOI | 文献标题 | 重叠/已有方法结论 | 关键差异/局限 |",
        "|---|---|---|---|",
    ])
    works = section.get("prior_works", [])
    if not isinstance(works, list) or not works:
        lines.append("| NOT_REPORTED | NOT_REPORTED | NOT_REPORTED |")
        return
    for work in works:
        if not isinstance(work, Mapping):
            continue
        title = work.get("title") or work.get("approach")
        overlap = work.get("overlap_summary") or (
            f"方法：{work.get('approach')}; 发现：{work.get('key_finding')}"
        )
        difference = work.get("key_difference") or work.get("limitation")
        lines.append(
            f"| {_cell(work.get('doi'))} | {_cell(_short(title, 120))} | "
            f"{_cell(_short(overlap, 160))} | {_cell(_short(difference, 180))} |"
        )


def _render_verification(lines: list[str], plan: Any) -> None:
    lines.extend([
        "| 里程碑/步骤 | 软件与方法 | 对照设计 | 完成节点 | 明确证伪阈值 | DOI依据 |",
        "|---|---|---|---|---|---|",
    ])
    if not isinstance(plan, list) or not plan:
        lines.append("| NOT_REPORTED | NOT_REPORTED | NOT_REPORTED | NOT_REPORTED | NOT_REPORTED | NOT_REPORTED |")
        return
    for item in plan:
        if not isinstance(item, Mapping):
            continue
        dois = item.get("dois", [])
        lines.append(
            f"| {_cell(item.get('step'))} | {_cell(item.get('software_method'))} | "
            f"{_cell(item.get('control_design'))} | {_cell(item.get('milestone'))} | "
            f"{_cell(item.get('falsification_threshold'))} | "
            f"{_cell(', '.join(map(str, dois)) if isinstance(dois, list) else 'NOT_REPORTED')} |"
        )


def render_research_dossier(states: list[HypothesisLoopState]) -> str:
    """Render ranked, survivor-only dossiers without inventing absent narrative or sources."""
    survivors = _survivors(states)
    lines = [
        "# 科研立项决策报告（Research Dossier）",
        "",
        "## Executive Summary — 立项决策总览表",
        "",
        "| 排名 | Problem ID | Hypothesis ID | 课题简述 | 六维得分（封顶后/5） | 总分/100 | 立项建议 | 查新筛查量 | 盲区数 |",
        "|---:|---|---|---|---|---:|---|---:|---:|",
    ]
    if not survivors:
        lines.extend([
            "| — | — | — | — | — | — | — | — | — |",
            "",
            "**NO_FINALIST** — 没有通过全部证伪与溯源门禁的幸存课题。",
        ])
    for rank, (state, attempt, details) in enumerate(survivors, start=1):
        card = _mapping(details.get("topic_scorecard"))
        scoop = _scoop(details)
        dims = _dimensions(card)
        dimension_text = "; ".join(
            f"{item.get('name', 'NOT_REPORTED')}:{item.get('capped_score', '—')}"
            for item in dims
        ) or "NOT_REPORTED"
        blindspots = scoop.get("blind_spot_dois", [])
        blindspot_count = len(blindspots) if isinstance(blindspots, list) else 0
        lines.append(
            f"| {rank} | {_cell(state.problem_id)} | {_cell(attempt.hypothesis_id)} | "
            f"{_cell(_short(attempt.statement))} | {_cell(dimension_text)} | "
            f"{_cell(card.get('weighted_total'))} | {_cell(card.get('recommendation'))} | "
            f"{_cell(scoop.get('total_candidates_screened'))} | {blindspot_count} |"
        )
    lines.extend([
        "",
        "并列排序规则：weighted_total、Anti-Scoop 封顶分、Novelty 封顶分、盲区更少者、筛查候选总数、Hypothesis ID 依次确定排名；除盲区数按升序外，其余字段按降序。",
    ])

    for rank, (state, attempt, details) in enumerate(survivors, start=1):
        narrative = _mapping(details.get("proposal_narrative"))
        card = _mapping(details.get("topic_scorecard"))
        scoop = _scoop(details)
        audit = _audit(details)
        physical = details.get("physical_precheck_summary", details.get("physical_precheck"))
        prediction = (
            details.get("experimental_prediction")
            or details.get("falsifiable_experimental_prediction")
            or audit.get("falsifiable_experimental_prediction")
        )
        lines.extend([
            "",
            "---",
            "",
            f"# Dossier {rank}: {attempt.hypothesis_id}",
            "",
            f"- Problem ID: {state.problem_id}",
            f"- 研究问题：{state.open_problem.statement}",
            f"- 研究领域：{state.open_problem.field_context}",
            f"- 幸存假设：{attempt.statement}",
            f"- 目标体系：{attempt.target_system}",
            "",
            "## 评分卡明细",
            "",
        ])
        _render_scorecard(lines, card)
        lines.extend([
            "",
            "## 一、选题背景与原始综述锚点",
            "",
            "**领域背景与痛点：**",
        ])
        _render_claims(lines, narrative.get("background"))
        provenance = state.open_problem.provenance
        lines.extend([
            "",
            f"**原始综述锚点：** DOI {provenance.doi}；章节：{provenance.section}；图表：{provenance.figure_table}",
            "",
            "**综述原文摘录：**",
            "",
            f"> {state.open_problem.source_excerpt}",
            "",
            "## 二、当前研究进展与局限总结",
            "",
        ])
        _render_state_of_art(lines, narrative)
        lines.extend([
            "",
            "## 三、科学假设与核心创新点",
            "",
            f"**科学假设：** {attempt.statement}",
            "",
            f"**机理路径：** {attempt.mechanism_summary}",
            "",
            "**相对 SOTA 的核心突破（Delta）：**",
        ])
        _render_claims(lines, narrative.get("innovation"))
        lines.extend([
            "",
            "**物理量级/时间尺度预检：**",
        ])
        if isinstance(physical, Mapping):
            lines.append(f"- 通过状态：{_cell(physical.get('passed'))}")
            lines.append(f"- 预检摘要：{_cell(physical.get('summary') or physical.get('reason'))}")
            parameters = physical.get("parameters")
            if isinstance(parameters, Mapping):
                lines.extend(f"- {key}: {_cell(value)}" for key, value in parameters.items())
            elif parameters is None:
                lines.append("- 具体量级参数：NOT_REPORTED")
        else:
            lines.append(f"- {_cell(physical)}")
        lines.extend(["", "## 四、研究意义", ""])
        _render_claims(lines, narrative.get("significance"))
        lines.extend(["", "## 五、验证路线与可证伪判据", ""])
        _render_verification(lines, narrative.get("verification_plan"))
        lines.extend([
            "",
            f"**现有可证伪预测：** {_cell(prediction)}",
            "",
            "## 六、全方位防撞车审计与最接近竞品对比",
            "",
            f"- 总筛查篇数：{_cell(scoop.get('total_candidates_screened'))}",
            f"- 预印本筛查数：{_cell(scoop.get('preprint_candidates_screened'))}",
            f"- 独立检索式数量：{len(scoop.get('queries_executed', [])) if isinstance(scoop.get('queries_executed'), list) else 'NOT_REPORTED'}",
            f"- 查新覆盖充分性：{_cell(scoop.get('coverage_sufficient'))}",
            "",
            "| Top-K竞品 DOI | 文献标题 | 全文状态 | 重叠分析 | 关键差异 |",
            "|---|---|---|---|---|",
        ])
        competitors = scoop.get("nearest_competitors", [])
        if not isinstance(competitors, list) or not competitors:
            lines.append("| NOT_REPORTED | NOT_REPORTED | NOT_REPORTED | NOT_REPORTED | NOT_REPORTED |")
        else:
            for competitor in competitors:
                if not isinstance(competitor, Mapping):
                    continue
                lines.append(
                    f"| {_cell(competitor.get('doi'))} | {_cell(_short(competitor.get('title'), 120))} | "
                    f"{_cell(competitor.get('fulltext_status'))} | "
                    f"{_cell(_short(competitor.get('overlap_summary'), 160))} | "
                    f"{_cell(_short(competitor.get('key_difference'), 180))} |"
                )
        lines.extend(["", "**未读全文/付费访问盲区（红色警示）：**"])
        blindspots = scoop.get("blind_spot_dois", [])
        if isinstance(blindspots, list) and blindspots:
            for doi in blindspots:
                lines.append(
                    f"- 🔴 **{_cell(doi)}** — 未读全文盲区；访问/提取失败或未成功读取，"
                    "是否属于付费墙限制：NOT_REPORTED（不得据此判定不存在竞品）。"
                )
        else:
            lines.append("- 无已记录盲区；仍以本次 Top-K 和检索覆盖范围为边界。")
        triaged = scoop.get("triaged_non_competing", [])
        triaged = [item for item in triaged if isinstance(item, Mapping)] if isinstance(triaged, list) else []
        lines.append(
            f"- **经标题+摘要审计排除的非直接竞品/早期背景方法论文：** {len(triaged)} 项。"
        )
        if triaged:
            for item in triaged:
                lines.append(
                    f"  - {_cell(item.get('doi'))} [{_cell(item.get('category'))}; "
                    f"年份：{_cell(item.get('year'))}] — 排除理由：{_cell(item.get('reason'))}"
                )
        else:
            lines.append("  - 无人工排除记录。")
        lines.extend([
            "",
            "## 七、完整文献溯源表（仅列门禁验证通过的来源坐标）",
            "",
            "| DOI | 章节 | 图/表 |",
            "|---|---|---|",
        ])
        provenance_rows = _provenance_rows(state, details, audit)
        if provenance_rows:
            for row in provenance_rows:
                lines.append(f"| {_cell(row['doi'])} | {_cell(row['section'])} | {_cell(row['figure_table'])} |")
        else:
            lines.append("| NOT_REPORTED | NOT_REPORTED | NOT_REPORTED |")

        cited = {
            doi
            for item in _dimensions(card)
            for doi in item.get("evidence_dois", [])
            if isinstance(doi, str)
        }
        verified = {item["doi"] for item in provenance_rows}
        narrative_dois: set[str] = set()
        def collect_dois(value: Any) -> None:
            if isinstance(value, Mapping):
                if isinstance(value.get("dois"), list):
                    narrative_dois.update(str(doi) for doi in value["dois"])
                if isinstance(value.get("doi"), str):
                    narrative_dois.add(value["doi"])
                for child in value.values():
                    if isinstance(child, (Mapping, list, tuple)):
                        collect_dois(child)
            elif isinstance(value, (list, tuple)):
                for child in value:
                    collect_dois(child)
        collect_dois(narrative)
        not_gate_verified = sorted((cited | narrative_dois) - verified)
        if not_gate_verified:
            lines.extend([
                "",
                "**未进入门禁溯源表的引用 DOI（不可作为已验证证据）：** " + ", ".join(not_gate_verified),
            ])

    lines.extend([
        "",
        "---",
        "",
        "## 精简附录：被淘汰假设的死因统计",
        "",
        "| 淘汰阶段/死因 | 数量 |",
        "|---|---:|",
    ])
    killed = [
        attempt
        for state in states
        for attempt in state.attempts
        if attempt.verdict != "SURVIVED"
    ]
    counts = Counter(attempt.kill_stage or "NOT_REPORTED" for attempt in killed)
    if counts:
        for stage, count in sorted(counts.items()):
            lines.append(f"| {_cell(stage)} | {count} |")
    else:
        lines.append("| 无淘汰记录 | 0 |")
    lines.extend([
        "",
        f"- 循环总数：{len(states)}；幸存课题数：{len(survivors)}；淘汰尝试数：{len(killed)}。",
        "",
        "> 报告只呈现通过 SURVIVED 状态机门禁的课题；缺失叙事、来源或参数均显式标记 NOT_REPORTED，不得用模型推断补齐。",
        "",
    ])
    return "\n".join(lines)

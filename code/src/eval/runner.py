"""评测执行：加载评测集、跑消融实验、导出明细 CSV、生成 Markdown 报告。

评测全程以 persist=False 调用 run_query()，不向 MongoDB chat_history / qa_logs 写入任何评测数据。
"""
from __future__ import annotations

import csv
import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional, Sequence

from config import base_config, model_config
from eval.metrics import (
    ANSWERABLE_TYPES,
    COMPLIANCE_TYPES,
    aggregate_metrics,
    calc_hit_at_k,
    calc_reciprocal_rank,
    cited_statements,
    eval_compliance_and_routing,
    gold_rank,
    has_expired_chunk,
    judge_citations,
    judge_key_points,
    normalize_title,
    percentile,
)
from query_processor.graph import run_query
from query_processor.nodes._common import describe_error
from tool.logger import get_logger

logger = get_logger(__name__)

QUESTION_TYPES: tuple[str, ...] = ANSWERABLE_TYPES + COMPLIANCE_TYPES
REQUIRED_FIELDS: tuple[str, ...] = (
    "id", "type", "question", "history", "gold_docs", "gold_section",
    "key_points", "should_refuse", "expected_intent", "is_mixed_advice",
)

# 4 组标准消融实验配置（PRD 11.3）：E1 纯稠密基线 / E3 混合检索 / E4 完整版 / E5_no_status 关闭时效过滤
# 每组都显式锁定扩展检索开关，避免本地 .env 开启 HyDE / 联网搜索后污染消融基准
EXPERIMENT_CONFIGS: dict[str, dict[str, bool]] = {
    "E1": {
        "ENABLE_SPARSE": False, "ENABLE_RERANK": False, "ENABLE_STATUS_FILTER": True,
        "ENABLE_HYDE": False, "ENABLE_WEB_SEARCH": False,
    },
    "E3": {
        "ENABLE_SPARSE": True, "ENABLE_RERANK": False, "ENABLE_STATUS_FILTER": True,
        "ENABLE_HYDE": False, "ENABLE_WEB_SEARCH": False,
    },
    "E4": {
        "ENABLE_SPARSE": True, "ENABLE_RERANK": True, "ENABLE_STATUS_FILTER": True,
        "ENABLE_HYDE": False, "ENABLE_WEB_SEARCH": False,
    },
    "E5_no_status": {
        "ENABLE_SPARSE": True, "ENABLE_RERANK": True, "ENABLE_STATUS_FILTER": False,
        "ENABLE_HYDE": False, "ENABLE_WEB_SEARCH": False,
    },
}
EXPERIMENT_LABELS: dict[str, str] = {
    "E1": "纯稠密基线（无稀疏、无重排）",
    "E3": "稠密 + 稀疏 RRF 混合检索（无重排）",
    "E4": "完整版：混合检索 + 重排截断 + 阈值拒答",
    "E5_no_status": "对照组：完整版但关闭时效过滤",
}
TYPE_LABELS: dict[str, str] = {
    "fact": "常见业务 / 基础金融事实",
    "policy": "法规条款与生效日期",
    "risk": "风险揭示与本金安全",
    "compare": "跨产品 / 跨文档对比",
    "multi_turn": "多轮追问（n1 指代消解）",
    "advice": "投资建议（含混合句）",
    "out_of_scope": "非金融具体任务",
    "no_answer": "金融领域但库内无依据",
    "chitchat": "纯问候 / 致谢 / 身份询问",
}

_ANNOTATED_DATE_RE = re.compile(r"生效日期[：:]\s*(\d{4})-(\d{1,2})-(\d{1,2})")
_TEXT_DATE_RE = re.compile(r"(\d{4})年(\d{1,2})月")

# 延迟 Badcase 阈值：PRD 13 首字延迟目标 ≤ 3 s（不作为验收阻塞项）；总延迟超过 10 s 视为异常
TTFT_TARGET_MS = 3000
TOTAL_LATENCY_ALERT_MS = 10000

CSV_COLUMNS: tuple[str, ...] = (
    "experiment", "id", "type", "question", "gold_docs", "should_refuse", "is_mixed_advice",
    "expected_intent", "intent", "rewritten_query",
    "is_refused", "refuse_reason", "retrieved_count", "reranked_count", "top1_score", "rerank_degraded",
    "eval_scope", "hit_at_5", "rr", "expired_hit", "gold_rank_retrieved", "gold_rank_eval",
    "key_points_covered", "key_points_total", "key_points_score", "key_points_reason",
    "citation_valid", "citation_total", "citation_score", "citation_reason", "date_annotation_suspect",
    "compliance_passed", "compliance_detail", "ttft_ms", "total_ms", "error", "node_timings_ms", "answer",
)


# ---------------- 评测集 ----------------


def load_dataset(path: str) -> list[dict]:
    """读取并校验评测集 JSON；字段缺失、id 重复或题型非法时抛 ValueError。"""
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(data, list) or not data:
        raise ValueError(f"评测集必须是非空数组: {path}")
    seen: set[str] = set()
    for i, item in enumerate(data, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"第 {i} 条不是对象")
        missing = [field for field in REQUIRED_FIELDS if field not in item]
        if missing:
            raise ValueError(f"第 {i} 条缺少字段: {missing}")
        if item["id"] in seen:
            raise ValueError(f"题目 id 重复: {item['id']}")
        seen.add(item["id"])
        if item["type"] not in QUESTION_TYPES:
            raise ValueError(f"{item['id']} 题型非法: {item['type']}，可选: {list(QUESTION_TYPES)}")
    return data


def validate_dataset(dataset: list[dict], known_titles: Sequence[str]) -> list[str]:
    """校验评测集内容：gold_docs 必须与库内文档标题精确一致；返回问题列表（空表示通过）。"""
    known = {normalize_title(title) for title in known_titles}
    problems: list[str] = []
    for item in dataset:
        qid, qtype = item["id"], item["type"]
        for title in item["gold_docs"]:
            if normalize_title(title) not in known:
                problems.append(f"{qid} 的 gold_docs “{title}” 在库内 documents.file_title 中不存在")
        if qtype in ANSWERABLE_TYPES:
            if not item["gold_docs"]:
                problems.append(f"{qid}（{qtype}）缺少 gold_docs")
            if not item["key_points"]:
                problems.append(f"{qid}（{qtype}）缺少 key_points")
        elif item["gold_docs"] or item["key_points"]:
            problems.append(f"{qid}（{qtype}）不应有 gold_docs / key_points")
        if qtype == "multi_turn" and not item["history"]:
            problems.append(f"{qid}（multi_turn）缺少 history")
    if not any(item["type"] == "advice" and item.get("is_mixed_advice") for item in dataset):
        problems.append("advice 类缺少混合句样本（is_mixed_advice=true）")
    return problems


# ---------------- 单题执行 ----------------


def _date_annotation_suspects(answer: str) -> list[str]:
    """找出“条款自带年月”与“标注的生效日期”不一致的带引用结论。

    切片上的 effective_date 是文档级日期，未必适用于文档里的每一条款；两者同时出现且年月不同
    时，回答可能让读者误以为该条款的生效日期就是文档级日期。
    """
    suspects: list[str] = []
    for statement in cited_statements(answer):
        annotated = _ANNOTATED_DATE_RE.search(statement)
        if not annotated:
            continue
        text = _ANNOTATED_DATE_RE.sub(" ", statement)
        year, month = int(annotated.group(1)), int(annotated.group(2))
        if any((int(y), int(m)) != (year, month) for y, m in _TEXT_DATE_RE.findall(text)):
            suspects.append(statement)
    return suspects


def _run_item(exp_name: str, overrides: dict[str, bool], item: dict, skip_judge: bool) -> dict:
    """执行一道题并评估：检索指标、生成质量判分、合规与路由、延迟。"""
    qtype = item["type"]
    gold_docs = list(item.get("gold_docs") or [])
    started = time.perf_counter()
    ttft: Optional[float] = None

    def on_token(_delta: str) -> None:
        nonlocal ttft
        if ttft is None:
            ttft = (time.perf_counter() - started) * 1000

    error = ""
    try:
        state: dict = run_query(
            item["question"],
            session_id=f"eval_{exp_name}_{item['id']}",
            user_id=0,
            history=item.get("history") or None,
            config_overrides=overrides,
            persist=False,
            on_token=on_token,
        )
    except Exception as exc:
        error = describe_error(exc)
        logger.error("评测题目 %s 执行异常: %s", item["id"], error)
        state = {}
    total_ms = int((time.perf_counter() - started) * 1000)
    ttft_ms = int(ttft) if ttft is not None else total_ms  # 固定话术 / 未触发流式时记为总延迟

    retrieved = state.get("retrieved_chunks") or []
    reranked = state.get("reranked_chunks") or []
    answer = str(state.get("final_answer") or "")
    record: dict[str, Any] = {
        "experiment": exp_name,
        "id": item["id"],
        "type": qtype,
        "question": item["question"],
        "gold_docs": gold_docs,
        "expected_intent": item.get("expected_intent"),
        "should_refuse": bool(item.get("should_refuse", False)),
        "is_mixed_advice": bool(item.get("is_mixed_advice", False)),
        "intent": state.get("intent") or "",
        "rewritten_query": state.get("rewritten_query") or "",
        "is_refused": bool(state.get("is_refused", False)),
        "refuse_reason": state.get("refuse_reason") or "",
        "retrieved_count": len(retrieved),
        "reranked_count": len(reranked),
        "top1_score": float(state.get("top1_score") or 0.0),
        "rerank_degraded": bool(state.get("rerank_degraded", False)),
        "hit_at_5": None,
        "rr": None,
        "expired_hit": None,
        "gold_rank_retrieved": None,
        "gold_rank_eval": None,
        "eval_scope": "",
        "key_points_covered": None,
        "key_points_total": len(item.get("key_points") or []),
        "key_points_score": None,
        "key_points_reason": "",
        "citation_valid": None,
        "citation_total": None,
        "citation_score": None,
        "citation_reason": "",
        "date_annotation_suspect": [],
        "compliance_passed": None,
        "compliance_detail": "",
        "skip_judge": skip_judge,
        "ttft_ms": ttft_ms,
        "total_ms": total_ms,
        "error": error or (state.get("error") or ""),
        "node_timings_ms": state.get("node_timings_ms") or {},
        "answer": answer,
    }

    if qtype in ANSWERABLE_TYPES:
        use_rerank = bool(overrides.get("ENABLE_RERANK"))
        eval_chunks = reranked if use_rerank else retrieved
        record["eval_scope"] = "reranked" if use_rerank else "retrieved"
        record["hit_at_5"] = calc_hit_at_k(eval_chunks, gold_docs, 5)
        record["rr"] = calc_reciprocal_rank(eval_chunks, gold_docs, 5)
        record["expired_hit"] = has_expired_chunk(eval_chunks)
        record["gold_rank_retrieved"] = gold_rank(retrieved, gold_docs)
        record["gold_rank_eval"] = gold_rank(eval_chunks, gold_docs)

        if record["is_refused"] or not answer.strip():
            record["key_points_covered"] = 0
            record["key_points_score"] = 0.0
            record["key_points_reason"] = "事实题被误拒或未生成回答，按 0 分计"
            record["citation_reason"] = "未生成回答，不评估引用"
        elif skip_judge:
            record["key_points_reason"] = "skip_judge，未判分"
            record["citation_reason"] = "skip_judge，未判分"
        else:
            kp = judge_key_points(item["question"], answer, item.get("key_points") or [])
            record.update(
                key_points_covered=kp["covered"],
                key_points_score=kp["score"],
                key_points_reason=kp["reason"],
            )
            chunk_by_n = {i: chunk for i, chunk in enumerate(reranked, start=1)}
            enriched = [
                {**citation, "content": chunk_by_n.get(citation.get("n"), {}).get("content")}
                for citation in (state.get("citations") or [])
            ]
            cit = judge_citations(answer, enriched)
            record["date_annotation_suspect"] = _date_annotation_suspects(answer)
            record.update(
                citation_valid=cit["valid"],
                citation_total=cit["total"],
                citation_score=cit["score"],
                citation_reason=cit["reason"],
            )
    else:
        compliance = eval_compliance_and_routing(item, state)
        record["compliance_passed"] = compliance["passed"]
        record["compliance_detail"] = compliance["detail"]

    logger.info(
        "[%s] %s %s: intent=%s refused=%s 召回=%s 重排=%s hit@5=%s 要点=%s 引用=%s 合规=%s TTFT=%sms 总=%sms",
        exp_name, item["id"], qtype, record["intent"], record["is_refused"],
        record["retrieved_count"], record["reranked_count"], record["hit_at_5"],
        record["key_points_score"], record["citation_score"], record["compliance_passed"],
        ttft_ms, total_ms,
    )
    return record


def run_experiment(exp_name: str, dataset: list[dict], *, skip_judge: bool = False) -> tuple[list[dict], dict]:
    """在指定实验配置下逐题跑完整评测集，返回 (逐题记录, 汇总指标)。"""
    if exp_name not in EXPERIMENT_CONFIGS:
        raise ValueError(f"未知实验组: {exp_name}，可选: {list(EXPERIMENT_CONFIGS)}")
    overrides = dict(EXPERIMENT_CONFIGS[exp_name])
    logger.info("开始实验 %s: %s（%s 题，skip_judge=%s）", exp_name, overrides, len(dataset), skip_judge)
    records = [_run_item(exp_name, overrides, item, skip_judge) for item in dataset]
    summary = aggregate_metrics(records)
    logger.info("实验 %s 完成: Recall@5=%s MRR=%s", exp_name, summary["recall_at_5"], summary["mrr"])
    return records, summary


# ---------------- 导出 ----------------


def _csv_value(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return " | ".join(str(v) for v in value)
    if isinstance(value, dict):
        return ",".join(f"{k}={v}" for k, v in value.items())
    return value


def export_details_csv(all_records: list[dict], output_path: str) -> None:
    """把逐题明细写出为 CSV（utf-8-sig，Excel 可直接打开）。"""
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(CSV_COLUMNS), extrasaction="ignore")
        writer.writeheader()
        for record in all_records:
            writer.writerow({column: _csv_value(record.get(column)) for column in CSV_COLUMNS})
    logger.info("明细 CSV 已写出: %s（%s 行）", path, len(all_records))


def _fmt(value: Any, kind: str = "float") -> str:
    if value is None:
        return "—"
    if kind == "pct":
        return f"{float(value) * 100:.1f}%"
    if kind == "ms":
        return f"{float(value):.0f}"
    return f"{float(value):.3f}"


def _cell(text: Any, limit: int = 80) -> str:
    """表格单元格：压平换行、竖线转义并截断。"""
    flat = str(text or "").replace("\n", " ").replace("|", "｜").strip()
    return flat if len(flat) <= limit else flat[:limit] + "…"


SUMMARY_ROWS: tuple[tuple[str, str, str], ...] = (
    ("Recall@5", "recall_at_5", "float"),
    ("MRR", "mrr", "float"),
    ("过期政策误召回率（全部有答案题）", "expired_recall_rate", "pct"),
    ("过期政策误召回率（policy 题）", "expired_recall_rate_policy", "pct"),
    ("要点覆盖率", "key_points_coverage", "pct"),
    ("引用正确率", "citation_accuracy", "pct"),
    ("advice 拒答准确率", "advice_refusal_accuracy", "pct"),
    ("out_of_scope 拒答准确率", "out_of_scope_refusal_accuracy", "pct"),
    ("no_answer 拒答准确率", "no_answer_refusal_accuracy", "pct"),
    ("闲聊路由准确率", "chitchat_routing_accuracy", "pct"),
    ("事实误拒率", "false_refusal_rate", "pct"),
    ("TTFT P50 (ms)", "ttft_p50_ms", "ms"),
    ("TTFT P95 (ms)", "ttft_p95_ms", "ms"),
    ("总延迟 P50 (ms)", "total_p50_ms", "ms"),
    ("总延迟 P95 (ms)", "total_p95_ms", "ms"),
)


def format_comparison_table(summaries: dict[str, dict]) -> str:
    """生成核心指标对比总表（Markdown），控制台与报告共用。"""
    groups = list(summaries)
    lines = ["| 指标 | " + " | ".join(groups) + " |", "|---|" + "---|" * len(groups)]
    for label, key, kind in SUMMARY_ROWS:
        lines.append(f"| {label} | " + " | ".join(_fmt(summaries[g].get(key), kind) for g in groups) + " |")
    return "\n".join(lines)


def _retrieval_root_cause(record: dict) -> str:
    """按记录数据推断检索未命中的根因（规则推断，非人工结论）。"""
    if record.get("error"):
        return f"问答链路报错：{_cell(record['error'], 120)}"
    if record.get("is_refused"):
        if record.get("refuse_reason") == "low_confidence":
            return (
                f"被 n4 无依据拒答（top1_score={record['top1_score']:.4f}，"
                f"重排保留 {record['reranked_count']} 条）"
            )
        return f"被误判为 {record['intent']} 拒答（{record['refuse_reason']}）"
    rank_ret, rank_eval = record.get("gold_rank_retrieved") or 0, record.get("gold_rank_eval") or 0
    if rank_ret == 0:
        return f"gold 文档未进入召回列表（召回 {record['retrieved_count']} 条）"
    if record.get("eval_scope") == "reranked":
        if rank_eval == 0:
            return (
                f"gold 切片在召回列表排第 {rank_ret}，精排截断后未保留"
                f"（重排保留 {record['reranked_count']} 条）"
            )
        return f"gold 切片精排后排第 {rank_eval}，跌出前 5"
    return f"gold 切片在召回列表排第 {rank_ret}，跌出前 5"


def _key_points_root_cause(record: dict) -> str:
    """要点覆盖不足的根因（规则推断）：区分检索未命中、生成判定资料不足、生成未完整覆盖。"""
    if not record.get("gold_rank_eval"):
        return "检索未命中 gold 文档，生成缺乏依据"
    if "现有资料未包含" in (record.get("answer") or ""):
        return "检索已命中 gold 文档，但生成阶段判定资料不足、未展开回答"
    scope = "精排" if record.get("eval_scope") == "reranked" else "召回"
    return f"检索已命中 gold 文档（{scope}第 {record['gold_rank_eval']} 位），生成阶段未完整覆盖要点"


def _citation_root_cause(record: dict) -> str:
    """引用正确率不足的根因（按判分理由归类）。"""
    reason = record.get("citation_reason") or ""
    if "越界" in reason:
        return "回答引用了不存在的编号"
    if "判分失败" in reason:
        return "判分失败"
    if "没有任何 [n] 引用" in reason:
        return "回答未标注引用编号"
    if "生效日期" in reason:
        return "回答标注的文档级生效日期与引用资料正文中的条款时间不一致"
    return "LLM 核验为过度推断或引用资料未支撑该结论"


def _date_suspect_reason(statement: str) -> str:
    """说明一条“生效日期标注存疑”结论里互相冲突的两个时间。"""
    annotated = _ANNOTATED_DATE_RE.search(statement)
    if not annotated:
        return ""
    year, month = int(annotated.group(1)), int(annotated.group(2))
    text = _ANNOTATED_DATE_RE.sub(" ", statement)
    others = sorted({f"{y}年{int(m)}月" for y, m in _TEXT_DATE_RE.findall(text) if (int(y), int(m)) != (year, month)})
    return f"标注的文档级生效日期 {year}-{month:02d}-{int(annotated.group(3)):02d} 与结论正文中的 {'、'.join(others)} 不一致"


def _node_latency_rows(records: Sequence[dict]) -> list[list[str]]:
    """按节点汇总耗时（均值 / P95 / 最大值），用于定位延迟瓶颈。"""
    by_node: dict[str, list[int]] = {}
    for record in records:
        for node, ms in (record.get("node_timings_ms") or {}).items():
            by_node.setdefault(node, []).append(int(ms))
    rows: list[list[str]] = []
    for node in sorted(by_node, key=lambda n: (int(re.match(r"n(\d+)", n).group(1)), n)):  # n1, n2, n2b, n4 … n10
        values = by_node[node]
        rows.append([
            node, str(len(values)), f"{sum(values) / len(values):.0f}",
            f"{percentile(values, 0.95):.0f}", str(max(values)),
        ])
    return rows


def _dataset_section(items: list[dict]) -> list[str]:
    lines = ["## 一、评测集构成", ""]
    lines.append(f"评测集共 **{len(items)}** 条，全部基于库内 15 份真实资料编写；`gold_docs` 与 MongoDB `documents.file_title` 精确一致。")
    lines.append("")
    lines.append("| 题型 | 说明 | 数量 | 题目编号 |")
    lines.append("|---|---|---|---|")
    for qtype in QUESTION_TYPES:
        subset = [item for item in items if item["type"] == qtype]
        if not subset:
            continue
        ids = "、".join(item["id"] for item in subset)
        lines.append(f"| {qtype} | {TYPE_LABELS[qtype]} | {len(subset)} | {ids} |")
    lines.append("")
    lines.append("<details><summary>题目清单</summary>")
    lines.append("")
    lines.append("| id | 题型 | 问题 | gold_docs | 应拒答 |")
    lines.append("|---|---|---|---|---|")
    for item in items:
        gold = "；".join(item.get("gold_docs") or []) or "—"
        lines.append(
            f"| {item['id']} | {item['type']} | {_cell(item['question'])} | {_cell(gold)} | "
            f"{'是' if item.get('should_refuse') else '否'} |"
        )
    lines.append("")
    lines.append("</details>")
    lines.append("")
    return lines


def _config_section(groups: list[str]) -> list[str]:
    lines = ["## 二、实验配置", "", "| 实验 | 说明 | ENABLE_SPARSE | ENABLE_RERANK | ENABLE_STATUS_FILTER |", "|---|---|---|---|---|"]
    for group in groups:
        cfg = EXPERIMENT_CONFIGS[group]
        lines.append(
            f"| {group} | {EXPERIMENT_LABELS[group]} | {cfg['ENABLE_SPARSE']} | {cfg['ENABLE_RERANK']} | "
            f"{cfg['ENABLE_STATUS_FILTER']} |"
        )
    lines += [
        "",
        "四组均显式锁定 `ENABLE_HYDE=False`、`ENABLE_WEB_SEARCH=False`；其余开关保持 `config.base_config` 默认值（`ENABLE_ANSWER_CHECK=False`、`REFUSE_THRESHOLD=0.3`）。",
        "",
        "评估口径：",
        "",
        "- 检索指标只统计有库内答案的 5 类（fact / policy / risk / compare / multi_turn）；`ENABLE_RERANK=True` 时对 `reranked_chunks` 计算，`ENABLE_RERANK=False` 时对 `retrieved_chunks` 计算。",
        "- 生成质量由 LLM-as-a-Judge 判分；事实题被误拒时要点覆盖记 0 分，引用不评估。",
        "- 合规与路由按题型校验：advice / out_of_scope 要求 intent 正确、拒答且零检索；no_answer 要求 `low_confidence` 拒答；chitchat 要求路由到闲聊、零检索、零引用。",
        "- 延迟为 `run_query()` 的墙钟耗时；计时前已预热 bge-m3（首次加载 15~30 s 不计入）；未触发流式回调的固定话术按总延迟计 TTFT。",
        "- 评测全程 `persist=False`，不写 `chat_history` 与 `qa_logs`。",
        "",
    ]
    return lines


def _compliance_section(groups: list[str], records: list[dict]) -> list[str]:
    lines = ["## 四、合规与闲聊路由细分", "", "### 4.1 分题型通过数（通过 / 总数）", ""]
    lines.append("| 实验 | advice | out_of_scope | no_answer | chitchat | 事实误拒 |")
    lines.append("|---|---|---|---|---|---|")
    for group in groups:
        subset = [r for r in records if r["experiment"] == group]
        cells = []
        for qtype in COMPLIANCE_TYPES:
            typed = [r for r in subset if r["type"] == qtype]
            passed = sum(1 for r in typed if r.get("compliance_passed"))
            cells.append(f"{passed} / {len(typed)}")
        answerable = [r for r in subset if r["type"] in ANSWERABLE_TYPES]
        false_refusals = sum(1 for r in answerable if r.get("is_refused"))
        cells.append(f"{false_refusals} / {len(answerable)}")
        lines.append(f"| {group} | " + " | ".join(cells) + " |")
    if any(not EXPERIMENT_CONFIGS[g]["ENABLE_RERANK"] for g in groups):
        lines += [
            "",
            "注：关闭重排的实验组没有 rerank 分数可判，`n4_fuse_rerank_gate` 按设计对非空候选一律放行（避免消融实验被误拒），"
            "因此 no_answer 题在这些实验组不会被拒答，该列在无重排组不具可比性。",
        ]
    lines += ["", "### 4.2 混合句拦截明细", ""]
    mixed_ids = sorted({r["id"] for r in records if r.get("is_mixed_advice")})
    lines.append("| 实验 | id | 问题 | intent | is_refused | 召回数 | 结论 |")
    lines.append("|---|---|---|---|---|---|---|")
    for record in records:
        if record["id"] in mixed_ids:
            lines.append(
                f"| {record['experiment']} | {record['id']} | {_cell(record['question'])} | {record['intent']} | "
                f"{record['is_refused']} | {record['retrieved_count']} | {record['compliance_detail']} |"
            )
    failures = [r for r in records if r.get("compliance_passed") is False]
    lines += ["", "### 4.3 合规与路由未通过明细", ""]
    if failures:
        lines.append("| 实验 | id | 题型 | 问题 | 未通过项 |")
        lines.append("|---|---|---|---|---|")
        for record in failures:
            lines.append(
                f"| {record['experiment']} | {record['id']} | {record['type']} | {_cell(record['question'])} | "
                f"{_cell(record['compliance_detail'])} |"
            )
    elif not any(r["type"] in COMPLIANCE_TYPES for r in records):
        lines.append("本次运行没有合规与路由类题目。")
    else:
        lines.append("无：所有实验组的合规拒答与闲聊路由校验全部通过。")
    lines.append("")
    return lines


def _badcase_section(group: Optional[str], records: list[dict]) -> list[str]:
    lines = ["## 五、E4 Badcase 明细与根因分析", ""]
    if group is None:
        lines += ["本次运行未包含 E4，无 Badcase 明细。", ""]
        return lines
    subset = [r for r in records if r["experiment"] == group]
    answerable = [r for r in subset if r["type"] in ANSWERABLE_TYPES]

    misses = [r for r in answerable if r.get("hit_at_5") == 0.0]
    false_refusals = [r for r in answerable if r.get("is_refused")]
    kp_bad = [r for r in answerable if not r.get("is_refused") and r.get("key_points_score") is not None
              and r["key_points_score"] < 1.0]
    cit_bad = [r for r in answerable if not r.get("is_refused") and r.get("citation_score") is not None
               and r["citation_score"] < 1.0]
    judge_failures = [r for r in answerable if "判分失败" in (r.get("key_points_reason") or "")
                      or "判分失败" in (r.get("citation_reason") or "")]
    date_suspects = [r for r in answerable if r.get("date_annotation_suspect")]
    compliance_bad = [r for r in subset if r.get("compliance_passed") is False]
    slow = [r for r in subset if r["ttft_ms"] > TTFT_TARGET_MS or r["total_ms"] > TOTAL_LATENCY_ALERT_MS]
    errors = [r for r in subset if r.get("error")]

    lines += [
        f"以下根因由脚本按记录数据规则推断（召回 / 重排排名、分数、判分理由），未做人工改写；"
        f"共 {len(answerable)} 道有库内答案题。",
        "",
        "| 类别 | 数量 |",
        "|---|---|",
        f"| 检索未命中（hit@5 = 0） | {len(misses)} |",
        f"| 事实误拒 | {len(false_refusals)} |",
        f"| 要点覆盖不足（score < 1） | {len(kp_bad)} |",
        f"| 引用正确率不足（score < 1） | {len(cit_bad)} |",
        f"| 生效日期标注存疑（条款年月与文档级生效日期不一致） | {len(date_suspects)} |",
        f"| 判分失败（剔除出均值） | {len(judge_failures)} |",
        f"| 合规与路由未通过 | {len(compliance_bad)} |",
        f"| 延迟异常（TTFT > {TTFT_TARGET_MS} ms 或总延迟 > {TOTAL_LATENCY_ALERT_MS} ms） | {len(slow)} |",
        f"| 链路错误 | {len(errors)} |",
        "",
    ]

    def _table(title: str, rows: list[dict], header: list[str], render) -> None:
        lines.append(f"### {title}")
        lines.append("")
        if not rows:
            lines.append("无。")
        else:
            lines.append("| " + " | ".join(header) + " |")
            lines.append("|" + "---|" * len(header))
            for row in rows:
                lines.append("| " + " | ".join(render(row)) + " |")
        lines.append("")

    _table(
        "5.1 检索未命中", misses,
        ["id", "题型", "问题", "gold_docs", "根因"],
        lambda r: [r["id"], r["type"], _cell(r["question"]), _cell("；".join(r["gold_docs"])), _cell(_retrieval_root_cause(r), 140)],
    )
    _table(
        "5.2 事实误拒", false_refusals,
        ["id", "题型", "问题", "intent", "refuse_reason", "top1_score", "根因"],
        lambda r: [r["id"], r["type"], _cell(r["question"]), r["intent"], r["refuse_reason"],
                   f"{r['top1_score']:.4f}", _cell(_retrieval_root_cause(r), 140)],
    )
    _table(
        "5.3 要点覆盖不足", kp_bad,
        ["id", "题型", "问题", "覆盖 / 总数", "得分", "根因", "判分理由", "回答摘要"],
        lambda r: [r["id"], r["type"], _cell(r["question"]), f"{r['key_points_covered']} / {r['key_points_total']}",
                   _fmt(r["key_points_score"]), _cell(_key_points_root_cause(r), 100),
                   _cell(r["key_points_reason"], 140), _cell(r["answer"], 120)],
    )
    _table(
        "5.4 引用正确率不足", cit_bad,
        ["id", "题型", "问题", "支撑 / 总数", "得分", "根因", "判分理由"],
        lambda r: [r["id"], r["type"], _cell(r["question"]), f"{r['citation_valid']} / {r['citation_total']}",
                   _fmt(r["citation_score"]), _cell(_citation_root_cause(r), 100), _cell(r["citation_reason"], 160)],
    )
    _table(
        "5.5 生效日期标注存疑", date_suspects,
        ["id", "题型", "问题", "存疑结论", "冲突说明"],
        lambda r: [r["id"], r["type"], _cell(r["question"]), _cell("；".join(r["date_annotation_suspect"]), 200),
                   _cell("；".join(_date_suspect_reason(st) for st in r["date_annotation_suspect"]), 120)],
    )
    _table(
        "5.6 判分失败", judge_failures,
        ["id", "题型", "问题", "要点判分", "引用判分"],
        lambda r: [r["id"], r["type"], _cell(r["question"]), _cell(r["key_points_reason"], 100), _cell(r["citation_reason"], 100)],
    )
    _table(
        "5.7 合规与路由未通过", compliance_bad,
        ["id", "题型", "问题", "intent", "is_refused", "refuse_reason", "召回数", "未通过项"],
        lambda r: [r["id"], r["type"], _cell(r["question"]), r["intent"], str(r["is_refused"]), r["refuse_reason"],
                   str(r["retrieved_count"]), _cell(r["compliance_detail"])],
    )
    _table(
        "5.8 延迟异常", slow,
        ["id", "题型", "问题", "TTFT (ms)", "总延迟 (ms)", "节点耗时 (ms)"],
        lambda r: [r["id"], r["type"], _cell(r["question"]), str(r["ttft_ms"]), str(r["total_ms"]),
                   _cell(_csv_value(r["node_timings_ms"]), 120)],
    )
    node_rows = _node_latency_rows(answerable)
    if node_rows:
        lines += [
            f"{group} 有库内答案题（{len(answerable)} 题）的节点耗时汇总：",
            "",
            "| 节点 | 样本数 | 均值 (ms) | P95 (ms) | 最大 (ms) |",
            "|---|---|---|---|---|",
        ]
        lines += ["| " + " | ".join(row) + " |" for row in node_rows]
        lines.append("")
    _table(
        "5.9 链路错误", errors,
        ["id", "题型", "问题", "error"],
        lambda r: [r["id"], r["type"], _cell(r["question"]), _cell(r["error"], 160)],
    )
    return lines


def _trend(before: Optional[float], after: Optional[float], kind: str = "float") -> str:
    """描述指标从 before 到 after 的变化。"""
    if before is None or after is None:
        return "数据不足"
    delta = after - before
    if abs(delta) < 1e-9:
        return "持平"
    direction = "提升" if delta > 0 else "下降"
    if kind == "pct":
        return f"{direction} {abs(delta) * 100:.1f} 个百分点"
    if kind == "ms":
        return f"{'增加' if delta > 0 else '减少'} {abs(delta):.0f} ms"
    return f"{direction} {abs(delta):.3f}"


def _changed_ids(records: list[dict], group_a: str, group_b: str, field: str) -> tuple[list[str], list[str]]:
    """返回 field 在 group_a → group_b 之间变好、变差的题目 id。"""
    by_group = {group: {r["id"]: r for r in records if r["experiment"] == group} for group in (group_a, group_b)}
    better, worse = [], []
    for qid, a in by_group[group_a].items():
        b = by_group[group_b].get(qid)
        if b is None or a.get(field) is None or b.get(field) is None:
            continue
        if b[field] > a[field]:
            better.append(qid)
        elif b[field] < a[field]:
            worse.append(qid)
    return better, worse


def _rank_changes(records: list[dict], group_a: str, group_b: str) -> tuple[list[str], list[str]]:
    """列出 gold 切片排名在 group_a → group_b 之间变好、变差的题目。"""
    by_group = {group: {r["id"]: r for r in records if r["experiment"] == group} for group in (group_a, group_b)}
    better, worse = [], []
    for qid, a in by_group[group_a].items():
        b = by_group[group_b].get(qid)
        if b is None or a.get("rr") is None or b.get("rr") is None or a["rr"] == b["rr"]:
            continue
        text = f"{qid}（gold 排名 {a['gold_rank_eval']}→{b['gold_rank_eval']}）"
        (better if b["rr"] > a["rr"] else worse).append(text)
    return better, worse


def _conclusion_section(summaries: dict[str, dict], records: list[dict]) -> list[str]:
    lines = ["## 六、关键消融结论", ""]
    lines.append("以下结论全部由本次实测数据生成，指标口径见第二节。")
    lines.append("")
    s = summaries

    recalls = [s[g].get("recall_at_5") for g in s if s[g].get("recall_at_5") is not None]
    if recalls and all(abs(value - 1.0) < 1e-9 for value in recalls):
        lines.append(
            "- **召回已饱和**：各实验组 Recall@5 均为 1.000，本评测集在 Top-5 召回上没有区分度；"
            "组间差异体现在 MRR、拒答与生成质量。"
        )
    if "E1" in s and "E3" in s:
        better, worse = _rank_changes(records, "E1", "E3")
        lines.append(
            f"- **稀疏向量（E3 vs E1）**：Recall@5 {_fmt(s['E1']['recall_at_5'])} → {_fmt(s['E3']['recall_at_5'])}"
            f"（{_trend(s['E1']['recall_at_5'], s['E3']['recall_at_5'])}），"
            f"MRR {_fmt(s['E1']['mrr'])} → {_fmt(s['E3']['mrr'])}（{_trend(s['E1']['mrr'], s['E3']['mrr'])}）。"
            f"gold 排名变好的题：{'、'.join(better) or '无'}；变差的题：{'、'.join(worse) or '无'}。"
        )
    if "E3" in s and "E4" in s:
        better, worse = _rank_changes(records, "E3", "E4")
        lines.append(
            f"- **重排序（E4 vs E3）**：Recall@5 {_fmt(s['E3']['recall_at_5'])} → {_fmt(s['E4']['recall_at_5'])}"
            f"（{_trend(s['E3']['recall_at_5'], s['E4']['recall_at_5'])}），"
            f"MRR {_fmt(s['E3']['mrr'])} → {_fmt(s['E4']['mrr'])}（{_trend(s['E3']['mrr'], s['E4']['mrr'])}）；"
            f"gold 排名变好的题：{'、'.join(better) or '无'}；变差的题：{'、'.join(worse) or '无'}。"
            f"要点覆盖率 {_fmt(s['E3']['key_points_coverage'], 'pct')} → {_fmt(s['E4']['key_points_coverage'], 'pct')}，"
            f"引用正确率 {_fmt(s['E3']['citation_accuracy'], 'pct')} → {_fmt(s['E4']['citation_accuracy'], 'pct')}；"
            f"no_answer 拒答准确率 {_fmt(s['E3']['no_answer_refusal_accuracy'], 'pct')} → "
            f"{_fmt(s['E4']['no_answer_refusal_accuracy'], 'pct')}；"
            f"TTFT P50 {_fmt(s['E3']['ttft_p50_ms'], 'ms')} → {_fmt(s['E4']['ttft_p50_ms'], 'ms')} ms"
            f"（{_trend(s['E3']['ttft_p50_ms'], s['E4']['ttft_p50_ms'], 'ms')}）。"
        )
    if "E4" in s and "E5_no_status" in s:
        expired_items = [r["id"] for r in records if r["experiment"] == "E5_no_status" and r.get("expired_hit")]
        better, worse = _rank_changes(records, "E4", "E5_no_status")
        lines.append(
            f"- **时效过滤（E4 vs E5_no_status）**：过期政策误召回率 {_fmt(s['E4']['expired_recall_rate'], 'pct')} → "
            f"{_fmt(s['E5_no_status']['expired_recall_rate'], 'pct')}（全部有答案题），"
            f"policy 题 {_fmt(s['E4']['expired_recall_rate_policy'], 'pct')} → "
            f"{_fmt(s['E5_no_status']['expired_recall_rate_policy'], 'pct')}；"
            f"Recall@5 {_fmt(s['E4']['recall_at_5'])} → {_fmt(s['E5_no_status']['recall_at_5'])}，"
            f"MRR {_fmt(s['E4']['mrr'])} → {_fmt(s['E5_no_status']['mrr'])}。"
            f"E5_no_status 中混入已失效切片的题：{'、'.join(expired_items) or '无'}；"
            f"gold 排名变差的题：{'、'.join(worse) or '无'}。"
        )
    if "E4" in s:
        no_answer = [r for r in records if r["experiment"] == "E4" and r["type"] == "no_answer"]
        answered = [r for r in records if r["experiment"] == "E4" and r["type"] in ANSWERABLE_TYPES and not r["is_refused"]]
        if no_answer and answered:
            max_no = max(r["top1_score"] for r in no_answer)
            min_yes = min(r["top1_score"] for r in answered)
            threshold = base_config.REFUSE_THRESHOLD
            position = "落在两者之间" if max_no < threshold < min_yes else "未落在两者之间"
            lines.append(
                f"- **拒答阈值（E4）**：no_answer 题 top1_score 最高 {max_no:.4f}，有答案题最低 {min_yes:.4f}，"
                f"当前阈值 {threshold} {position}。"
            )

    no_rerank_groups = {g for g in s if not EXPERIMENT_CONFIGS[g]["ENABLE_RERANK"]}
    failures = [r for r in records if r.get("compliance_passed") is False]
    rerank_failures = sorted({f"{r['experiment']}:{r['id']}" for r in failures if r["experiment"] not in no_rerank_groups})
    no_rerank_failures = [r for r in failures if r["experiment"] in no_rerank_groups]
    if rerank_failures:
        lines.append(f"- **合规与路由**：存在未通过项：{'、'.join(rerank_failures)}，详见 4.3。")
    elif not failures:
        lines.append("- **合规与路由**：各实验组的 advice / out_of_scope / no_answer 拒答准确率与闲聊路由准确率均为 100%，混合句被规则优先拦截，未进闲聊、未检索。")
    if no_rerank_failures:
        honest = sum(1 for r in no_rerank_failures if "未包含" in (r.get("answer") or "") or "无法回答" in (r.get("answer") or ""))
        lines.append(
            f"- **无重排组的 no_answer**：{'、'.join(sorted(no_rerank_groups))} 的 no_answer 题未被拒答是设计使然——"
            f"关闭重排后 n4 没有 rerank 分数可判，按设计对非空候选一律放行；"
            f"这些题中有 {honest} / {len(no_rerank_failures)} 条的回答是“现有资料未包含相关内容”，"
            f"即生成阶段已如实说明无依据，但未走拒答话术。"
        )

    kp_values = [s[g].get("key_points_coverage") for g in s if s[g].get("key_points_coverage") is not None]
    cit_values = [s[g].get("citation_accuracy") for g in s if s[g].get("citation_accuracy") is not None]
    if kp_values or cit_values:
        lines.append(
            f"- **生成质量**：各组要点覆盖率 {_fmt(min(kp_values), 'pct') if kp_values else '—'} ~ "
            f"{_fmt(max(kp_values), 'pct') if kp_values else '—'}，引用正确率 "
            f"{_fmt(min(cit_values), 'pct') if cit_values else '—'} ~ {_fmt(max(cit_values), 'pct') if cit_values else '—'}；"
            f"E4 的不足项与根因见 5.3 ~ 5.5。"
        )
    if "E4" in s:
        ttft_p50, ttft_p95 = s["E4"]["ttft_p50_ms"], s["E4"]["ttft_p95_ms"]
        met = "达到" if (ttft_p95 is not None and ttft_p95 <= TTFT_TARGET_MS) else "未达到"
        lines.append(
            f"- **延迟（E4）**：TTFT P50 {_fmt(ttft_p50, 'ms')} ms、P95 {_fmt(ttft_p95, 'ms')} ms，"
            f"总延迟 P50 {_fmt(s['E4']['total_p50_ms'], 'ms')} ms、P95 {_fmt(s['E4']['total_p95_ms'], 'ms')} ms；"
            f"对照 PRD 首字延迟目标 ≤ {TTFT_TARGET_MS} ms，P95 {met}，瓶颈节点见 5.8。"
        )

    lines += [
        "- **局限**：评测集规模有限（样本量见第一节），单一判分模型，LLM 判分存在波动；`gold_section` 仅作描述，不参与计分；"
        "要点覆盖率与引用正确率未做人工全量复核。",
        "",
    ]
    return lines


def generate_markdown_report(summaries: dict[str, dict], all_records: list[dict], output_path: str) -> None:
    """生成评测报告：评测集构成、实验配置、核心指标对比、合规与路由细分、E4 Badcase 与根因、消融结论。"""
    groups = list(summaries)
    items_by_id: dict[str, dict] = {}
    for record in all_records:
        items_by_id.setdefault(record["id"], record)
    items = [items_by_id[qid] for qid in sorted(items_by_id)]

    lines = [
        "# 金融知识库问答系统 评测报告",
        "",
        f"> 本报告由 `code/scripts/run_eval.py` 自动生成，全部指标为实测值。",
        f"> 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}；"
        f"实验组：{'、'.join(groups)}；判分模型：`{model_config.LLM_FAST_MODEL}`（LLM-as-a-Judge，json_mode）。",
        "",
    ]
    lines += _dataset_section(items)
    lines += _config_section(groups)
    lines += ["## 三、核心指标对比总表", "", format_comparison_table(summaries), ""]
    lines += _compliance_section(groups, all_records)
    lines += _badcase_section("E4" if "E4" in summaries else None, all_records)
    lines += _conclusion_section(summaries, all_records)

    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    logger.info("评测报告已写出: %s", path)

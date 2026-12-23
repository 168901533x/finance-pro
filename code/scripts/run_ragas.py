"""RAGAS 评测 CLI：用 RAGAS 五维标准指标评估 E4 完整版问答链路。

用法（在仓库根目录执行，无需设置 PYTHONPATH）：
    python code/scripts/run_ragas.py --limit 3     # 冒烟小测（只跑前 3 题）
    python code/scripts/run_ragas.py              # 全量有库内答案题目（5 类题型）

说明：
- 只评测评测集中 fact / policy / risk / compare / multi_turn 且 should_refuse=False 的题目，
  跳过拒答题（advice / out_of_scope / no_answer）与闲聊题（chitchat）。
- 问答链路固定为 E4 完整版（ENABLE_SPARSE=True, ENABLE_RERANK=True, ENABLE_STATUS_FILTER=True），
  全程以 persist=False 调用 run_query()，并在运行前后核对 MongoDB chat_history / qa_logs 文档数，
  一旦出现新增即判定污染失败。
- Judge LLM 默认使用 qwen4-max（可通过 --judge-model 指定，ChatOpenAI 包装后交给 ragas）；
  Judge Embeddings 使用项目本地 bge-m3 的轻量适配器（dense 1024 维），零额外 API 费用。
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
import warnings
from datetime import datetime
from pathlib import Path
from typing import Any

# 关闭 ragas 匿名遥测，避免额外网络请求
os.environ.setdefault("RAGAS_DO_NOT_TRACK", "true")

CODE_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = CODE_DIR.parent
sys.path.insert(0, str(CODE_DIR / "src"))

import pandas as pd  # noqa: E402

from config import model_config  # noqa: E402
from config.mongo_config import (  # noqa: E402
    CHAT_HISTORY_COLLECTION,
    MONGO_DB_NAME,
    MONGO_URL,
    QA_LOGS_COLLECTION,
)
from eval.metrics import ANSWERABLE_TYPES  # noqa: E402
from models import embedder  # noqa: E402
from query_processor.graph import run_query  # noqa: E402
from query_processor.nodes._common import describe_error  # noqa: E402
from tool.logger import get_logger  # noqa: E402

logger = get_logger(__name__)

DEFAULT_OUT_DIR = PROJECT_ROOT / "03-评测"
DEFAULT_DATASET = DEFAULT_OUT_DIR / "eval_dataset.json"
DEFAULT_JUDGE_MODEL = "qwen4-max"

E4_OVERRIDES: dict[str, bool] = {
    "ENABLE_SPARSE": True,
    "ENABLE_RERANK": True,
    "ENABLE_STATUS_FILTER": True,
    "ENABLE_HYDE": False,
    "ENABLE_WEB_SEARCH": False,
}

RAGAS_METRICS: tuple[str, ...] = (
    "faithfulness",
    "answer_relevancy",
    "answer_correctness",
    "context_precision",
    "context_recall",
)
TYPE_LABELS: dict[str, str] = {
    "fact": "常见业务 / 基础金融事实",
    "policy": "法规条款与生效日期",
    "risk": "风险揭示与本金安全",
    "compare": "跨产品 / 跨文档对比",
    "multi_turn": "多轮追问（n1 指代消解）",
}
LOW_SCORE_THRESHOLD = 0.7


def _mongo_counts() -> dict[str, int]:
    """统计 chat_history 与 qa_logs 的文档总数，用于评测前后比对。

    每次使用独立短连接并带重试，避免评测耗时较长时复用连接因空闲被服务端断开。
    """
    from pymongo import MongoClient

    if not MONGO_URL:
        raise RuntimeError("MONGO_URL 未配置，无法核对落库污染")
    last_exc: Exception | None = None
    for attempt in range(1, 4):
        client = None
        try:
            client = MongoClient(MONGO_URL, serverSelectionTimeoutMS=5000)
            db = client[MONGO_DB_NAME]
            return {
                name: db[name].count_documents({})
                for name in (CHAT_HISTORY_COLLECTION, QA_LOGS_COLLECTION)
            }
        except Exception as exc:
            last_exc = exc
            logger.warning("MongoDB 计数失败（第 %d 次）: %s", attempt, exc)
            time.sleep(attempt)
        finally:
            if client is not None:
                client.close()
    raise RuntimeError(f"MongoDB 计数失败: {last_exc}") from last_exc


def _load_answerable_items(dataset_path: str) -> list[dict]:
    """加载评测集并过滤出有库内答案的 5 类题目（跳过拒答与闲聊题）。"""
    import json

    with open(dataset_path, "r", encoding="utf-8") as f:
        dataset = json.load(f)
    items = [
        item
        for item in dataset
        if item.get("type") in ANSWERABLE_TYPES and not item.get("should_refuse", False)
    ]
    return items


def _build_embeddings():
    """本地 bge-m3 的 RAGAS Embeddings 适配器（仅返回 dense 1024 维向量）。"""
    from ragas import RunConfig
    from ragas.embeddings import BaseRagasEmbeddings

    class LocalBgeEmbeddings(BaseRagasEmbeddings):
        """把项目 models.embedder 适配为 ragas 的 Embeddings 接口。"""

        def __init__(self) -> None:
            super().__init__()
            self.run_config = RunConfig()

        def set_run_config(self, run_config) -> None:
            self.run_config = run_config

        def embed_query(self, text: str) -> list[float]:
            return embedder.encode_texts([text])["dense"][0]

        def embed_documents(self, texts: list[str]) -> list[list[float]]:
            if not texts:
                return []
            return embedder.encode_texts(list(texts))["dense"]

        async def aembed_query(self, text: str) -> list[float]:
            return await asyncio.to_thread(self.embed_query, text)

        async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
            return await asyncio.to_thread(self.embed_documents, texts)

    return LocalBgeEmbeddings()


def _format_context(chunk: dict[str, Any]) -> str:
    """构造传给 RAGAS 的单条上下文：与生成 Prompt 对齐，保留文件标题/章节/生效日期元信息头 + 正文。"""
    title = str(chunk.get("file_title") or "未知")
    section = str(chunk.get("section_path") or "").strip() or "未标注"
    effective_date = str(chunk.get("effective_date") or "").strip() or "未标注"
    doc_type = str(chunk.get("doc_type") or "other")
    body = str(chunk.get("content") or "").strip()
    return f"文件：{title}｜章节：{section}｜生效日期：{effective_date}｜类型：{doc_type}\n{body}"


def _collect_samples(items: list[dict]) -> list[dict]:
    """按 E4 配置逐题运行 run_query（persist=False），收集 RAGAS 评测所需字段。"""
    rows: list[dict] = []
    total = len(items)
    for idx, item in enumerate(items, start=1):
        qid = item["id"]
        question = item["question"]
        key_points = item.get("key_points") or []
        ground_truth = "；".join(str(p) for p in key_points)
        state: dict[str, Any] = {}
        error = ""
        try:
            state = run_query(
                question,
                session_id=f"ragas_E4_{qid}",
                user_id=0,
                history=item.get("history") or None,
                config_overrides=E4_OVERRIDES,
                persist=False,
            )
            error = str(state.get("error") or "")
        except Exception as exc:
            error = describe_error(exc)
            logger.error("RAGAS 评测题目 %s 执行异常: %s", qid, error)

        reranked = state.get("reranked_chunks") or []
        contexts = [_format_context(c) for c in reranked]
        # 评测正文忠实度时取 raw_answer，剥离系统规则自动追加的固定免责声明后缀，避免被 RAGAS 拆成无依据陈述误扣分
        raw_answer = str(state.get("raw_answer") or "").strip()
        final_answer = str(state.get("final_answer") or "").strip()
        answer = raw_answer or final_answer
        # 多轮追问题将 n1 指代消解后的 rewritten_query 传入 RAGAS，避免脱离历史语境导致相关性误判
        rewritten_query = str(state.get("rewritten_query") or "").strip()
        eval_question = rewritten_query if (item.get("history") and rewritten_query) else question
        if error:
            logger.warning("题目 %s 链路返回错误: %s", qid, error)

        rows.append(
            {
                "id": qid,
                "type": item["type"],
                "question": question,
                "eval_question": eval_question,
                "answer": answer,
                "contexts": contexts,
                "ground_truth": ground_truth,
                "is_refused": bool(state.get("is_refused", False)),
                "refuse_reason": str(state.get("refuse_reason") or ""),
                "top1_score": round(float(state.get("top1_score") or 0.0), 4),
                "rerank_degraded": bool(state.get("rerank_degraded", False)),
                "error": error,
            }
        )
        if rows[-1]["is_refused"]:
            logger.warning(
                "题目 %s 在 E4 下被拒答: reason=%s, top1=%.4f, degraded=%s",
                qid, rows[-1]["refuse_reason"], rows[-1]["top1_score"], rows[-1]["rerank_degraded"],
            )
        print(f"[{idx}/{total}] {qid}（{item['type']}）完成 | 上下文 {len(contexts)} 条 | 回答 {len(answer)} 字")
    return rows


def _build_dataset(rows: list[dict]):
    """按经典 4 字段（question / answer / contexts / ground_truth）构造 HuggingFace Dataset。"""
    from datasets import Dataset

    return Dataset.from_dict(
        {
            "question": [row["eval_question"] for row in rows],
            "answer": [row["answer"] for row in rows],
            "contexts": [row["contexts"] for row in rows],
            "ground_truth": [row["ground_truth"] for row in rows],
        }
    )


def _run_ragas(dataset, judge_llm, judge_embeddings):
    """调用 RAGAS 五大标准指标评测，返回带逐题分数的 pandas DataFrame。"""
    from ragas import RunConfig, evaluate
    from ragas.metrics import (
        AnswerCorrectness,
        ContextPrecision,
        ContextRecall,
        Faithfulness,
        ResponseRelevancy,
    )

    metrics = [
        Faithfulness(llm=judge_llm),
        ResponseRelevancy(llm=judge_llm, embeddings=judge_embeddings),
        AnswerCorrectness(llm=judge_llm, embeddings=judge_embeddings),
        ContextPrecision(llm=judge_llm),
        ContextRecall(llm=judge_llm),
    ]
    run_config = RunConfig(timeout=180, max_retries=3, max_workers=3)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        result = evaluate(
            dataset=dataset,
            metrics=metrics,
            llm=judge_llm,
            embeddings=judge_embeddings,
            run_config=run_config,
            raise_exceptions=False,
            show_progress=True,
        )
    return result.to_pandas()


def _safe_mean(series: pd.Series) -> float:
    valid = pd.to_numeric(series, errors="coerce")
    return float(valid.mean()) if valid.notna().any() else float("nan")


def _fmt_score(value: Any) -> str:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "N/A"
    if pd.isna(v):
        return "N/A"
    return f"{v:.4f}"


def _fmt_mean(value: float) -> str:
    return "N/A" if pd.isna(value) else f"{value:.4f}"


def _na_counts(df: pd.DataFrame) -> dict[str, int]:
    return {
        metric: int(pd.to_numeric(df[metric], errors="coerce").isna().sum())
        for metric in RAGAS_METRICS
    }


def _generate_report(
    df: pd.DataFrame,
    rows: list[dict],
    report_path: Path,
    mongo_before: dict[str, int],
    mongo_after: dict[str, int],
    limit: int,
    judge_model: str,
) -> None:
    """生成 RAGAS 评测 Markdown 报告。"""
    n = len(df)
    lines: list[str] = []
    lines.append("# RAGAS 评测报告（E4 完整版）")
    lines.append("")
    lines.append(
        f"> 本报告由 `code/scripts/run_ragas.py` 自动生成，全部指标为实测值。"
    )
    lines.append(
        f"> 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}；"
        f"被测题目：{n} 题（{'--limit ' + str(limit) if limit else '全量'}）；"
        f"Judge LLM：`{judge_model}`；Judge Embeddings：本地 `bge-m3`（dense 1024 维）。"
    )
    lines.append("")
    lines.append("## 一、评测配置与口径")
    lines.append("")
    lines.append("- 被测链路：E4 完整版（`ENABLE_SPARSE=True`、`ENABLE_RERANK=True`、`ENABLE_STATUS_FILTER=True`、`ENABLE_HYDE=False`、`ENABLE_WEB_SEARCH=False`），其余开关取 `config.base_config` 默认值。")
    lines.append(f"- 题目范围：`03-评测/eval_dataset.json` 中有库内答案的 5 类题型（fact / policy / risk / compare / multi_turn），共 {n} 题；拒答题与闲聊题不参与 RAGAS 评测。")
    lines.append("- 字段构造：`question`（单轮题用原问，多轮追问题采用 `n1` 指代消解后的 `rewritten_query`）、`answer`（取 `raw_answer` 评测正文内容忠实度，排除系统规则自动追加的固定免责声明后缀）、`contexts`（与生成 Prompt 对齐，包含文件标题/章节/生效日期元信息头与重排后切片正文）、`ground_truth`（`key_points` 拼接）。")
    lines.append("- RAGAS 五大指标：`faithfulness`、`answer_relevancy`、`answer_correctness`、`context_precision`、`context_recall`（ragas 0.4.4）。")
    lines.append("- 并发与重试：`RunConfig(max_workers=3, timeout=180, max_retries=3)`，`raise_exceptions=False`。")
    lines.append("- 评测全程 `persist=False`，不写 `chat_history` 与 `qa_logs`。")
    lines.append("")

    lines.append("## 二、五项指标总体均值")
    lines.append("")
    lines.append("| 指标 | 均值 | 有效题数 | 缺失/NaN 数 |")
    lines.append("|---|---|---|---|")
    na_counts = _na_counts(df)
    for metric in RAGAS_METRICS:
        valid = int(pd.to_numeric(df[metric], errors="coerce").notna().sum())
        lines.append(f"| {metric} | {_fmt_mean(_safe_mean(df[metric]))} | {valid} | {na_counts[metric]} |")
    lines.append("")

    lines.append("## 三、按 5 类题型分组均值")
    lines.append("")
    lines.append("| 题型 | 数量 | faithfulness | answer_relevancy | answer_correctness | context_precision | context_recall |")
    lines.append("|---|---|---|---|---|---|---|")
    for qtype in ANSWERABLE_TYPES:
        group = df[df["type"] == qtype]
        if group.empty:
            continue
        values = " | ".join(_fmt_mean(_safe_mean(group[m])) for m in RAGAS_METRICS)
        lines.append(f"| {qtype}（{TYPE_LABELS.get(qtype, '')}） | {len(group)} | {values} |")
    lines.append("")

    lines.append("## 四、低分题明细")
    lines.append("")
    lines.append(
        f"低分判定：任一指标 < {LOW_SCORE_THRESHOLD}（N/A 视为缺失不参与判定）。"
        "按五项指标均值升序列出，便于结合答案与召回上下文定位问题。"
    )
    lines.append("")
    metric_values = df[list(RAGAS_METRICS)].apply(pd.to_numeric, errors="coerce")
    low_mask = metric_values.lt(LOW_SCORE_THRESHOLD).any(axis=1)
    low_df = df[low_mask].copy()
    if low_df.empty:
        lines.append("无低分题。")
    else:
        low_df["_mean"] = metric_values[low_mask].mean(axis=1)
        low_df = low_df.sort_values("_mean", ascending=True)
        lines.append("| id | 题型 | 问题 | faithfulness | answer_relevancy | answer_correctness | context_precision | context_recall | 五项均值 | 备注 |")
        lines.append("|---|---|---|---|---|---|---|---|---|---|")
        for _, r in low_df.iterrows():
            notes: list[str] = []
            for m in RAGAS_METRICS:
                v = pd.to_numeric(pd.Series([r[m]]), errors="coerce").iloc[0]
                if pd.isna(v):
                    notes.append(f"{m} 缺失")
                elif float(v) < LOW_SCORE_THRESHOLD:
                    notes.append(f"{m}={_fmt_score(v)} 偏低")
            if bool(r.get("is_refused")):
                notes.append(f"被拒答（{r.get('refuse_reason') or 'unknown'}）")
            if r.get("error"):
                notes.append(f"链路错误: {str(r['error'])[:60]}")
            if not str(r.get("answer") or "").strip():
                notes.append("回答为空")
            lines.append(
                f"| {r['id']} | {r['type']} | {str(r['question']).replace('|', '｜')} | "
                f"{_fmt_score(r['faithfulness'])} | {_fmt_score(r['answer_relevancy'])} | "
                f"{_fmt_score(r['answer_correctness'])} | "
                f"{_fmt_score(r['context_precision'])} | {_fmt_score(r['context_recall'])} | "
                f"{_fmt_score(r['_mean'])} | {'；'.join(notes) if notes else '—'} |"
            )
    lines.append("")

    lines.append("## 五、逐题得分总表")
    lines.append("")
    lines.append("| id | 题型 | 问题 | faithfulness | answer_relevancy | answer_correctness | context_precision | context_recall |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for _, r in df.iterrows():
        lines.append(
            f"| {r['id']} | {r['type']} | {str(r['question']).replace('|', '｜')} | "
            f"{_fmt_score(r['faithfulness'])} | {_fmt_score(r['answer_relevancy'])} | "
            f"{_fmt_score(r['answer_correctness'])} | "
            f"{_fmt_score(r['context_precision'])} | {_fmt_score(r['context_recall'])} |"
        )
    lines.append("")

    lines.append("## 六、与自研 E4 评测的互补说明")
    lines.append("")
    lines.append(f"自研评测（`code/scripts/run_eval.py`，报告见 `03-评测/评测报告.md`）与 RAGAS 评测使用同一套 E4 配置与同一批 {n} 道有库内答案题，但关注维度互补，不能相互替代：")
    lines.append("")
    lines.append("| 维度 | 自研 E4 评测 | RAGAS 评测 |")
    lines.append("|---|---|---|")
    lines.append("| 检索质量 | Recall@5、MRR、过期政策误召回率（基于 `gold_docs` / 切片元数据，偏“是否召回正确文档”） | `context_precision`、`context_recall`（以 `key_points` 拼接为 `ground_truth`，由 Judge LLM 逐步判断上下文相关性/支撑度，偏“召回内容是否真正有用”） |")
    lines.append("| 答案质量 | 要点覆盖率（对照 `key_points` 逐条核验） | `faithfulness`（回答每句是否被上下文支撑，检测幻觉）、`answer_relevancy`（反向生成问题与用户提问的语义相似度，检测答非所问/回避）、`answer_correctness`（对照 `ground_truth` 综合事实 F1 与语义相似度评估答案正确性） |")
    lines.append("| 引用与合规 | 引用正确率、advice / out_of_scope / no_answer 拒答准确率、闲聊路由、事实误拒率 | 不覆盖拒答与路由（RAGAS 评测只跑可答题）；不单独校验引用编号与引用归属 |")
    lines.append("| 性能 | TTFT / 总延迟 / 节点耗时 | 不评估延迟 |")
    lines.append(f"| 判分方式 | 规则 + `qwen-flash` LLM-as-a-Judge，围绕项目自有要点与引用格式 | RAGAS 标准提示词与指标公式，LLM Judge 使用 `{judge_model}`，Embeddings 使用本地 `bge-m3` |")
    lines.append("")
    lines.append("互补关系说明：")
    lines.append("")
    lines.append("- 自研评测回答“检索有没有命准、拒答和合规是否正确、延迟是否达标”；RAGAS 回答“在已召回的上下文上，回答是否忠实于证据、是否切题、上下文本身是否精准且完整”。")
    lines.append("- 例如要点覆盖率较高但 `faithfulness` 偏低，说明答案虽覆盖要点但夹杂了上下文未支撑的表述；`context_recall` 偏低但 Recall@5 为 1.0，说明召回了正确文档但切片/要点覆盖仍不完整。两套结果需结合解读。")
    lines.append("- RAGAS 指标基于 LLM 判分存在波动，且 `answer_relevancy` / `faithfulness` 为 0~1 连续值，适合做版本间趋势对比，不宜与自研百分比指标直接等值换算。")
    lines.append("")

    lines.append("## 七、落库污染核对（persist=False）")
    lines.append("")
    lines.append("| 集合 | 评测前文档数 | 评测后文档数 | 增量 | 结论 |")
    lines.append("|---|---|---|---|---|")
    for name, before_count in mongo_before.items():
        after_count = mongo_after[name]
        if after_count < 0:
            lines.append(f"| {name} | {before_count} | 计数失败 | — | 需人工核对 |")
            continue
        delta = after_count - before_count
        lines.append(
            f"| {name} | {before_count} | {after_count} | {delta} | {'无新增' if delta == 0 else '异常新增'} |"
        )
    lines.append("")

    report_path.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="RAGAS 标准指标评测（E4 完整版）")
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 题（冒烟小测用），0 表示全量")
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET), help="评测集 JSON 路径")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="ragas_details.csv 与 ragas_report.md 输出目录")
    parser.add_argument("--judge-model", default=DEFAULT_JUDGE_MODEL, help=f"RAGAS Judge LLM 模型名，默认 {DEFAULT_JUDGE_MODEL}")
    args = parser.parse_args()
    judge_model = str(args.judge_model or DEFAULT_JUDGE_MODEL).strip()

    items = _load_answerable_items(args.dataset)
    if not items:
        print("[ERROR] 评测集中没有符合条件的有库内答案题目")
        return 1
    if args.limit and args.limit > 0:
        items = items[: args.limit]
    counts: dict[str, int] = {}
    for item in items:
        counts[item["type"]] = counts.get(item["type"], 0) + 1
    print(f"RAGAS 待测题目: {len(items)} 题 | " + "  ".join(f"{k}={v}" for k, v in counts.items()))

    # 预热 bge-m3：首次加载 15~30 s，不计入评测
    try:
        embedder.encode_query("预热")
    except Exception as exc:
        print(f"[ERROR] bge-m3 预热失败，无法评测: {exc}")
        return 1

    before = _mongo_counts()
    logger.info("评测前 MongoDB 文档数: %s", before)

    rows = _collect_samples(items)

    from langchain_openai import ChatOpenAI
    from ragas.llms import LangchainLLMWrapper

    if not model_config.OPENAI_API_KEY:
        print("[ERROR] OPENAI_API_KEY 未配置，无法调用 Judge LLM")
        return 1
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        judge_llm = LangchainLLMWrapper(
            ChatOpenAI(
                model=judge_model,
                api_key=model_config.OPENAI_API_KEY,
                base_url=model_config.OPENAI_API_BASE,
                temperature=0,
                request_timeout=120,
                extra_body={"enable_thinking": False},
            )
        )
    judge_embeddings = _build_embeddings()

    dataset = _build_dataset(rows)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        scores_df = _run_ragas(dataset, judge_llm, judge_embeddings)

    if len(scores_df) != len(rows):
        print(f"[ERROR] RAGAS 返回行数 {len(scores_df)} 与样本数 {len(rows)} 不一致")
        return 1

    # 按顺序合并 id / type / question 与原始 answer / ground_truth
    details = pd.DataFrame(
        [
            {
                "id": row["id"],
                "type": row["type"],
                "question": row["question"],
                "answer": row["answer"],
                "ground_truth": row["ground_truth"],
                "context_count": len(row["contexts"]),
                "is_refused": row["is_refused"],
                "refuse_reason": row["refuse_reason"],
                "top1_score": row["top1_score"],
                "rerank_degraded": row["rerank_degraded"],
                "error": row["error"],
            }
            for row in rows
        ]
    )
    for metric in RAGAS_METRICS:
        details[metric] = pd.to_numeric(scores_df[metric], errors="coerce").round(4).values
    ordered_cols = [
        "id", "type", "question",
        "faithfulness", "answer_relevancy", "answer_correctness", "context_precision", "context_recall",
        "context_count", "is_refused", "refuse_reason", "top1_score", "rerank_degraded",
        "answer", "ground_truth", "error",
    ]
    details = details[ordered_cols]

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / "ragas_details.csv"
    report_path = out_dir / "ragas_report.md"
    # 先落盘明细，避免后续落库核对异常导致已完成的评测结果丢失
    details.to_csv(csv_path, index=False, encoding="utf-8-sig")

    count_failed = False
    try:
        after = _mongo_counts()
    except Exception as exc:
        count_failed = True
        logger.error("评测后 MongoDB 计数失败: %s", exc)
        after = {name: -1 for name in before}
    logger.info("评测后 MongoDB 文档数: %s", after)

    # 报告里的 df 需要含 question 与 error 字段（details 已具备）
    report_df = details.copy()
    _generate_report(report_df, rows, report_path, before, after, args.limit, judge_model)
    if count_failed:
        # 计数失败时报告第七节数值不可信，标注提醒
        with open(report_path, "a", encoding="utf-8") as f:
            f.write("\n> 注：本次运行结束后 MongoDB 计数失败，第七节增量数据不可信，请重新运行核对。\n")

    print("\n===== RAGAS 五项指标总体均值 =====")
    for metric in RAGAS_METRICS:
        print(f"  {metric}: {_fmt_mean(_safe_mean(details[metric]))}")
    na_counts = _na_counts(details)
    if any(na_counts.values()):
        print("  [WARN] 存在缺失/NaN: " + "  ".join(f"{k}={v}" for k, v in na_counts.items()))
    else:
        print("  NaN 检查: 无缺失/NaN")

    print("\n===== 落库污染核对（persist=False）=====")
    polluted = False
    for name, count_before in before.items():
        count_after = after[name]
        if count_after < 0:
            print(f"  {name}: {count_before} -> 计数失败（需人工核对）")
            continue
        delta = count_after - count_before
        polluted = polluted or delta != 0
        print(f"  {name}: {count_before} -> {count_after}（{'新增 ' + str(delta) + ' 条，异常' if delta else '无新增'}）")

    print(f"\n明细 CSV : {csv_path}")
    print(f"评测报告 : {report_path}")

    if count_failed:
        print("[ERROR] 评测后 MongoDB 计数失败，无法确认零新增，请人工复核！")
        return 3
    if polluted:
        print("[ERROR] 评测期间 chat_history / qa_logs 出现新增文档，请检查 persist 参数！")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

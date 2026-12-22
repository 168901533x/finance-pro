"""重排序：DashScope qwen3.7-text-rerank 打分 + 断崖截断。

rerank 负责调用 API 并返回降序分数；cliff_cutoff 是纯函数，负责按分差截断（PRD 7.4）。
"""
from __future__ import annotations

from typing import Any, Optional

from config import base_config
from config import model_config
from tool.exceptions import ModelError
from tool.logger import get_logger

logger = get_logger(__name__)


def rerank(query: str, documents: list[str]) -> list[dict[str, Any]]:
    """对候选片段做重排精排（模型由 model_config.RERANK_MODEL 指定）。

    :return: 按 score 降序的 [{"index": 原始下标, "score": 相关性分数(0~1)}]；documents 为空返回 []
    :raises ModelError: 调用失败（由上层节点降级为按 RRF 顺序取前 5）
    """
    if not documents:
        return []
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query 不能为空")
    if any(not isinstance(d, str) for d in documents):
        raise ValueError("documents 必须是字符串列表")
    if not model_config.OPENAI_API_KEY:
        raise ModelError("OPENAI_API_KEY 未配置，请在 code/.env 中填写")

    try:
        import dashscope

        response = dashscope.TextReRank.call(
            model=model_config.RERANK_MODEL,
            query=query,
            documents=documents,
            return_documents=False,
            top_n=len(documents),
            api_key=model_config.OPENAI_API_KEY,
        )
        status_code = getattr(response, "status_code", None)
        if status_code != 200:
            raise ModelError(
                f"{model_config.RERANK_MODEL} 调用失败: status_code={status_code}, "
                f"message={getattr(response, 'message', '')}, code={getattr(response, 'code', '')}"
            )
        output = response.output
        results = output.get("results") if isinstance(output, dict) else getattr(output, "results", None)
        if not results:
            raise ModelError(f"{model_config.RERANK_MODEL} 返回结果为空")
        scored = [
            {"index": int(item["index"]), "score": float(item["relevance_score"])}
            for item in results
        ]
    except ModelError:
        raise
    except Exception as exc:
        raise ModelError(f"{model_config.RERANK_MODEL} 调用失败: {exc}") from exc

    scored.sort(key=lambda x: x["score"], reverse=True)
    logger.info("%s 打分完成: %s 条, top1=%.4f", model_config.RERANK_MODEL, len(scored), scored[0]["score"])
    return scored


def cliff_cutoff(
    scored_docs: list[dict[str, Any]],
    min_keep: Optional[int] = None,
    max_keep: Optional[int] = None,
    abs_gap: Optional[float] = None,
    rel_gap: Optional[float] = None,
) -> list[dict[str, Any]]:
    """断崖截断：在 [min_keep, max_keep] 之间找第一个断崖并截断，返回保留的片段（按分数降序）。

    从第 min_keep 条往后逐个比较相邻两条：绝对分差 >= abs_gap，或相对分差 >= rel_gap
    （相对分差 = 分差 / 前一条分数），即在此处截断；一直没遇到断崖则最多保留 max_keep 条。
    候选不足 min_keep 条时全部保留。参数为 None 时取 base_config 的 RERANK_MIN_KEEP /
    RERANK_MAX_KEEP / CLIFF_ABS / CLIFF_REL（调用时读取，评测脚本可动态覆盖）。

    纯函数：不修改入参，不依赖网络。
    """
    min_keep = base_config.RERANK_MIN_KEEP if min_keep is None else min_keep
    max_keep = base_config.RERANK_MAX_KEEP if max_keep is None else max_keep
    abs_gap = base_config.CLIFF_ABS if abs_gap is None else abs_gap
    rel_gap = base_config.CLIFF_REL if rel_gap is None else rel_gap
    if min_keep < 1 or max_keep < min_keep:
        raise ValueError(f"截断参数非法: min_keep={min_keep}, max_keep={max_keep}")
    if not scored_docs:
        return []

    for i, doc in enumerate(scored_docs):
        if not isinstance(doc, dict) or "score" not in doc:
            raise ValueError(f"scored_docs[{i}] 必须是包含 score 的字典")
    docs = sorted(scored_docs, key=lambda d: float(d["score"]), reverse=True)

    total = len(docs)
    if total <= min_keep:
        return docs
    limit = min(total, max_keep)
    for i in range(min_keep, limit):
        prev_score, score = float(docs[i - 1]["score"]), float(docs[i]["score"])
        gap = prev_score - score
        if gap >= abs_gap or (prev_score > 0 and gap / prev_score >= rel_gap):
            return docs[:i]
    return docs[:limit]

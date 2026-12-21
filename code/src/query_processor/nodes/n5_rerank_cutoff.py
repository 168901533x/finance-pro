"""n5 重排序与截断：重排模型（model_config.RERANK_MODEL）精排 + 断崖截断 + 低分噪音过滤；失败或消融时按检索顺序取前 5。"""
from __future__ import annotations

import time
from typing import Any

from langchain_core.runnables import RunnableConfig

from models import reranker
from query_processor.nodes._common import get_setting, notify_progress, with_timing
from query_processor.state import QueryGraphState
from tool.exceptions import ModelError
from tool.logger import get_logger

logger = get_logger(__name__)

NODE_NAME = "n5_rerank_cutoff"

FALLBACK_TOPK = 5  # 消融模式（ENABLE_RERANK=False）或 rerank API 异常时按检索顺序保留的条数
NOISE_SCORE_FLOOR = 0.10  # 低于该 rerank 分数的切片视为噪音，不进 Prompt


def _degraded(chunks: list[dict[str, Any]]) -> dict[str, Any]:
    """未走通 rerank 时的结果：按检索顺序取前 FALLBACK_TOPK，top1 记检索分（不参与拒答判定）。"""
    return {
        "reranked_chunks": [dict(c) for c in chunks[:FALLBACK_TOPK]],
        "top1_score": float(chunks[0].get("score") or 0.0),
        "rerank_degraded": True,
    }


def run(state: QueryGraphState, config: RunnableConfig) -> dict:
    """对候选切片精排并截断；返回 reranked_chunks、top1_score 与 rerank_degraded。"""
    started = time.perf_counter()
    notify_progress(config, NODE_NAME, "正在重排序")

    retrieved = state.get("retrieved_chunks") or []
    if not retrieved:
        return {
            "reranked_chunks": [],
            "top1_score": 0.0,
            "rerank_degraded": False,
            **with_timing(state, NODE_NAME, started),
        }

    if not get_setting(config, "ENABLE_RERANK"):
        logger.info("n5 ENABLE_RERANK=False，按检索顺序取前 %s 条", FALLBACK_TOPK)
        return {**_degraded(retrieved), **with_timing(state, NODE_NAME, started)}

    query = state.get("rewritten_query") or state["original_query"]
    try:
        documents = [str(c.get("embed_text") or c.get("content") or "") for c in retrieved]
        scored = reranker.rerank(query, documents)
        if not scored:
            raise ModelError("rerank 返回结果为空")
        top1_score = float(scored[0]["score"])  # 截断前的原始最高分
        kept = reranker.cliff_cutoff(scored)
        reranked: list[dict[str, Any]] = []
        for item in kept:
            score = float(item["score"])
            if score < NOISE_SCORE_FLOOR:
                continue
            chunk = dict(retrieved[item["index"]])
            chunk["rerank_score"] = score
            reranked.append(chunk)
    except Exception as exc:
        logger.warning("重排失败，降级为按检索顺序取前 %s 条: %s", FALLBACK_TOPK, exc)
        return {**_degraded(retrieved), **with_timing(state, NODE_NAME, started)}

    logger.info(
        "n5 重排完成: 候选 %s 条 -> 截断后 %s 条，top1=%.4f",
        len(retrieved),
        len(reranked),
        top1_score,
    )
    return {
        "reranked_chunks": reranked,
        "top1_score": top1_score,
        "rerank_degraded": False,
        **with_timing(state, NODE_NAME, started),
    }

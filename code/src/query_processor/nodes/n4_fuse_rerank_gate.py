"""n4 融合·精排·拒答闸门：跨路 RRF 融合去重 → qwen3.7-text-rerank 断崖截断 → top1<0.3 置信度硬拒答。"""
from __future__ import annotations

import time
from typing import Any

from langchain_core.runnables import RunnableConfig

from config import base_config
from models import reranker
from query_processor.nodes._common import (
    emit_token,
    get_setting,
    notify_progress,
    with_timing,
)
from query_processor.state import QueryGraphState
from tool.constants import REFUSE_NO_EVIDENCE_TEXT
from tool.exceptions import ModelError
from tool.logger import get_logger

logger = get_logger(__name__)

NODE_NAME = "n4_fuse_rerank_gate"

FALLBACK_TOPK = 5  # 消融模式（ENABLE_RERANK=False）或 rerank API 异常时按融合顺序保留的条数
NOISE_SCORE_FLOOR = 0.10  # 低于该 rerank 分数的切片视为噪音，不进 Prompt


def _chunk_key(chunk: dict[str, Any]) -> str:
    """跨路去重键：优先用 Milvus chunk_id，缺失时退化到 (file_title, content 前 120 字)。"""
    cid = chunk.get("chunk_id")
    if cid is not None and str(cid).strip():
        return f"id:{cid}"
    return f"txt:{chunk.get('file_title', '')}:{str(chunk.get('content') or '')[:120]}"


def _rrf_fuse(lists: list[list[dict[str, Any]]], k: int, limit: int) -> list[dict[str, Any]]:
    """多路倒数排名融合 1 / (k + rank)，去重并按融合分降序取 Top limit。"""
    non_empty = [lst for lst in lists if lst]
    if not non_empty:
        return []
    if len(non_empty) == 1:
        return [dict(c) for c in non_empty[0][:limit]]

    scores: dict[str, float] = {}
    items: dict[str, dict[str, Any]] = {}
    for lst in non_empty:
        for rank, chunk in enumerate(lst, start=1):
            key = _chunk_key(chunk)
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank)
            if key not in items:
                items[key] = dict(chunk)

    ranked_keys = sorted(scores.keys(), key=lambda x: scores[x], reverse=True)[:limit]
    fused: list[dict[str, Any]] = []
    for key in ranked_keys:
        item = items[key]
        item["rrf_score"] = round(scores[key], 6)
        item["score"] = item["rrf_score"]
        fused.append(item)
    return fused


def _degraded_rerank(chunks: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], float, bool]:
    """重排关闭或 API 异常时的降级策略：直接按 RRF 融合顺序截取前 FALLBACK_TOPK 条。"""
    kept = [dict(c) for c in chunks[:FALLBACK_TOPK]]
    top1 = float(chunks[0].get("score") or 0.0) if chunks else 0.0
    return kept, top1, True


def run(state: QueryGraphState, config: RunnableConfig) -> dict:
    """跨路 RRF 融合 → Rerank 断崖截断 → 置信度拒答闸门。"""
    started = time.perf_counter()
    notify_progress(config, NODE_NAME, "正在融合排序与核验依据")

    hybrid = state.get("hybrid_chunks") or []
    hyde = state.get("hyde_chunks") or []
    web = state.get("web_chunks") or []
    search_error = state.get("search_error") or ""

    # 1. 跨路 RRF 融合
    retrieved = _rrf_fuse([hybrid, hyde, web], k=base_config.RRF_K, limit=base_config.FUSION_TOPK)

    # 主路检索故障且无任何其他路候选：透传 error 直跳 n6，不把系统故障误判成“无依据”
    if search_error and not retrieved:
        return {
            "retrieved_chunks": [],
            "reranked_chunks": [],
            "top1_score": 0.0,
            "rerank_degraded": False,
            "error": search_error,
            **with_timing(state, NODE_NAME, started),
        }

    # 2. 精排 + 断崖截断
    reranked: list[dict[str, Any]] = []
    top1_score = 0.0
    rerank_degraded = False

    if retrieved:
        if not get_setting(config, "ENABLE_RERANK"):
            logger.info("n4 ENABLE_RERANK=False，按融合顺序取前 %s 条", FALLBACK_TOPK)
            reranked, top1_score, rerank_degraded = _degraded_rerank(retrieved)
        else:
            query = state.get("rewritten_query") or state["original_query"]
            try:
                documents = [str(c.get("embed_text") or c.get("content") or "") for c in retrieved]
                scored = reranker.rerank(query, documents)
                if not scored:
                    raise ModelError("rerank 返回结果为空")
                top1_score = float(scored[0]["score"])
                kept = reranker.cliff_cutoff(scored)
                for item in kept:
                    score = float(item["score"])
                    if score < NOISE_SCORE_FLOOR:
                        continue
                    chunk = dict(retrieved[item["index"]])
                    chunk["rerank_score"] = score
                    reranked.append(chunk)
            except Exception as exc:
                logger.warning("n4 重排失败，降级为按融合顺序取前 %s 条: %s", FALLBACK_TOPK, exc)
                reranked, top1_score, rerank_degraded = _degraded_rerank(retrieved)

    # 3. 置信度闸门（PRD R2）
    threshold = float(get_setting(config, "REFUSE_THRESHOLD"))
    refuse = (not reranked) or (not rerank_degraded and top1_score < threshold)

    update: dict[str, Any] = {
        "retrieved_chunks": retrieved,
        "reranked_chunks": reranked,
        "top1_score": top1_score,
        "rerank_degraded": rerank_degraded,
        "is_refused": refuse,
        "refuse_reason": "low_confidence" if refuse else "",
    }
    if refuse:
        logger.info("n4 触发无依据拒答: 候选=%s, top1=%.4f < 阈值=%.4f", len(reranked), top1_score, threshold)
        update["final_answer"] = REFUSE_NO_EVIDENCE_TEXT
        update["citations"] = []
        emit_token(config, REFUSE_NO_EVIDENCE_TEXT)
    else:
        logger.info(
            "n4 融合与精排通过: 路数(%s/%s/%s) → 融合 %s → 保留 %s 条，top1=%.4f",
            len(hybrid), len(hyde), len(web), len(retrieved), len(reranked), top1_score,
        )

    return {**update, **with_timing(state, NODE_NAME, started)}

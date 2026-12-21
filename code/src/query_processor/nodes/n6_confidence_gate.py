"""n6 置信度判断：无候选或 rerank 最高分低于阈值时拒答，不调用生成大模型（PRD R2）。"""
from __future__ import annotations

import time

from langchain_core.runnables import RunnableConfig

from query_processor.nodes._common import (
    emit_token,
    get_setting,
    notify_progress,
    with_timing,
)
from query_processor.state import QueryGraphState
from tool.constants import REFUSE_NO_EVIDENCE_TEXT
from tool.logger import get_logger

logger = get_logger(__name__)

NODE_NAME = "n6_confidence_gate"


def run(state: QueryGraphState, config: RunnableConfig) -> dict:
    """判定是否无依据拒答；拒答时写入固定话术、清空引用并由图路由直跳 n10。

    ENABLE_RERANK=False 或 rerank_degraded=True 时 top1_score 不是 rerank 分数量纲，
    只要 reranked_chunks 非空即放行，避免消融实验被误拒。
    """
    started = time.perf_counter()
    notify_progress(config, NODE_NAME, "正在判断依据是否充分")

    reranked = state.get("reranked_chunks") or []
    top1_score = float(state.get("top1_score") or 0.0)
    enable_rerank = get_setting(config, "ENABLE_RERANK")
    threshold = get_setting(config, "REFUSE_THRESHOLD")
    score_is_rerank = enable_rerank and not state.get("rerank_degraded", False)

    refused = not reranked or (score_is_rerank and top1_score < threshold)
    if not refused:
        return {"is_refused": False, "refuse_reason": "", **with_timing(state, NODE_NAME, started)}

    reason = "无候选切片" if not reranked else f"top1_score={top1_score:.4f} < 阈值 {threshold}"
    logger.info("n6 无依据拒答: %s", reason)
    emit_token(config, REFUSE_NO_EVIDENCE_TEXT)  # 固定话术也走增量回调，保证流式展示与最终文本一致
    return {
        "is_refused": True,
        "refuse_reason": "low_confidence",
        "final_answer": REFUSE_NO_EVIDENCE_TEXT,
        "citations": [],
        **with_timing(state, NODE_NAME, started),
    }

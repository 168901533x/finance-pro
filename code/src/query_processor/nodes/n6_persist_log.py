"""n6 持久化：把本轮对话写入 chat_history、把完整追踪记录写入 qa_logs；写库失败只记日志，不阻塞问答。"""
from __future__ import annotations

import time
from typing import Any

from langchain_core.runnables import RunnableConfig

from db import mongo_client
from query_processor.nodes._common import (
    configurable,
    describe_error,
    effective_settings,
    notify_progress,
    with_timing,
)
from query_processor.state import QueryGraphState
from tool.logger import get_logger

logger = get_logger(__name__)

NODE_NAME = "n6_persist_log"

SUMMARY_FIELDS: tuple[str, ...] = ("chunk_id", "doc_id", "file_title", "section_path", "doc_type", "score")


def _summarize(chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """裁剪切片字段用于 qa_logs 归档，避免把大段正文重复写入日志集合。"""
    summary: list[dict[str, Any]] = []
    for chunk in chunks or []:
        item = {field: chunk.get(field) for field in SUMMARY_FIELDS}
        if "rerank_score" in chunk:
            item["rerank_score"] = chunk["rerank_score"]
        summary.append(item)
    return summary


def _total_latency_ms(config: RunnableConfig, timings: dict[str, int]) -> int:
    """计算本次问答端到端总耗时（毫秒）；缺失起点时间戳时退化为各节点耗时之和。"""
    started_at = configurable(config).get("_started_at")
    if isinstance(started_at, (int, float)):
        return int((time.perf_counter() - started_at) * 1000)
    return int(sum(timings.values()))


def _save_history(state: QueryGraphState) -> None:
    """按 session_id 与 user_id 将本轮用户提问与助手回答追加写入 chat_history。"""
    final_answer = str(state.get("final_answer") or "").strip()
    if not final_answer:
        logger.warning("final_answer 为空，跳过写入 chat_history")
        return
    session_id, user_id, trace_id = state["session_id"], state["user_id"], state.get("trace_id")
    rewritten_query = state.get("rewritten_query") or ""
    intent = state.get("intent") or ""
    mongo_client.append_chat_message(
        session_id, user_id, "user", state["original_query"],
        rewritten_query=rewritten_query, intent=intent, trace_id=trace_id,
    )
    mongo_client.append_chat_message(
        session_id, user_id, "assistant", final_answer,
        rewritten_query=rewritten_query, intent=intent,
        citations=state.get("citations") or [], trace_id=trace_id,
    )


def _save_log(state: QueryGraphState, config: RunnableConfig, timings: dict[str, int]) -> None:
    """将完整的路由、召回、精排、拒答状态及耗时追踪记录写入 qa_logs。"""
    mongo_client.save_qa_log(
        {
            "trace_id": state.get("trace_id"),
            "session_id": state["session_id"],
            "user_id": state["user_id"],
            "query": state["original_query"],
            "rewritten_query": state.get("rewritten_query") or "",
            "intent": state.get("intent") or "",
            "doc_type_hint": state.get("doc_type_hint") or [],
            "hyde_doc": state.get("hyde_doc") or "",
            "retrieved": _summarize(state.get("retrieved_chunks") or []),
            "reranked": _summarize(state.get("reranked_chunks") or []),
            "top1_score": float(state.get("top1_score") or 0.0),
            "rerank_degraded": bool(state.get("rerank_degraded", False)),
            "is_refused": bool(state.get("is_refused", False)),
            "refuse_reason": state.get("refuse_reason") or "",
            "final_answer": state.get("final_answer") or "",
            "citations": state.get("citations") or [],
            "check_warnings": state.get("check_warnings") or [],
            "node_timings_ms": timings,
            "total_latency_ms": _total_latency_ms(config, timings),
            "config": effective_settings(config),
            "error": state.get("error") or "",
        }
    )


def run(state: QueryGraphState, config: RunnableConfig) -> dict:
    """persist=False 时直接跳过；否则写 chat_history 与 qa_logs，异常只记错误日志。"""
    started = time.perf_counter()
    notify_progress(config, NODE_NAME, "正在保存记录")

    timing = with_timing(state, NODE_NAME, started)
    if not configurable(config).get("persist", True):
        logger.info("n6 persist=False，跳过写库")
        return timing

    all_timings = {**(state.get("node_timings_ms") or {}), **timing["node_timings_ms"]}
    try:
        _save_history(state)
    except Exception as exc:
        logger.error("写入 chat_history 失败（不影响回答）: %s", describe_error(exc))
    try:
        _save_log(state, config, all_timings)
    except Exception as exc:
        logger.error("写入 qa_logs 失败（不影响回答）: %s", describe_error(exc))
    return timing

"""问答图组装与统一入口。

路由：
    n1_query_rewrite -> n2_intent_classify
    n2_intent_classify: fact -> n4_hybrid_search；chitchat -> n2b_chitchat -> n10_persist_log；
                        advice / out_of_scope -> n10_persist_log
    n4_hybrid_search: 检索出错 -> n10_persist_log；否则 -> n5_rerank_cutoff -> n6_confidence_gate
    n6_confidence_gate: is_refused -> n10_persist_log；否则 -> n7_build_prompt -> n8_generate_answer
                        -> n9_post_check -> n10_persist_log
    n10_persist_log -> END

MVP 裁剪：不含 n3_entity_confirm，不操作 fin_entities，不做实体澄清追问。
"""
from __future__ import annotations

import time
import uuid
from typing import Callable

from langgraph.graph import END, StateGraph

from query_processor.nodes import (
    n10_persist_log,
    n1_query_rewrite,
    n2_intent_classify,
    n2b_chitchat,
    n4_hybrid_search,
    n5_rerank_cutoff,
    n6_confidence_gate,
    n7_build_prompt,
    n8_generate_answer,
    n9_post_check,
)
from query_processor.nodes._common import describe_error, normalize_overrides
from query_processor.state import QueryGraphState
from tool.logger import get_logger

logger = get_logger(__name__)

N1 = "n1_query_rewrite"
N2 = "n2_intent_classify"
N2B = "n2b_chitchat"
N4 = "n4_hybrid_search"
N5 = "n5_rerank_cutoff"
N6 = "n6_confidence_gate"
N7 = "n7_build_prompt"
N8 = "n8_generate_answer"
N9 = "n9_post_check"
N10 = "n10_persist_log"

NODES = (
    (N1, n1_query_rewrite),
    (N2, n2_intent_classify),
    (N2B, n2b_chitchat),
    (N4, n4_hybrid_search),
    (N5, n5_rerank_cutoff),
    (N6, n6_confidence_gate),
    (N7, n7_build_prompt),
    (N8, n8_generate_answer),
    (N9, n9_post_check),
    (N10, n10_persist_log),
)


def _route_after_intent(state: QueryGraphState) -> str:
    """n2 之后的三路路由：事实查询 / 闲聊 / 合规与范围拒答。"""
    intent = state.get("intent")
    if intent == "chitchat":
        return N2B
    if intent in ("advice", "out_of_scope"):
        return N10
    return N4


def _route_after_search(state: QueryGraphState) -> str:
    """n4 之后：检索阶段已标记 error 时直接落库返回，不把故障误判成“无依据”。"""
    return N10 if state.get("error") else N5


def _route_after_gate(state: QueryGraphState) -> str:
    """n6 之后：拒答直跳 n10（不调用生成大模型），否则进入生成链路。"""
    return N10 if state.get("is_refused") else N7


def _build_graph():
    builder = StateGraph(QueryGraphState)
    for name, module in NODES:
        builder.add_node(name, module.run)
    builder.set_entry_point(N1)
    builder.add_edge(N1, N2)
    builder.add_conditional_edges(N2, _route_after_intent, {N4: N4, N2B: N2B, N10: N10})
    builder.add_edge(N2B, N10)
    builder.add_conditional_edges(N4, _route_after_search, {N5: N5, N10: N10})
    builder.add_edge(N5, N6)
    builder.add_conditional_edges(N6, _route_after_gate, {N7: N7, N10: N10})
    builder.add_edge(N7, N8)
    builder.add_edge(N8, N9)
    builder.add_edge(N9, N10)
    builder.add_edge(N10, END)
    return builder.compile()


_GRAPH = _build_graph()


def run_query(
    query: str,
    session_id: str,
    user_id: int = 0,
    *,
    history: list[dict] | None = None,
    config_overrides: dict | None = None,
    persist: bool = True,
    on_progress: Callable[[str, str], None] | None = None,
    on_token: Callable[[str], None] | None = None,
) -> QueryGraphState:
    """执行一次问答并返回最终状态。

    :param query: 用户原始提问
    :param session_id: 会话 ID
    :param user_id: 当前用户 ID（来自 JWT），会话历史与日志按它隔离
    :param history: 显式传入的历史对话 [{"role", "content"}]；不传时由 n1 从 chat_history 拉取
    :param config_overrides: 按次覆盖的开关（ENABLE_SPARSE / ENABLE_RERANK / ENABLE_STATUS_FILTER /
        ENABLE_ANSWER_CHECK / REFUSE_THRESHOLD），不改 .env、不影响其他请求
    :param persist: False 时不写 chat_history 与 qa_logs
    :param on_progress: 进度回调 (节点名, 说明)
    :param on_token: 增量文本回调 (delta)
    :return: 最终状态；state["error"] 非空表示本次问答出错（检索故障、生成中断或未预期异常）
    """
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query 不能为空")
    if not isinstance(session_id, str) or not session_id.strip():
        raise ValueError("session_id 不能为空")

    initial: QueryGraphState = {
        "trace_id": uuid.uuid4().hex,
        "user_id": user_id,
        "session_id": session_id,
        "original_query": query,
        "rewritten_query": "",
        "intent": "",
        "doc_type_hint": [],
        "retrieved_chunks": [],
        "reranked_chunks": [],
        "top1_score": 0.0,
        "rerank_degraded": False,
        "is_refused": False,
        "refuse_reason": "",
        "prompt_messages": [],
        "raw_answer": "",
        "final_answer": "",
        "citations": [],
        "check_warnings": [],
        "node_timings_ms": {},
        "error": "",
    }
    if history is not None:
        initial["history"] = history

    config = {
        "configurable": {
            "on_progress": on_progress,
            "on_token": on_token,
            "config_overrides": normalize_overrides(config_overrides),
            "persist": bool(persist),
            "_started_at": time.perf_counter(),
        }
    }

    try:
        final: QueryGraphState = _GRAPH.invoke(initial, config=config)
    except Exception as exc:
        error = describe_error(exc)
        logger.error("问答链路异常: %s", error)
        return {**initial, "error": error}

    if final.get("error"):
        logger.warning("问答结束但存在错误: trace_id=%s, error=%s", final.get("trace_id"), final["error"])
    return final

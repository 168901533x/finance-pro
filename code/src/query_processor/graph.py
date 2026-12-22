"""问答图组装与统一入口（6 大主阶段，8 个节点文件，支持 LangGraph 动态并发多路召回）。

路由：
    n1_understand_route:
      - advice / out_of_scope -> n6_persist_log
      - chitchat              -> n2_chitchat -> n6_persist_log
      - fact                  -> 动态并发扇出 [n3a_hybrid_search, (n3b_hyde_search), (n3c_web_search)]
                                 -> 扇入汇合 n4_fuse_rerank_gate
    n4_fuse_rerank_gate:
      - error 或 is_refused   -> n6_persist_log
      - 通过                  -> n5_generate_output -> n6_persist_log
    n6_persist_log -> END
"""
from __future__ import annotations

import time
import uuid
from typing import Callable, Union

from langgraph.graph import END, StateGraph

from query_processor.nodes import (
    n1_understand_route,
    n2_chitchat,
    n3a_hybrid_search,
    n3b_hyde_search,
    n3c_web_search,
    n4_fuse_rerank_gate,
    n5_generate_output,
    n6_persist_log,
)
from query_processor.nodes._common import describe_error, normalize_overrides
from query_processor.state import QueryGraphState
from tool.logger import get_logger

logger = get_logger(__name__)

N1 = "n1_understand_route"
N2 = "n2_chitchat"
N3A = "n3a_hybrid_search"
N3B = "n3b_hyde_search"
N3C = "n3c_web_search"
N4 = "n4_fuse_rerank_gate"
N5 = "n5_generate_output"
N6 = "n6_persist_log"

NODES = (
    (N1, n1_understand_route),
    (N2, n2_chitchat),
    (N3A, n3a_hybrid_search),
    (N3B, n3b_hyde_search),
    (N3C, n3c_web_search),
    (N4, n4_fuse_rerank_gate),
    (N5, n5_generate_output),
    (N6, n6_persist_log),
)


def _route_after_understand(state: QueryGraphState) -> Union[str, list[str]]:
    """n1 之后：合规/库外拒答 → n6；闲聊 → n2；事实查询 → 按开关动态并发扇出召回分支。"""
    intent = state.get("intent")
    if intent == "chitchat":
        return N2
    if intent in ("advice", "out_of_scope"):
        return N6
    branches = state.get("recall_branches") or [N3A]
    return list(branches)


def _route_after_gate(state: QueryGraphState) -> str:
    """n4 之后：检索故障或低置信度拒答直跳 n6（不调生成 LLM），否则进 n5 生成。"""
    if state.get("error") or state.get("is_refused"):
        return N6
    return N5


def _build_graph():
    """组装并编译 LangGraph 在线问答状态图（支持短路路由与多路并发召回扇出/扇入）。"""
    builder = StateGraph(QueryGraphState)
    for name, module in NODES:
        builder.add_node(name, module.run)
    builder.set_entry_point(N1)
    builder.add_conditional_edges(
        N1,
        _route_after_understand,
        {N2: N2, N3A: N3A, N3B: N3B, N3C: N3C, N6: N6},
    )
    builder.add_edge(N2, N6)
    builder.add_edge(N3A, N4)
    builder.add_edge(N3B, N4)
    builder.add_edge(N3C, N4)
    builder.add_conditional_edges(N4, _route_after_gate, {N5: N5, N6: N6})
    builder.add_edge(N5, N6)
    builder.add_edge(N6, END)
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
    """执行一次问答并返回最终状态。"""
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
        "recall_branches": [N3A],
        "hybrid_chunks": [],
        "hyde_doc": "",
        "hyde_chunks": [],
        "web_chunks": [],
        "search_error": "",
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

"""n7 组装 Prompt：把精排切片按 [1]...[n] 编号，与改写后的问题、历史对话组装成消息列表。"""
from __future__ import annotations

import time

from langchain_core.runnables import RunnableConfig

from query_processor.nodes._common import notify_progress, with_timing
from query_processor.prompts import build_answer_messages
from query_processor.state import QueryGraphState
from tool.logger import get_logger

logger = get_logger(__name__)

NODE_NAME = "n7_build_prompt"


def run(state: QueryGraphState, config: RunnableConfig) -> dict:
    """生成 prompt_messages；切片顺序即引用编号顺序。"""
    started = time.perf_counter()
    notify_progress(config, NODE_NAME, "正在整理参考资料")

    chunks = state.get("reranked_chunks") or []
    messages = build_answer_messages(
        state.get("rewritten_query") or state["original_query"],
        chunks,
        state.get("history") or [],
    )
    logger.info("n7 Prompt 组装完成: %s 条参考资料", len(chunks))
    return {"prompt_messages": messages, **with_timing(state, NODE_NAME, started)}

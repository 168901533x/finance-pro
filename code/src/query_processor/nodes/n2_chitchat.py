"""n2 闲聊回复：独立节点，完全跳过检索，用 qwen-flash 流式生成礼貌寒暄。"""
from __future__ import annotations

import time

from langchain_core.runnables import RunnableConfig

from config import base_config, model_config
from models import llm_client
from query_processor.nodes._common import (
    describe_error,
    emit_token,
    notify_progress,
    with_timing,
)
from query_processor.prompts import build_chitchat_messages
from query_processor.state import QueryGraphState
from tool.constants import CHITCHAT_FALLBACK_TEXT
from tool.logger import get_logger

logger = get_logger(__name__)

NODE_NAME = "n2_chitchat"


def run(state: QueryGraphState, config: RunnableConfig) -> dict:
    """取近 CHITCHAT_HISTORY_ROUNDS 轮历史，流式生成并通过 on_token 推送；失败降级为固定问候语。"""
    started = time.perf_counter()
    notify_progress(config, NODE_NAME, "正在回复")

    history = (state.get("history") or [])[-base_config.CHITCHAT_HISTORY_ROUNDS * 2:]

    parts: list[str] = []
    error = ""
    try:
        messages = build_chitchat_messages(state["original_query"], history)
        for delta in llm_client.chat_stream(messages, model=model_config.LLM_FAST_MODEL):
            parts.append(delta)
            emit_token(config, delta)
    except Exception as exc:
        error = describe_error(exc)
        logger.warning("闲聊回复失败: %s", error)

    answer = "".join(parts)
    update: dict = {"citations": [], "is_refused": False, "refuse_reason": ""}
    if answer.strip():
        update["raw_answer"] = answer
        update["final_answer"] = answer
        if error:
            update["error"] = error
    else:
        logger.warning("闲聊未生成有效内容，降级为固定问候语")
        update["raw_answer"] = CHITCHAT_FALLBACK_TEXT
        update["final_answer"] = CHITCHAT_FALLBACK_TEXT
        emit_token(config, CHITCHAT_FALLBACK_TEXT)

    logger.info("n2 闲聊回复完成: %s 字", len(update["final_answer"]))
    return {**update, **with_timing(state, NODE_NAME, started)}

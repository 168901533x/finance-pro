"""n8 流式生成：qwen-plus（temperature=0.1）逐块生成，逐块触发 on_token。"""
from __future__ import annotations

import time

from langchain_core.runnables import RunnableConfig

from config import model_config
from models import llm_client
from query_processor.nodes._common import (
    describe_error,
    emit_token,
    notify_progress,
    with_timing,
)
from query_processor.state import QueryGraphState
from tool.logger import get_logger

logger = get_logger(__name__)

NODE_NAME = "n8_generate_answer"


def run(state: QueryGraphState, config: RunnableConfig) -> dict:
    """流式生成回答并拼装为 raw_answer；生成中断时保留已生成部分并标记 error。"""
    started = time.perf_counter()
    notify_progress(config, NODE_NAME, "正在生成回答")

    parts: list[str] = []
    update: dict = {}
    try:
        stream = llm_client.chat_stream(
            state["prompt_messages"],
            model=model_config.LLM_MODEL,
            temperature=model_config.LLM_TEMPERATURE,
        )
        for delta in stream:
            parts.append(delta)
            emit_token(config, delta)
    except Exception as exc:
        error = describe_error(exc)
        logger.error("答案生成中断: %s", error)
        update["error"] = error

    raw_answer = "".join(parts)
    update["raw_answer"] = raw_answer
    logger.info("n8 生成完成: %s 字", len(raw_answer))
    return {**update, **with_timing(state, NODE_NAME, started)}

"""n1 查询改写：拉取近 HISTORY_ROUNDS 轮历史，调用 qwen-flash 做指代消解与省略补全。"""
from __future__ import annotations

import time
from typing import Any

from langchain_core.runnables import RunnableConfig

from config import base_config
from db import mongo_client
from db.mongo_client import CHAT_ROLES
from models import llm_client
from query_processor.nodes._common import (
    describe_error,
    notify_progress,
    parse_json_object,
    with_timing,
)
from query_processor.prompts import build_rewrite_messages
from query_processor.state import QueryGraphState
from tool.logger import get_logger

logger = get_logger(__name__)

NODE_NAME = "n1_query_rewrite"


def _normalize_history(messages: Any) -> list[dict[str, str]]:
    """把历史消息整理成只含 role / content 的纯数据列表（丢掉 _id、created_at 等非 JSON 字段）。"""
    normalized: list[dict[str, str]] = []
    for message in messages or []:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "").strip()
        content = str(message.get("content") or "").strip()
        if role in CHAT_ROLES and content:
            normalized.append({"role": role, "content": content})
    return normalized


def _load_history(session_id: str, user_id: Any) -> list[dict[str, str]]:
    """从 MongoDB chat_history 拉取近 HISTORY_ROUNDS 轮对话；读取失败按无历史降级（只记日志）。"""
    try:
        messages = mongo_client.get_chat_history(
            session_id, user_id, limit=base_config.HISTORY_ROUNDS * 2
        )
    except Exception as exc:
        logger.warning("读取会话历史失败，本次按无历史处理: %s", describe_error(exc))
        return []
    return _normalize_history(messages)


def _rewrite(original_query: str, history: list[dict[str, str]]) -> str:
    """调用 qwen-flash 改写；调用或解析失败时返回 None，由调用方降级为原问题。"""
    try:
        raw = llm_client.fast_complete(
            build_rewrite_messages(original_query, history), json_mode=True
        )
        rewritten = str(parse_json_object(raw).get("rewritten_query") or "").strip()
    except Exception as exc:
        logger.warning("查询改写失败，降级为原问题: %s", describe_error(exc))
        return original_query
    if not rewritten:
        logger.warning("查询改写返回空结果，降级为原问题")
        return original_query
    return rewritten


def run(state: QueryGraphState, config: RunnableConfig) -> dict:
    """无历史时跳过 LLM 直接用原问题；有历史时改写，失败降级为原问题。"""
    started = time.perf_counter()
    notify_progress(config, NODE_NAME, "正在理解问题")

    original_query = state["original_query"]
    history = state.get("history")
    if history is None:
        history = _load_history(state["session_id"], state["user_id"])
    else:
        history = _normalize_history(history)

    if not history:
        logger.info("n1 无历史对话，跳过改写")
        return {"history": [], "rewritten_query": original_query, **with_timing(state, NODE_NAME, started)}

    rewritten_query = _rewrite(original_query, history)
    logger.info("n1 改写完成: %r -> %r", original_query, rewritten_query)
    return {"history": history, "rewritten_query": rewritten_query, **with_timing(state, NODE_NAME, started)}

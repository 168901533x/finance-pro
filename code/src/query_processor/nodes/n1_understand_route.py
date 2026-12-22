"""n1 理解与路由：拉取近 HISTORY_ROUNDS 轮历史 → 多轮指代消解改写 → 规则优先 + LLM 四路意图分类。

命中 advice / out_of_scope 时当场写入固定拒答话术，由图路由直跳 n6 持久化，零检索开销。
"""
from __future__ import annotations

import time
from typing import Any, Optional

from langchain_core.runnables import RunnableConfig

from config import base_config
from db import mongo_client
from db.mongo_client import CHAT_ROLES
from models import llm_client
from query_processor.nodes._common import (
    describe_error,
    emit_token,
    get_setting,
    notify_progress,
    parse_json_object,
    with_timing,
)
from query_processor.prompts import build_intent_messages, build_rewrite_messages
from query_processor.state import QueryGraphState
from tool.constants import (
    ADVICE_KEYWORDS,
    DOC_TYPE_VALUES,
    REFUSE_ADVICE_TEXT,
    REFUSE_OUT_OF_SCOPE_TEXT,
)
from tool.logger import get_logger

logger = get_logger(__name__)

NODE_NAME = "n1_understand_route"

INTENT_VALUES: tuple[str, ...] = ("fact", "advice", "out_of_scope", "chitchat")
REFUSE_TEXTS: dict[str, str] = {
    "advice": REFUSE_ADVICE_TEXT,
    "out_of_scope": REFUSE_OUT_OF_SCOPE_TEXT,
}


def _normalize_history(messages: Any) -> list[dict[str, str]]:
    """清洗多轮会话历史：仅保留合法角色且内容非空的消息。"""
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
    """从 MongoDB 拉取当前会话近 HISTORY_ROUNDS 轮对话；读库异常时降级为空历史。"""
    try:
        messages = mongo_client.get_chat_history(
            session_id, user_id, limit=base_config.HISTORY_ROUNDS * 2
        )
    except Exception as exc:
        logger.warning("读取会话历史失败，本次按无历史处理: %s", describe_error(exc))
        return []
    return _normalize_history(messages)


def _rewrite(original_query: str, history: list[dict[str, str]]) -> str:
    """结合历史对话做指代消解与问题补全；改写失败时降级返回原问题。"""
    try:
        raw = llm_client.fast_complete(
            build_rewrite_messages(original_query, history), json_mode=True
        )
        rewritten = str(parse_json_object(raw).get("rewritten_query") or "").strip()
    except Exception as exc:
        logger.warning("查询改写失败，降级为原问题: %s", describe_error(exc))
        return original_query
    return rewritten or original_query


def _hit_advice_keyword(*texts: str) -> Optional[str]:
    """规则优先合规检查：命中投资建议/荐股/保本收益关键词立即返回命中词。"""
    for text in texts:
        for keyword in ADVICE_KEYWORDS:
            if keyword in (text or ""):
                return keyword
    return None


def _classify(rewritten_query: str) -> Optional[tuple[str, list[str]]]:
    """调用快速模型做四路意图分类并提取建议资料类型；异常时降级为 fact。"""
    try:
        raw = llm_client.fast_complete(build_intent_messages(rewritten_query), json_mode=True)
        data = parse_json_object(raw)
    except Exception as exc:
        logger.warning("意图分类失败，降级为 fact: %s", describe_error(exc))
        return None

    intent = str(data.get("intent") or "").strip().lower()
    if intent not in INTENT_VALUES:
        logger.warning("意图分类返回非法 intent: %r，降级为 fact", intent)
        return None
    raw_hint = data.get("doc_type_hint") or []
    if isinstance(raw_hint, str):
        raw_hint = [raw_hint]
    hints = [str(x).strip().lower() for x in raw_hint if str(x).strip().lower() in DOC_TYPE_VALUES]
    return intent, hints


def run(state: QueryGraphState, config: RunnableConfig) -> dict:
    """加载历史、改写问题、判定意图；命中合规/库外拒答时直接输出固定话术。"""
    started = time.perf_counter()
    notify_progress(config, NODE_NAME, "正在理解问题与识别意图")

    original_query = state["original_query"]
    history = state.get("history")
    if history is None:
        history = _load_history(state["session_id"], state["user_id"])
    else:
        history = _normalize_history(history)

    rewritten_query = _rewrite(original_query, history) if history else original_query
    if history:
        logger.info("n1 改写完成: %r -> %r", original_query, rewritten_query)

    keyword = _hit_advice_keyword(original_query, rewritten_query)
    if keyword:
        intent, hints = "advice", []
        logger.info("n1 规则命中投资建议关键词 %r，直接判 advice", keyword)
    else:
        classified = _classify(rewritten_query)
        intent, hints = classified if classified else ("fact", [])

    recall_branches = ["n3a_hybrid_search"]
    if get_setting(config, "ENABLE_HYDE"):
        recall_branches.append("n3b_hyde_search")
    if get_setting(config, "ENABLE_WEB_SEARCH"):
        recall_branches.append("n3c_web_search")

    update: dict[str, Any] = {
        "history": history,
        "rewritten_query": rewritten_query,
        "intent": intent,
        "doc_type_hint": hints,
        "recall_branches": recall_branches,
    }
    if intent in REFUSE_TEXTS:
        text = REFUSE_TEXTS[intent]
        update.update(
            final_answer=text,
            is_refused=True,
            refuse_reason=intent,
            citations=[],
        )
        emit_token(config, text)

    logger.info("n1 理解与路由完成: intent=%s, doc_type_hint=%s", intent, hints)
    return {**update, **with_timing(state, NODE_NAME, started)}

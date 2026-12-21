"""n2 意图分类：规则优先拦截投资建议，再由 qwen-flash 判定 fact / advice / out_of_scope / chitchat。"""
from __future__ import annotations

import time
from typing import Optional

from langchain_core.runnables import RunnableConfig

from models import llm_client
from query_processor.nodes._common import (
    describe_error,
    emit_token,
    notify_progress,
    parse_json_object,
    with_timing,
)
from query_processor.prompts import build_intent_messages
from query_processor.state import QueryGraphState
from tool.constants import (
    ADVICE_KEYWORDS,
    DOC_TYPE_VALUES,
    REFUSE_ADVICE_TEXT,
    REFUSE_OUT_OF_SCOPE_TEXT,
)
from tool.logger import get_logger

logger = get_logger(__name__)

NODE_NAME = "n2_intent_classify"

INTENT_VALUES: tuple[str, ...] = ("fact", "advice", "out_of_scope", "chitchat")
# 拒答意图 -> 固定话术与 refuse_reason（PRD 第 4 节）
REFUSE_TEXTS: dict[str, str] = {
    "advice": REFUSE_ADVICE_TEXT,
    "out_of_scope": REFUSE_OUT_OF_SCOPE_TEXT,
}


def _hit_advice_keyword(*texts: str) -> Optional[str]:
    """返回第一个命中的高危投资建议关键词；未命中返回 None。"""
    for text in texts:
        for keyword in ADVICE_KEYWORDS:
            if keyword in (text or ""):
                return keyword
    return None


def _classify(rewritten_query: str) -> Optional[tuple[str, list[str]]]:
    """调用 qwen-flash 分类；调用、解析或取值非法时返回 None，由调用方降级为 fact。"""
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
    """规则命中或 LLM 判为 advice / out_of_scope 时直接写入固定拒答话术，不进检索。"""
    started = time.perf_counter()
    notify_progress(config, NODE_NAME, "正在识别问题意图")

    original_query = state["original_query"]
    rewritten_query = state.get("rewritten_query") or original_query

    keyword = _hit_advice_keyword(original_query, rewritten_query)
    if keyword:
        intent, hints = "advice", []
        logger.info("n2 规则命中投资建议关键词 %r，直接判 advice", keyword)
    else:
        classified = _classify(rewritten_query)
        intent, hints = classified if classified else ("fact", [])

    update: dict = {"intent": intent, "doc_type_hint": hints}
    if intent in REFUSE_TEXTS:
        text = REFUSE_TEXTS[intent]
        update.update(
            final_answer=text,
            is_refused=True,
            refuse_reason=intent,
            citations=[],
        )
        emit_token(config, text)  # 固定话术也走增量回调，保证流式展示与最终文本一致
    logger.info("n2 意图分类完成: intent=%s, doc_type_hint=%s", intent, hints)
    return {**update, **with_timing(state, NODE_NAME, started)}

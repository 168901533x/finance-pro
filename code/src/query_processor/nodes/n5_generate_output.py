"""n5 生成与后处理：字符预算控制 + 组装引用 Prompt → qwen-plus 流式生成 → 引用/图表/风险提示后处理。"""
from __future__ import annotations

import re
import time
from typing import Any

from langchain_core.runnables import RunnableConfig

from config import base_config, model_config
from models import llm_client
from query_processor.nodes._common import (
    describe_error,
    emit_token,
    get_setting,
    notify_progress,
    with_timing,
)
from query_processor.prompts import build_answer_messages
from query_processor.state import QueryGraphState
from tool.constants import RISK_WARNING_TEXT
from tool.logger import get_logger

logger = get_logger(__name__)

NODE_NAME = "n5_generate_output"

SNIPPET_MAX_CHARS = 200
RISK_DOC_TYPES: tuple[str, ...] = ("fund", "risk")
FUND_TOPIC_KEYWORDS: tuple[str, ...] = (
    "基金", "理财", "ETF", "QDII", "货基", "债基", "FOF", "申购", "赎回", "定投",
)

_CITATION_GROUP_RE = re.compile(r"\[(\d+(?:\s*[,，、]\s*\d+)*)\]")
_CITATION_SPLIT_RE = re.compile(r"[,，、]")
_DATE_RE = re.compile(r"\d{4}-\d{1,2}-\d{1,2}|\d{4}年\d{1,2}月(?:\d{1,2}日)?")
_NUMBER_RE = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?%?")
_LIST_MARK_RE = re.compile(r"(?m)^\s*\d+[.、)）]\s*")
_IMG_URL_RE = re.compile(r"/api/images/[0-9a-fA-F]{32}/[A-Za-z0-9._\-]+")
_IMG_MD_RE = re.compile(r"!\[[^\]]*\]\(/api/images/[0-9a-fA-F]{32}/[A-Za-z0-9._\-]+\)\s*")


def _cited_numbers(answer: str, total: int) -> list[int]:
    """从回答正文中解析所有合法的引用角标编号（支持 [1] 及 [1,2] / [1、2] 组合）。"""
    cited: list[int] = []
    for group in _CITATION_GROUP_RE.findall(answer or ""):
        for part in _CITATION_SPLIT_RE.split(group):
            n = int(part.strip())
            if 1 <= n <= total and n not in cited:
                cited.append(n)
    return cited


def _build_citations(chunks: list[dict[str, Any]], cited: list[int]) -> list[dict[str, Any]]:
    """构建前端引用卡片数据：提取来源元信息、纯文本摘要及关联图表 URL。"""
    numbers = cited or list(range(1, len(chunks) + 1))
    citations: list[dict[str, Any]] = []
    for n in numbers:
        chunk = chunks[n - 1]
        content = str(chunk.get("content") or "").strip()
        images = list(dict.fromkeys(_IMG_URL_RE.findall(content)))
        clean_preview = _IMG_MD_RE.sub("", content).strip()
        snippet = clean_preview[:SNIPPET_MAX_CHARS] + ("…" if len(clean_preview) > SNIPPET_MAX_CHARS else "")
        citations.append(
            {
                "n": n,
                "file_title": str(chunk.get("file_title") or ""),
                "section_path": str(chunk.get("section_path") or ""),
                "effective_date": str(chunk.get("effective_date") or ""),
                "doc_type": str(chunk.get("doc_type") or ""),
                "snippet": snippet,
                "images": images,
            }
        )
    return citations


def _needs_risk_warning(state: QueryGraphState, cited_chunks: list[dict[str, Any]], answer: str) -> bool:
    """判断本轮回答是否涉及基金/理财/风险揭示类内容，决定是否追加金融风险提示语。"""
    if any(chunk.get("doc_type") in RISK_DOC_TYPES for chunk in cited_chunks):
        return True
    text = "\n".join(
        [str(state.get("original_query") or ""), str(state.get("rewritten_query") or ""), answer]
    ).upper()
    return any(keyword.upper() in text for keyword in FUND_TOPIC_KEYWORDS)


def _check_numbers(answer: str, chunks: list[dict[str, Any]]) -> list[str]:
    """回答后置数字核验：检查回答中出现的数值是否能在引用原文中找到，未命中则记录告警。"""
    source = "\n".join(
        f"{c.get('content') or ''}\n{c.get('effective_date') or ''}\n{c.get('file_title') or ''}"
        for c in chunks
    )
    cleaned = _CITATION_GROUP_RE.sub("", answer or "")
    cleaned = _LIST_MARK_RE.sub("", cleaned)
    warnings: list[str] = []
    for token in dict.fromkeys(_NUMBER_RE.findall(_DATE_RE.sub("", cleaned))):
        if token.replace(",", "") not in source.replace(",", ""):
            warnings.append(f"回答中的数字 {token} 未在引用原文中直接出现")
    return warnings


def run(state: QueryGraphState, config: RunnableConfig) -> dict:
    """按字符预算拼装 Prompt → qwen-plus 流式生成 → 提取引用/图表原图并追加风险提示。"""
    started = time.perf_counter()
    notify_progress(config, NODE_NAME, "正在生成带引用回答")

    query = state.get("rewritten_query") or state["original_query"]
    chunks = state.get("reranked_chunks") or []
    history = state.get("history") or []

    messages = build_answer_messages(
        query, chunks, history, max_context_chars=base_config.MAX_CONTEXT_CHARS
    )

    parts: list[str] = []
    error = ""
    try:
        for delta in llm_client.chat_stream(
            messages,
            model=model_config.LLM_MODEL,
            temperature=model_config.LLM_TEMPERATURE,
        ):
            parts.append(delta)
            emit_token(config, delta)
    except Exception as exc:
        error = describe_error(exc)
        logger.error("n5 流式生成中断: %s", error)

    raw_answer = "".join(parts)
    if not raw_answer.strip() and not error:
        error = "ModelError: 生成结果为空"

    cited = _cited_numbers(raw_answer, len(chunks))
    citations = _build_citations(chunks, cited)
    cited_chunks = [chunks[n - 1] for n in cited] if cited else chunks

    final_answer = raw_answer.strip()
    if final_answer and _needs_risk_warning(state, cited_chunks, final_answer):
        if RISK_WARNING_TEXT not in final_answer:
            suffix = f"\n\n{RISK_WARNING_TEXT}"
            final_answer += suffix
            emit_token(config, suffix)

    warnings = _check_numbers(raw_answer, chunks) if (final_answer and get_setting(config, "ENABLE_ANSWER_CHECK")) else []

    update: dict[str, Any] = {
        "prompt_messages": messages,
        "raw_answer": raw_answer,
        "final_answer": final_answer,
        "citations": citations,
        "check_warnings": warnings,
    }
    if error:
        update["error"] = error

    logger.info("n5 生成与后处理完成: %s 字，引用 %s 条", len(final_answer), len(citations))
    return {**update, **with_timing(state, NODE_NAME, started)}

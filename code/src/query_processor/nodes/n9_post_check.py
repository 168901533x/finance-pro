"""n9 后校验与后处理：整理结构化引用、基金 / 理财类追加风险提示（R7）、可选的数字后校验（P1）。"""
from __future__ import annotations

import re
import time
from typing import Any

from langchain_core.runnables import RunnableConfig

from query_processor.nodes._common import (
    emit_token,
    get_setting,
    notify_progress,
    with_timing,
)
from query_processor.state import QueryGraphState
from tool.constants import RISK_WARNING_TEXT
from tool.logger import get_logger

logger = get_logger(__name__)

NODE_NAME = "n9_post_check"

SNIPPET_MAX_CHARS = 200  # 引用预览长度
RISK_DOC_TYPES: tuple[str, ...] = ("fund", "risk")  # 命中即追加风险提示的资料类型
# 问题或回答涉及基金、理财产品时追加风险提示（R7）
FUND_TOPIC_KEYWORDS: tuple[str, ...] = (
    "基金", "理财", "ETF", "QDII", "货基", "债基", "FOF", "申购", "赎回", "定投",
)

_CITATION_GROUP_RE = re.compile(r"\[(\d+(?:\s*[,，、]\s*\d+)*)\]")  # [1]、[1,2]、[1、2]
_CITATION_SPLIT_RE = re.compile(r"[,，、]")
_DATE_RE = re.compile(r"\d{4}-\d{1,2}-\d{1,2}|\d{4}年\d{1,2}月(?:\d{1,2}日)?")
_NUMBER_RE = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?%?")
_LIST_MARK_RE = re.compile(r"(?m)^\s*\d+[.、)）]\s*")
_IMG_URL_RE = re.compile(r"/api/images/[0-9a-fA-F]{32}/[A-Za-z0-9._\-]+")
_IMG_MD_RE = re.compile(r"!\[[^\]]*\]\(/api/images/[0-9a-fA-F]{32}/[A-Za-z0-9._\-]+\)\s*")


def _cited_numbers(answer: str, total: int) -> list[int]:
    """按首次出现顺序提取回答中实际引用的编号（1 ~ total），去重。"""
    cited: list[int] = []
    for group in _CITATION_GROUP_RE.findall(answer or ""):
        for part in _CITATION_SPLIT_RE.split(group):
            n = int(part.strip())
            if 1 <= n <= total and n not in cited:
                cited.append(n)
    return cited


def _build_citations(chunks: list[dict[str, Any]], cited: list[int]) -> list[dict[str, Any]]:
    """输出结构化引用；正则没匹配到任何 [n] 时回退保留全部传入切片。"""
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
    """命中切片为基金 / 风险类，或问题、回答涉及基金、理财产品时返回 True。"""
    if any(chunk.get("doc_type") in RISK_DOC_TYPES for chunk in cited_chunks):
        return True
    text = "\n".join(
        [
            str(state.get("original_query") or ""),
            str(state.get("rewritten_query") or ""),
            answer,
        ]
    ).upper()
    return any(keyword.upper() in text for keyword in FUND_TOPIC_KEYWORDS)


def _date_forms(token: str) -> list[str]:
    """把“2024年12月15日”展开成原文可能出现的写法（2024-12-15 / 2024年12月15日）。"""
    match = re.fullmatch(r"(\d{4})年(\d{1,2})月(?:(\d{1,2})日)?", token)
    if not match:
        return [token]
    year, month, day = match.groups()
    forms = [token, f"{year}-{int(month):02d}"]
    if day:
        forms.append(f"{year}-{int(month):02d}-{int(day):02d}")
    return forms


def _check_numbers(answer: str, cited_chunks: list[dict[str, Any]]) -> list[str]:
    """提取回答中的日期 / 数字 / 百分比，核对是否出现在引用资料（正文与生效日期）里；未匹配项只告警，不重生成。"""
    text = _LIST_MARK_RE.sub("", _CITATION_GROUP_RE.sub(" ", answer or ""))
    source = " ".join(
        [str(chunk.get("content") or "") for chunk in cited_chunks]
        + [str(chunk.get("effective_date") or "") for chunk in cited_chunks]
    ).replace(",", "")
    # 先整体取日期，再取其余数字，避免把日期拆成三个孤立数字
    tokens = [match.group(0) for match in _DATE_RE.finditer(text)]
    tokens += _NUMBER_RE.findall(_DATE_RE.sub(" ", text))
    warnings: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        normalized = token.replace(",", "")
        if normalized in seen:
            continue
        seen.add(normalized)
        if not any(form in source for form in _date_forms(normalized)):
            warnings.append(f"回答中的数字“{token}”未在引用资料中找到")
    return warnings


def run(state: QueryGraphState, config: RunnableConfig) -> dict:
    """生成 final_answer、citations 与 check_warnings。"""
    started = time.perf_counter()
    notify_progress(config, NODE_NAME, "正在核对引用与风险提示")

    chunks = state.get("reranked_chunks") or []
    raw_answer = str(state.get("raw_answer") or "")

    cited = _cited_numbers(raw_answer, len(chunks))
    citations = _build_citations(chunks, cited)
    cited_chunks = [chunks[c["n"] - 1] for c in citations]

    final_answer = raw_answer.rstrip()
    if _needs_risk_warning(state, cited_chunks, raw_answer) and RISK_WARNING_TEXT not in raw_answer:
        suffix = "\n\n" + RISK_WARNING_TEXT
        final_answer += suffix
        emit_token(config, suffix)  # 同步推送，保证流式展示与最终文本一致

    check_warnings: list[str] = []
    if get_setting(config, "ENABLE_ANSWER_CHECK"):
        check_warnings = _check_numbers(raw_answer, cited_chunks)

    logger.info(
        "n9 后处理完成: 引用 %s 条（回答标注 %s 个），风险提示=%s，告警 %s 条",
        len(citations),
        len(cited),
        final_answer != raw_answer.rstrip(),
        len(check_warnings),
    )
    return {
        "final_answer": final_answer,
        "citations": citations,
        "check_warnings": check_warnings,
        **with_timing(state, NODE_NAME, started),
    }

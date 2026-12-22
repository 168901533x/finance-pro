"""n3c 博查联网搜索兜底（可选扩展路，ENABLE_WEB_SEARCH 默认关闭）：调用博查 Web Search API 补充外部资料。"""
from __future__ import annotations

import time
from typing import Any

import requests
from langchain_core.runnables import RunnableConfig

from config import base_config, model_config
from query_processor.nodes._common import (
    describe_error,
    get_setting,
    notify_progress,
    with_timing,
)
from query_processor.state import QueryGraphState
from tool.logger import get_logger

logger = get_logger(__name__)

NODE_NAME = "n3c_web_search"
HTTP_TIMEOUT_SEC = 10


def _search_bocha(query: str, count: int) -> list[dict[str, Any]]:
    """调用博查 Web Search v1 API，返回标准化切片列表。"""
    headers = {
        "Authorization": f"Bearer {model_config.BOCHA_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "query": query,
        "summary": True,
        "count": count,
    }
    resp = requests.post(
        model_config.BOCHA_SEARCH_URL,
        headers=headers,
        json=payload,
        timeout=HTTP_TIMEOUT_SEC,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"博查搜索 HTTP {resp.status_code}: {resp.text[:200]}")

    body = resp.json()
    data = body.get("data") or {}
    pages = (data.get("webPages") or {}).get("value") or []

    chunks: list[dict[str, Any]] = []
    for idx, item in enumerate(pages, start=1):
        content = str(item.get("summary") or item.get("snippet") or "").strip()
        if not content:
            continue
        title = str(item.get("name") or "联网搜索结果").strip()
        url = str(item.get("url") or "").strip()
        site = str(item.get("siteName") or "博查联网搜索").strip()
        pub_date = str(item.get("datePublished") or "")[:10]
        chunks.append(
            {
                "chunk_id": f"web_{idx}_{hash(url) & 0xFFFFFFFF}",
                "doc_id": f"web_{idx}",
                "file_title": title,
                "doc_type": "web",
                "section_path": url or site,
                "source_org": site,
                "effective_date": pub_date,
                "content": content,
                "embed_text": f"【{title}】{content}",
                "status": "effective",
                "score": 0.0,
            }
        )
    return chunks


def run(state: QueryGraphState, config: RunnableConfig) -> dict:
    """ENABLE_WEB_SEARCH=True 时调用博查联网搜索；未配 Key 或调用异常时降级返回空，不阻塞主路。"""
    started = time.perf_counter()
    if not get_setting(config, "ENABLE_WEB_SEARCH"):
        return {"web_chunks": [], **with_timing(state, NODE_NAME, started)}

    if not model_config.BOCHA_API_KEY:
        logger.warning("n3c ENABLE_WEB_SEARCH=True 但 BOCHA_API_KEY 未配置，已跳过联网搜索")
        return {"web_chunks": [], **with_timing(state, NODE_NAME, started)}

    notify_progress(config, NODE_NAME, "正在博查联网搜索")
    query = state.get("rewritten_query") or state["original_query"]
    try:
        chunks = _search_bocha(query, count=base_config.WEB_SEARCH_TOPK)
    except Exception as exc:
        logger.warning("n3c 博查联网搜索失败（已降级跳过）: %s", describe_error(exc))
        return {"web_chunks": [], **with_timing(state, NODE_NAME, started)}

    logger.info("n3c 博查联网搜索完成: 命中 %s 条", len(chunks))
    return {"web_chunks": chunks, **with_timing(state, NODE_NAME, started)}

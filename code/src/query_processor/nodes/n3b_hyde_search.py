"""n3b HyDE 假设文档检索（可选扩展路，ENABLE_HYDE 默认关闭）：先生成假设答案再做混合检索。"""
from __future__ import annotations

import time
from typing import Optional

from langchain_core.runnables import RunnableConfig

from db import milvus_client, mongo_client
from models import embedder, llm_client
from query_processor.nodes._common import (
    describe_error,
    get_setting,
    notify_progress,
    with_timing,
)
from query_processor.prompts import build_hyde_messages
from query_processor.state import QueryGraphState
from tool.logger import get_logger

logger = get_logger(__name__)

NODE_NAME = "n3b_hyde_search"


def run(state: QueryGraphState, config: RunnableConfig) -> dict:
    """ENABLE_HYDE=True 时用 qwen-flash 生成假设答案并用 bge-m3 检索；失败降级返回空，不阻塞主路。"""
    started = time.perf_counter()
    if not get_setting(config, "ENABLE_HYDE"):
        return {"hyde_doc": "", "hyde_chunks": [], **with_timing(state, NODE_NAME, started)}

    notify_progress(config, NODE_NAME, "正在生成假设文档并检索")
    query = state.get("rewritten_query") or state["original_query"]
    enable_sparse = get_setting(config, "ENABLE_SPARSE")
    enable_status_filter = get_setting(config, "ENABLE_STATUS_FILTER")

    try:
        hyde_doc = llm_client.fast_complete(build_hyde_messages(query), temperature=0.2).strip()
        if not hyde_doc:
            return {"hyde_doc": "", "hyde_chunks": [], **with_timing(state, NODE_NAME, started)}

        effective_doc_ids: Optional[list[str]] = None
        if enable_status_filter:
            effective_doc_ids = mongo_client.get_effective_doc_ids()
            if not effective_doc_ids:
                return {"hyde_doc": hyde_doc, "hyde_chunks": [], **with_timing(state, NODE_NAME, started)}

        dense_vec, sparse_vec = embedder.encode_query(hyde_doc)
        chunks = milvus_client.hybrid_search(
            dense_vec,
            sparse_vec if enable_sparse else None,
            effective_doc_ids,
            doc_type_filter=None,
            enable_sparse=enable_sparse,
        )
    except Exception as exc:
        logger.warning("n3b HyDE 检索失败（已降级跳过）: %s", describe_error(exc))
        return {"hyde_doc": "", "hyde_chunks": [], **with_timing(state, NODE_NAME, started)}

    logger.info("n3b HyDE 检索完成: 假设答案 %s 字，候选 %s 条", len(hyde_doc), len(chunks))
    return {"hyde_doc": hyde_doc, "hyde_chunks": chunks, **with_timing(state, NODE_NAME, started)}

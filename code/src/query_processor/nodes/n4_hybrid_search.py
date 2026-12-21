"""n4 混合检索：MongoDB 有效 doc_id 时效过滤 + 本地 bge-m3 编码 + Milvus 稠密 / 稀疏 RRF 融合。"""
from __future__ import annotations

import time
from typing import Optional

from langchain_core.runnables import RunnableConfig

from db import milvus_client, mongo_client
from models import embedder
from query_processor.nodes._common import (
    describe_error,
    get_setting,
    notify_progress,
    with_timing,
)
from query_processor.state import QueryGraphState
from tool.logger import get_logger

logger = get_logger(__name__)

NODE_NAME = "n4_hybrid_search"


def run(state: QueryGraphState, config: RunnableConfig) -> dict:
    """检索候选切片；失败时标记 error 并返回空候选（由图路由到 n10，不静默吞错）。

    doc_type_hint 只记录不做硬过滤，避免误过滤拉低 Recall@5。
    """
    started = time.perf_counter()
    notify_progress(config, NODE_NAME, "正在检索知识库")

    query = state.get("rewritten_query") or state["original_query"]
    enable_sparse = get_setting(config, "ENABLE_SPARSE")
    enable_status_filter = get_setting(config, "ENABLE_STATUS_FILTER")

    try:
        effective_doc_ids: Optional[list[str]] = None
        if enable_status_filter:
            effective_doc_ids = mongo_client.get_effective_doc_ids()
            if not effective_doc_ids:
                logger.warning("MongoDB 中没有 status=effective 的文档，检索返回空")
                return {"retrieved_chunks": [], **with_timing(state, NODE_NAME, started)}

        dense_vec, sparse_vec = embedder.encode_query(query)
        chunks = milvus_client.hybrid_search(
            dense_vec,
            sparse_vec if enable_sparse else None,
            effective_doc_ids,
            doc_type_filter=None,
            enable_sparse=enable_sparse,
        )
    except Exception as exc:
        error = describe_error(exc)
        logger.error("混合检索失败: %s", error)
        return {"retrieved_chunks": [], "error": error, **with_timing(state, NODE_NAME, started)}

    logger.info(
        "n4 检索完成: %s，候选 %s 条，时效过滤=%s",
        "稠密+稀疏 RRF" if enable_sparse else "纯稠密",
        len(chunks),
        "开" if enable_status_filter else "关",
    )
    return {"retrieved_chunks": chunks, **with_timing(state, NODE_NAME, started)}

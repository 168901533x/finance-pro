"""n6 向量化：用本地 bge-m3 为每条切片生成稠密向量与稀疏向量。"""
from __future__ import annotations

from import_processor.state import ImportGraphState
from models import embedder
from tool.logger import get_logger

logger = get_logger(__name__)

EMBED_GROUP_SIZE = 64  # 每次送入模型的切片数上限，控制显存峰值


def run(state: ImportGraphState) -> dict:
    """对 embed_text 批量编码，把 dense_vector / sparse_vector 写回每条切片。"""
    chunks = state.get("chunks") or []
    if not chunks:
        return {}

    for start in range(0, len(chunks), EMBED_GROUP_SIZE):
        group = chunks[start:start + EMBED_GROUP_SIZE]
        result = embedder.encode_texts([c["embed_text"] for c in group])
        for chunk, dense, sparse in zip(group, result["dense"], result["sparse"]):
            chunk["dense_vector"] = dense
            chunk["sparse_vector"] = sparse

    logger.info("n6 向量化完成: %s 块", len(chunks))
    return {"chunks": chunks}

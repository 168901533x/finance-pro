"""n7 入库：确保集合就绪 → 按 file_md5 删旧（幂等）→ 写入新切片 → 回写 chunk_id 并更新 documents。"""
from __future__ import annotations

from db import milvus_client, mongo_client
from import_processor.state import ImportGraphState
from tool.logger import get_logger

logger = get_logger(__name__)

EMBED_DIM = 1024  # bge-m3 稠密向量维度


def run(state: ImportGraphState) -> dict:
    """把切片写入 fin_chunks；同一文件重复导入时先删旧再写入，documents 标记为 done。"""
    chunks = state.get("chunks") or []
    file_md5, doc_id = state["file_md5"], state["doc_id"]

    milvus_client.ensure_chunks_collection(dim=EMBED_DIM)
    deleted = milvus_client.delete_by_file_md5(file_md5)
    ids = milvus_client.insert_chunks(chunks)
    for chunk, chunk_id in zip(chunks, ids):
        chunk["chunk_id"] = chunk_id

    mongo_client.upsert_document(
        {"doc_id": doc_id, "chunk_count": len(ids), "import_status": "done", "error": ""}
    )
    logger.info(
        "n7 入库完成: %s, 删除旧切片 %s 条, 写入 %s 条",
        state["file_title"],
        deleted,
        len(ids),
    )
    return {"chunks": chunks, "inserted_count": len(ids)}

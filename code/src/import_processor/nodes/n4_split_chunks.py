"""n4 差异化切分：按 doc_type 切块，补齐 Milvus 所需标量字段并做长度安全截断。"""
from __future__ import annotations

import re
from typing import Any

from config.milvus_config import CHUNKS_COLLECTION
from db import milvus_client
from import_processor.splitters import split_document
from import_processor.state import ImportGraphState
from tool.exceptions import ParseError
from tool.logger import get_logger

logger = get_logger(__name__)

# 向量化前剥离 Markdown 图片 URL（保留 content 里的原链接与图表摘要），防止 32 位 md5 路径污染稀疏向量
_IMG_LINK_RE = re.compile(r"!\[[^\]]*\]\([^)]+\)\s*")

# fin_chunks 中 VARCHAR 字段的长度上限（按 UTF-8 字节计，宁可多截也不报错）
_FIELD_MAX_BYTES = {
    "content": 65535,
    "embed_text": 65535,
    "doc_id": 64,
    "file_md5": 32,
    "file_title": 256,
    "doc_type": 32,
    "section_path": 512,
    "status": 16,
    "effective_date": 10,
    "source_org": 128,
}


def _truncate(text: str, max_bytes: int) -> str:
    """按 UTF-8 字节上限安全截断字符串，防止超长写入 Milvus VARCHAR 字段报错。"""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def _has_field(field_name: str) -> bool:
    """检查 fin_chunks 集合是否包含某字段（用于可选字段 entity_names）。"""
    try:
        client = milvus_client.get_client()
        if not client.has_collection(CHUNKS_COLLECTION):
            return False
        return any(f["name"] == field_name for f in client.describe_collection(CHUNKS_COLLECTION)["fields"])
    except Exception as exc:
        logger.warning("读取 %s 表结构失败，按不含 %s 处理: %s", CHUNKS_COLLECTION, field_name, exc)
        return False


def run(state: ImportGraphState) -> dict:
    """切分清洗后的正文，为每条切片补齐 doc_id / file_md5 / file_title / doc_type / status 等标量字段。"""
    doc_type = state["doc_type"]
    chunks: list[dict[str, Any]] = split_document(state["clean_md"], doc_type, state["file_title"])
    if not chunks:
        raise ParseError(f"切分结果为空: {state['file_title']}")

    meta = state.get("meta") or {}
    with_entity_names = _has_field("entity_names")
    for chunk in chunks:
        chunk.update(
            {
                "doc_id": state["doc_id"],
                "file_md5": state["file_md5"],
                "file_title": state["file_title"],
                "doc_type": doc_type,
                "status": meta.get("status", ""),
                "effective_date": meta.get("effective_date", ""),
                "source_org": meta.get("source_org", ""),
            }
        )
        if with_entity_names:
            chunk["entity_names"] = []
        if chunk.get("embed_text"):
            chunk["embed_text"] = _IMG_LINK_RE.sub("", str(chunk["embed_text"])).strip()
        for field, limit in _FIELD_MAX_BYTES.items():
            chunk[field] = _truncate(str(chunk.get(field, "")), limit)

    logger.info("n4 切分完成: %s -> %s 块", state["file_title"], len(chunks))
    return {"chunks": chunks}

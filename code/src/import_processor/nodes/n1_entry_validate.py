"""n1 入口校验：校验文件、计算 MD5、原文件上传 MinIO、登记 MongoDB documents。"""
from __future__ import annotations

import hashlib
from pathlib import Path

from db import minio_client, mongo_client
from import_processor.state import ImportGraphState
from tool.exceptions import ParseError
from tool.logger import get_logger

logger = get_logger(__name__)

SUPPORTED_EXTS = (".pdf", ".docx", ".md", ".txt")
MAX_FILE_SIZE_BYTES = 50 * 1024 * 1024  # 50MB


def _file_md5(path: Path) -> str:
    """按 1MB 分块流式计算文件 MD5，用于文档幂等去重与版本覆盖。"""
    digest = hashlib.md5()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def run(state: ImportGraphState) -> dict:
    """校验文件存在、扩展名与大小；上传原文件到 MinIO；写入或更新 documents 初始记录。"""
    file_path = state.get("file_path") or ""
    path = Path(file_path)
    if not path.is_file():
        raise ParseError(f"文件不存在: {file_path}")
    file_ext = path.suffix.lower()
    if file_ext not in SUPPORTED_EXTS:
        raise ParseError(f"不支持的文件格式: {file_ext or '无扩展名'}（支持 {' / '.join(SUPPORTED_EXTS)}）")
    size = path.stat().st_size
    if size > MAX_FILE_SIZE_BYTES:
        raise ParseError(f"文件过大: {size / 1024 / 1024:.1f}MB，超过 50MB 上限")

    file_title = path.stem
    file_md5 = _file_md5(path)
    doc_id = file_md5
    raw_key = f"raw/{file_md5}{file_ext}"

    minio_client.ensure_bucket()
    minio_client.upload_file(raw_key, str(path))
    mongo_client.upsert_document(
        {
            "doc_id": doc_id,
            "file_title": file_title,
            "file_md5": file_md5,
            "file_ext": file_ext,
            "minio_key": raw_key,
            "import_status": "processing",
            "error": "",
        }
    )
    logger.info("n1 入口校验通过: %s (%s, %s bytes), doc_id=%s", file_title, file_ext, size, doc_id)
    return {
        "file_title": file_title,
        "file_ext": file_ext,
        "file_md5": file_md5,
        "doc_id": doc_id,
        "minio_raw_key": raw_key,
    }

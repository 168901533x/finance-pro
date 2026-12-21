"""n2 解析转 MD：优先复用本地缓存，否则调用 MinerU / python-docx / 直读，并把 MD 上传 MinIO。"""
from __future__ import annotations

from pathlib import Path

from config import base_config
from db import minio_client
from import_processor.state import ImportGraphState
from models import mineru_parser
from tool.exceptions import ParseError
from tool.logger import get_logger

logger = get_logger(__name__)


def _cache_dir() -> Path:
    """本地解析缓存目录：<项目根>/资料/processed。"""
    return Path(base_config.CODE_DIR).parent / "资料" / "processed"


def run(state: ImportGraphState) -> dict:
    """把源文件解析为 Markdown。

    未设置 force_reparse 且缓存 资料/processed/{file_md5}.md 非空时直接复用，避免重复消耗 MinerU 额度；
    否则重新解析并覆盖缓存。解析结果始终上传到 MinIO 的 md/{file_md5}.md。
    """
    file_path, file_md5 = state["file_path"], state["file_md5"]
    cache_path = _cache_dir() / f"{file_md5}.md"
    raw_md = ""

    if not state.get("force_reparse") and cache_path.is_file():
        try:
            cached = cache_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning("解析缓存不可用，将重新解析: %s", exc)
        else:
            if cached.strip():
                raw_md = cached
                logger.info("n2 复用本地解析缓存: %s", cache_path.name)

    if not raw_md:
        raw_md = mineru_parser.parse_file_to_md(file_path)
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(raw_md, encoding="utf-8")
        except OSError as exc:
            logger.warning("解析缓存写入失败（不影响导入）: %s", exc)

    if not raw_md.strip():
        raise ParseError(f"解析结果为空: {file_path}")

    md_key = f"md/{file_md5}.md"
    minio_client.upload_text(md_key, raw_md)
    logger.info("n2 解析完成: %s, %s 字", Path(file_path).name, len(raw_md))
    return {"raw_md": raw_md, "minio_md_key": md_key}

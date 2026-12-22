"""n2b 图表上传与识别：过滤小图标 → 上传 MinIO → 规范图片链接 → 结合上下文调 Qwen-VL 生成图表摘要。

无图片文档 0ms 直接跳过；单张 VL 识别失败降级跳过摘要，不阻塞导入主链路。
"""
from __future__ import annotations

import mimetypes
import re
from pathlib import PurePosixPath

from config import base_config
from db import minio_client, mongo_client
from import_processor.state import ImportGraphState
from models import llm_client
from tool.logger import get_logger

logger = get_logger(__name__)

MIN_IMAGE_BYTES = 5 * 1024  # 小于 5KB 视为装饰图标/分割线，跳过
CONTEXT_WINDOW_CHARS = 300  # 传给 VLM 的前后文窗口长度

_MD_IMG_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$", re.MULTILINE)
_SAFE_IMG_NAME_RE = re.compile(r"[^A-Za-z0-9._\-]")


def _safe_img_name(raw_name: str, fallback_idx: int) -> str:
    """清洗图片文件名：去除路径前缀和非法字符，确保可安全用于 MinIO 对象键与 URL。"""
    name = PurePosixPath(raw_name).name
    cleaned = _SAFE_IMG_NAME_RE.sub("_", name).strip(" .")
    if not cleaned or "." not in cleaned:
        return f"img_{fallback_idx}.png"
    return cleaned[:100]


def _nearest_heading(text_before: str) -> str:
    """从图片位置向上回溯最近的 Markdown 标题。"""
    matches = list(_HEADING_RE.finditer(text_before))
    return matches[-1].group(1).strip() if matches else ""


def _build_context_hint(raw_md: str, start: int, end: int, file_title: str) -> str:
    """组装 3 层上下文：文档标题 + 最近章节标题 + 前后各 300 字纯文本。"""
    before_full = raw_md[:start]
    heading = _nearest_heading(before_full)

    before_clean = _MD_IMG_RE.sub("", before_full).strip()
    after_clean = _MD_IMG_RE.sub("", raw_md[end:]).strip()
    before_snippet = before_clean[-CONTEXT_WINDOW_CHARS:] if before_clean else ""
    after_snippet = after_clean[:CONTEXT_WINDOW_CHARS] if after_clean else ""

    parts = [f"文档标题：{file_title}"]
    if heading:
        parts.append(f"当前章节：{heading}")
    if before_snippet:
        parts.append(f"图前上下文：{before_snippet}")
    if after_snippet:
        parts.append(f"图后上下文：{after_snippet}")
    return "\n".join(parts)


def run(state: ImportGraphState) -> dict:
    """处理文档中的图片：上传 MinIO、替换为规范 `/api/images/{md5}/{name}` 链接、注入结合上下文的图表摘要。"""
    raw_md = state.get("raw_md") or ""
    extracted = state.get("extracted_images") or {}
    file_md5 = state["file_md5"]
    doc_id = state["doc_id"]
    file_title = state.get("file_title") or ""

    matches = list(_MD_IMG_RE.finditer(raw_md))
    if not matches or not extracted:
        mongo_client.upsert_document({"doc_id": doc_id, "image_count": 0, "image_keys": []})
        return {"image_keys": []}

    minio_client.ensure_bucket()
    uploaded_keys: list[str] = []
    uploaded_map: dict[str, str] = {}  # 安全图片名 -> 规范访问链接（避免同图重复上传）
    caption_cache: dict[str, tuple[bool, str]] = {}  # 安全图片名 -> (是否判定为Logo跳过, 图表摘要)
    caption_count = 0

    out_parts: list[str] = []
    cursor = 0
    for idx, match in enumerate(matches, start=1):
        out_parts.append(raw_md[cursor:match.start()])
        cursor = match.end()

        alt = (match.group(1) or "").strip()
        src = (match.group(2) or "").strip()
        # 已经是规范链接则保持原样
        if src.startswith("/api/images/") or src.startswith(("http://", "https://")):
            out_parts.append(match.group(0))
            continue

        orig_name = PurePosixPath(src).name
        blob = extracted.get(orig_name) or extracted.get(src)
        if not blob:
            logger.warning("n2b 未找到图片字节，移除失效引用: %s", src)
            continue
        if len(blob) < MIN_IMAGE_BYTES:
            logger.info("n2b 跳过小图标 (%s, %s bytes)", orig_name, len(blob))
            continue

        safe_name = _safe_img_name(orig_name, idx)
        mime_type = mimetypes.guess_type(safe_name)[0] or "image/jpeg"
        minio_key = f"images/{file_md5}/{safe_name}"
        canonical_url = f"/api/images/{file_md5}/{safe_name}"

        caption = ""
        if base_config.ENABLE_IMAGE_CAPTION:
            if safe_name in caption_cache:
                skipped, caption = caption_cache[safe_name]
                if skipped:
                    continue
            else:
                context_hint = _build_context_hint(raw_md, match.start(), match.end(), file_title)
                try:
                    caption = llm_client.describe_image(blob, mime_type=mime_type, context_hint=context_hint)
                except Exception as exc:
                    logger.warning("n2b 图表识别失败（降级保留原图链接）(%s): %s", safe_name, exc)
                    caption = ""
                else:
                    if not caption:
                        # VLM 判定为纯 Logo/装饰图（SKIP）：不上传、不污染切片
                        caption_cache[safe_name] = (True, "")
                        logger.info("n2b VLM 判定为装饰图/Logo，已跳过: %s", safe_name)
                        continue
                    caption_cache[safe_name] = (False, caption)

        if safe_name not in uploaded_map:
            minio_client.upload_bytes(minio_key, blob, content_type=mime_type)
            uploaded_map[safe_name] = canonical_url
            uploaded_keys.append(minio_key)

        label = alt or "图表"
        if caption:
            caption_count += 1
            replacement = f"\n\n![{label}]({canonical_url})\n> [图表摘要] {caption}\n\n"
        else:
            replacement = f"\n\n![{label}]({canonical_url})\n\n"
        out_parts.append(replacement)

    out_parts.append(raw_md[cursor:])
    updated_md = "".join(out_parts)

    # 更新 MinIO md/{file_md5}.md 与 MongoDB 台账中的图片信息
    md_key = state.get("minio_md_key") or f"md/{file_md5}.md"
    minio_client.upload_text(md_key, updated_md)
    mongo_client.upsert_document(
        {
            "doc_id": doc_id,
            "image_count": len(uploaded_keys),
            "image_keys": uploaded_keys,
        }
    )
    logger.info(
        "n2b 图表处理完成: %s -> 上传 %s 张, 生成摘要 %s 条",
        file_title,
        len(uploaded_keys),
        caption_count,
    )
    return {"raw_md": updated_md, "image_keys": uploaded_keys}

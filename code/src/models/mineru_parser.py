"""文档解析为 Markdown：PDF 走 MinerU v4 云端 API，DOCX 用 python-docx，MD / TXT 直读。

MinerU v4 协议：申请上传链接 → PUT 上传文件 → 轮询批量任务 → 下载结果 zip → 取出其中的 full.md。
解析结果全部在内存中处理，不落临时文件。
"""
from __future__ import annotations

import io
import re
import time
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Iterator, Optional

import requests

from config import model_config
from tool.exceptions import ParseError
from tool.logger import get_logger

logger = get_logger(__name__)

PDF_EXT = ".pdf"
DOCX_EXT = ".docx"
TEXT_EXTS = (".md", ".txt")
TEXT_ENCODINGS = ("utf-8-sig", "gbk")  # utf-8-sig 同时兼容有无 BOM 的 UTF-8

MINERU_MODEL_VERSION = "vlm"
MINERU_MAX_ATTEMPTS = 2  # 首次 + 重试 1 次（PRD 第 12 节）
HTTP_TIMEOUT_SEC = 60
DOWNLOAD_TIMEOUT_SEC = 180
POLL_INTERVAL_SEC = 3
POLL_TIMEOUT_SEC = 300

_HEADING_RE = re.compile(r"^(?:Heading|标题)\s*([1-3])$", re.IGNORECASE)


# ---------------- PDF：MinerU v4 ----------------


def _mineru_headers() -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {model_config.MINERU_API_TOKEN}",
    }


def _mineru_error(message: str, response: Optional[requests.Response] = None) -> ParseError:
    """拼接错误信息（截断响应体，避免日志过长）。"""
    if response is not None:
        message = f"{message}: HTTP {response.status_code}, body={response.text[:300]}"
    return ParseError(message)


def _mineru_parse_once(pdf_path: Path) -> str:
    """MinerU v4 单次完整流程：申请上传链接 → 上传 → 轮询 → 下载 zip → 提取 full.md。"""
    base_url = model_config.MINERU_BASE_URL.rstrip("/")
    headers = _mineru_headers()

    # 1. 申请上传链接
    response = requests.post(
        f"{base_url}/file-urls/batch",
        headers=headers,
        json={"files": [{"name": pdf_path.name}], "model_version": MINERU_MODEL_VERSION},
        timeout=HTTP_TIMEOUT_SEC,
    )
    if response.status_code != 200:
        raise _mineru_error("MinerU 申请上传链接失败", response)
    body = response.json()
    if body.get("code") != 0:
        raise _mineru_error(f"MinerU 申请上传链接业务失败: {body.get('msg') or body.get('message') or body}")
    data = body["data"]
    batch_id, upload_url = data["batch_id"], data["file_urls"][0]

    # 2. 上传文件（预签名地址不能带 Content-Type 头）
    with pdf_path.open("rb") as f:
        response = requests.put(upload_url, data=f, timeout=HTTP_TIMEOUT_SEC)
    if response.status_code != 200:
        raise _mineru_error("MinerU 文件上传失败", response)
    logger.info("MinerU 上传成功: %s, batch_id=%s", pdf_path.name, batch_id)

    # 3. 轮询任务结果
    deadline = time.monotonic() + POLL_TIMEOUT_SEC
    zip_url = ""
    while True:
        if time.monotonic() > deadline:
            raise ParseError(f"MinerU 解析超时（>{POLL_TIMEOUT_SEC}s），batch_id={batch_id}")
        try:
            response = requests.get(
                f"{base_url}/extract-results/batch/{batch_id}", headers=headers, timeout=HTTP_TIMEOUT_SEC
            )
        except requests.RequestException as exc:
            logger.warning("MinerU 轮询请求失败，稍后重试: %s", exc)
            time.sleep(POLL_INTERVAL_SEC)
            continue
        if response.status_code != 200:
            raise _mineru_error("MinerU 查询任务结果失败", response)
        body = response.json()
        if body.get("code") != 0:
            raise _mineru_error(f"MinerU 查询任务结果业务失败: {body.get('msg') or body.get('message') or body}")
        result = body["data"]["extract_result"][0]
        state = result.get("state")
        if state == "done":
            zip_url = result["full_zip_url"]
            break
        if state == "failed":
            raise ParseError(f"MinerU 解析失败: {result.get('err_msg') or '未知原因'}")
        time.sleep(POLL_INTERVAL_SEC)  # pending / running / converting：继续等

    # 4. 下载结果 zip，提取 full.md（内存解压）
    response = requests.get(zip_url, timeout=DOWNLOAD_TIMEOUT_SEC)
    if response.status_code != 200:
        raise _mineru_error("MinerU 结果 zip 下载失败", response)
    with zipfile.ZipFile(io.BytesIO(response.content)) as zf:
        names = zf.namelist()
        md_names = [n for n in names if PurePosixPath(n).name == "full.md"] or [
            n for n in names if n.lower().endswith(".md")
        ]
        if not md_names:
            raise ParseError(f"MinerU 结果 zip 中未找到 Markdown 文件: {names[:20]}")
        md_text = zf.read(md_names[0]).decode("utf-8-sig")
    logger.info("MinerU 解析完成: %s, %s 字", pdf_path.name, len(md_text))
    return md_text


def parse_pdf_to_md(pdf_path: str) -> str:
    """调用 MinerU v4 云端 API 把本地 PDF 解析为 Markdown；失败重试 1 次，仍失败抛 ParseError。"""
    path = Path(pdf_path)
    if not path.is_file():
        raise ParseError(f"PDF 文件不存在: {pdf_path}")
    if not model_config.MINERU_API_TOKEN:
        raise ParseError("MINERU_API_TOKEN 未配置，请在 code/.env 中填写")

    last_exc: Optional[Exception] = None
    for attempt in range(MINERU_MAX_ATTEMPTS):
        try:
            return _mineru_parse_once(path)
        except (ParseError, requests.RequestException, zipfile.BadZipFile) as exc:
            last_exc = exc
            if attempt < MINERU_MAX_ATTEMPTS - 1:
                logger.warning("MinerU 解析失败，重试 1 次: %s", exc)
    raise ParseError(f"PDF 解析失败（已重试 {MINERU_MAX_ATTEMPTS - 1} 次）: {last_exc}") from last_exc


# ---------------- DOCX：python-docx ----------------


def _iter_docx_blocks(doc: Any) -> Iterator[Any]:
    """按文档顺序产出段落和表格。"""
    if hasattr(doc, "iter_inner_content"):
        yield from doc.iter_inner_content()
        return
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    for child in doc.element.body.iterchildren():
        if child.tag.endswith("}p"):
            yield Paragraph(child, doc)
        elif child.tag.endswith("}tbl"):
            yield Table(child, doc)


def _paragraph_to_md(paragraph: Any) -> str:
    text = paragraph.text.strip()
    if not text:
        return ""
    style = getattr(paragraph, "style", None)
    name = (getattr(style, "name", None) or "").strip()
    if name.lower() == "title":
        return f"# {text}"
    match = _HEADING_RE.match(name)
    if match:
        return f"{'#' * int(match.group(1))} {text}"
    return text


def _table_to_md(table: Any) -> str:
    rows: list[str] = []
    for row in table.rows:
        cells = [c.text.strip().replace("|", "\\|").replace("\n", "<br>") for c in row.cells]
        rows.append("| " + " | ".join(cells) + " |")
    if not rows:
        return ""
    separator = "| " + " | ".join("---" for _ in table.rows[0].cells) + " |"
    return "\n".join([rows[0], separator, *rows[1:]])


def parse_docx_to_md(docx_path: str) -> str:
    """用 python-docx 读取段落与表格：Heading 1/2/3 转为 #/##/###，表格转为 Markdown 表格。"""
    path = Path(docx_path)
    if not path.is_file():
        raise ParseError(f"DOCX 文件不存在: {docx_path}")
    try:
        from docx import Document
        from docx.table import Table

        doc = Document(str(path))
        blocks: list[str] = []
        for block in _iter_docx_blocks(doc):
            md = _table_to_md(block) if isinstance(block, Table) else _paragraph_to_md(block)
            if md:
                blocks.append(md)
    except ParseError:
        raise
    except Exception as exc:
        raise ParseError(f"DOCX 解析失败 ({path.name}): {exc}") from exc
    md_text = "\n\n".join(blocks)
    logger.info("DOCX 解析完成: %s, %s 字", path.name, len(md_text))
    return md_text


# ---------------- MD / TXT：直读 ----------------


def _read_text_file(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in TEXT_ENCODINGS:
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ParseError(f"文本文件编码无法识别（已尝试 {TEXT_ENCODINGS}）: {path.name}")


# ---------------- 统一入口 ----------------


def parse_file_to_md(file_path: str) -> str:
    """按扩展名路由：.pdf → MinerU；.docx → python-docx；.md / .txt → UTF-8 直读（兼容 utf-8-sig / gbk）。"""
    path = Path(file_path)
    if not path.is_file():
        raise ParseError(f"文件不存在: {file_path}")
    ext = path.suffix.lower()
    if ext == PDF_EXT:
        return parse_pdf_to_md(str(path))
    if ext == DOCX_EXT:
        return parse_docx_to_md(str(path))
    if ext in TEXT_EXTS:
        text = _read_text_file(path)
        logger.info("文本直读完成: %s, %s 字", path.name, len(text))
        return text
    raise ParseError(f"不支持的文件格式: {ext or '无扩展名'}（支持 .pdf / .docx / .md / .txt）")

"""n3 清洗与自动分类：去页码噪音、统一换行、压缩空行；由 qwen-flash 判定 doc_type 并抽取元数据。"""
from __future__ import annotations

from datetime import datetime
import json
import re
from typing import Any, Optional

from db import mongo_client
from import_processor.prompts import build_classify_messages
from import_processor.state import ImportGraphState
from models import llm_client
from tool.constants import DOC_STATUS_VALUES, DOC_TYPE_VALUES
from tool.logger import get_logger

logger = get_logger(__name__)

HEAD_CHARS = 1500  # 送入分类模型的正文长度
OVERRIDABLE_FIELDS = ("doc_type", "status", "effective_date", "source_org")

# 常见的页码 / 页眉页脚噪音行
_PAGE_NOISE_RES = (
    re.compile(r"^\d{1,4}$"),  # 纯页码
    re.compile(r"^[-—–]+\s*\d{1,4}\s*[-—–]+$"),  # - 12 -
    re.compile(r"^第\s*\d+\s*页(?:\s*[/／]?\s*共\s*\d+\s*页)?$"),
    re.compile(r"^共\s*\d+\s*页$"),
    re.compile(r"^page\s*\d+(?:\s*of\s*\d+)?$", re.IGNORECASE),
    re.compile(r"^\d{1,4}\s*/\s*\d{1,4}$"),  # 3/12
)
_DATE_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")


def clean_markdown(text: str) -> str:
    """清洗 Markdown：统一换行符、去掉零宽字符与页码/页眉页脚噪音行、压缩多余空行。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _ZERO_WIDTH_RE.sub("", text)
    lines: list[str] = []
    for line in text.split("\n"):
        stripped = line.strip()
        if any(pattern.match(stripped) for pattern in _PAGE_NOISE_RES):
            continue
        lines.append(line.rstrip())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _normalize_date(value: Any) -> str:
    """校验并规范化真实日历日期为 YYYY-MM-DD；非法或为空返回空串。"""
    match = _DATE_RE.match(str(value or "").strip().replace("/", "-"))
    if not match:
        return ""
    year, month, day = match.groups()
    candidate = f"{year}-{int(month):02d}-{int(day):02d}"
    try:
        datetime.strptime(candidate, "%Y-%m-%d")
    except ValueError:
        return ""
    return candidate


def _parse_classify(raw: str) -> dict[str, str]:
    """解析 qwen-flash 返回的 JSON；字段非法时抛 ValueError，由调用方降级。"""
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError(f"返回内容不是 JSON 对象: {raw[:120]!r}")
    data = json.loads(text[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("返回的 JSON 不是对象")

    doc_type = str(data.get("doc_type", "")).strip().lower()
    if doc_type not in DOC_TYPE_VALUES:
        raise ValueError(f"doc_type 非法: {doc_type!r}")
    status = str(data.get("status", "")).strip().lower()
    if status not in DOC_STATUS_VALUES:
        raise ValueError(f"status 非法: {status!r}")
    return {
        "doc_type": doc_type,
        "status": status,
        "effective_date": _normalize_date(data.get("effective_date")),
        "source_org": str(data.get("source_org") or "").strip(),
    }


def _classify(file_title: str, content_head: str) -> Optional[dict[str, str]]:
    """调用 qwen-flash 判定；调用或解析失败返回 None，由调用方降级。"""
    try:
        raw = llm_client.fast_complete(build_classify_messages(file_title, content_head), json_mode=True)
        return _parse_classify(raw)
    except Exception as exc:
        logger.warning("自动分类失败，降级为 other/effective: %s", exc)
        return None


def _apply_overrides(result: dict[str, str], overrides: dict[str, Any]) -> dict[str, str]:
    """用人工覆盖值替换自动判定结果；非法覆盖值忽略并告警。"""
    for key in OVERRIDABLE_FIELDS:
        if key not in overrides or overrides[key] in (None, ""):
            continue
        value = str(overrides[key]).strip()
        if key in ("doc_type", "status"):
            value = value.lower()
            if value not in (DOC_TYPE_VALUES if key == "doc_type" else DOC_STATUS_VALUES):
                logger.warning("覆盖字段 %s 的值非法，已忽略: %r", key, overrides[key])
                continue
        elif key == "effective_date":
            normalized = _normalize_date(value)
            if not normalized:
                logger.warning("覆盖字段 effective_date 的值非法，已忽略: %r", overrides[key])
                continue
            value = normalized
        result[key] = value
    return result


def run(state: ImportGraphState) -> dict:
    """清洗正文，自动判定 doc_type 与 status / effective_date / source_org，并更新 documents 元数据。"""
    file_title, doc_id = state["file_title"], state["doc_id"]
    clean_md = clean_markdown(state["raw_md"])
    if not clean_md:
        clean_md = state["raw_md"].strip()

    result = _classify(file_title, clean_md[:HEAD_CHARS])
    if result is None:
        result = {"doc_type": "other", "status": "effective", "effective_date": "", "source_org": ""}
    result = _apply_overrides(result, state.get("overrides") or {})

    meta = {
        "source_org": result["source_org"],
        "effective_date": result["effective_date"],
        "status": result["status"],
    }
    mongo_client.upsert_document(
        {
            "doc_id": doc_id,
            "doc_type": result["doc_type"],
            "status": meta["status"],
            "effective_date": meta["effective_date"],
            "source_org": meta["source_org"],
        }
    )
    logger.info(
        "n3 清洗与分类完成: %s -> doc_type=%s, status=%s, effective_date=%s, source_org=%s",
        file_title,
        result["doc_type"],
        meta["status"],
        meta["effective_date"] or "-",
        meta["source_org"] or "-",
    )
    return {"clean_md": clean_md, "doc_type": result["doc_type"], "meta": meta}

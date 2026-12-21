"""资料管理路由（仅 admin）：资料列表与上下线；状态只改 MongoDB documents，在线检索实时生效。"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pymongo.errors import PyMongoError

from config.mongo_config import DOCUMENTS_COLLECTION
from db import mongo_client
from tool.constants import DOC_STATUS_VALUES, DOC_TYPE_VALUES
from tool.exceptions import ConfigError, DBError
from tool.logger import get_logger
from web.api._common import service_unavailable
from web.api.auth_deps import require_admin
from web.api.schemas import UpdateDocStatusRequest

logger = get_logger(__name__)

router = APIRouter(prefix="/api/documents", tags=["documents"])

_DB_ERRORS = (DBError, ConfigError, PyMongoError)
_LIST_FIELDS = (
    "doc_id", "file_title", "doc_type", "source_org", "effective_date",
    "status", "chunk_count", "import_status", "created_at",
)


def _serialize(doc: dict) -> dict[str, Any]:
    """只保留前端需要的字段，created_at 转 ISO 字符串。"""
    item = {field: doc.get(field) for field in _LIST_FIELDS}
    created_at = item.get("created_at")
    item["created_at"] = created_at.isoformat() if hasattr(created_at, "isoformat") else str(created_at or "")
    return item


def _check_filter(name: str, value: Optional[str], allowed: tuple[str, ...]) -> Optional[str]:
    """筛选值校验：空值表示不过滤，非法值返回 400。"""
    if value is None or not value.strip():
        return None
    text = value.strip()
    if text not in allowed:
        raise HTTPException(status_code=400, detail=f"非法的 {name}：{text}，可选：{' / '.join(allowed)}")
    return text


@router.get("")
def list_documents(
    doc_type: Optional[str] = Query(None, description="资料类型：faq / policy / risk / fund / other"),
    status: Optional[str] = Query(None, description="状态：effective / expired"),
    current_user: dict = Depends(require_admin),
) -> dict:
    """按 doc_type / status 可选筛选，返回 {"total", "items"}。"""
    filters: dict[str, Any] = {}
    doc_type = _check_filter("doc_type", doc_type, DOC_TYPE_VALUES)
    status = _check_filter("status", status, DOC_STATUS_VALUES)
    if doc_type:
        filters["doc_type"] = doc_type
    if status:
        filters["status"] = status
    try:
        cursor = (
            mongo_client.get_db()[DOCUMENTS_COLLECTION]
            .find(filters, {"_id": 0, **{field: 1 for field in _LIST_FIELDS}})
            .sort("created_at", -1)
        )
        items = [_serialize(doc) for doc in cursor]
    except _DB_ERRORS as exc:
        raise service_unavailable(exc, "MongoDB") from exc
    return {"total": len(items), "items": items}


@router.patch("/{doc_id}/status")
def update_document_status(
    doc_id: str,
    payload: UpdateDocStatusRequest,
    current_user: dict = Depends(require_admin),
) -> dict:
    """上下线资料：仅更新 MongoDB documents.status，不重写 Milvus 向量；文档不存在返回 404。"""
    try:
        updated = mongo_client.update_document_status(doc_id, payload.status)
        doc = (
            mongo_client.get_db()[DOCUMENTS_COLLECTION].find_one({"doc_id": doc_id}, {"_id": 0})
            if updated
            else None
        )
    except _DB_ERRORS as exc:
        raise service_unavailable(exc, "MongoDB") from exc
    if not updated or doc is None:
        raise HTTPException(status_code=404, detail="资料不存在")
    logger.info("资料状态已更新: doc_id=%s -> %s（操作人 %s）", doc_id, payload.status, current_user["username"])
    return _serialize(doc)

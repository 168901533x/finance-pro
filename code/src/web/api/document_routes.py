"""资料管理路由（仅 admin）：资料列表（含 Milvus 实时对账）、上下线与三库联动彻底删除。"""
from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pymongo.errors import PyMongoError

from config.mongo_config import DOCUMENTS_COLLECTION
from db import milvus_client, minio_client, mongo_client
from tool.constants import DOC_STATUS_VALUES, DOC_TYPE_VALUES
from tool.exceptions import ConfigError, DBError
from tool.logger import get_logger
from web.api._common import redact_error, service_unavailable
from web.api.auth_deps import require_admin
from web.api.schemas import UpdateDocStatusRequest

logger = get_logger(__name__)

router = APIRouter(prefix="/api/documents", tags=["documents"])
image_router = APIRouter(prefix="/api/images", tags=["images"])

_MD5_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_SAFE_IMG_RE = re.compile(r"^[A-Za-z0-9._\-]{1,120}$")
AUTO_EXPIRE_GRACE_SEC = 60  # 新导入文档宽限期：避免 Milvus 秒级可见延迟误杀刚入库文档


def _past_grace_period(doc: dict, now: datetime) -> bool:
    """判断文档最后更新时间是否已超过宽限期；无时间戳时默认已过期。"""
    ts = doc.get("updated_at") or doc.get("created_at")
    if not isinstance(ts, datetime):
        return True
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (now - ts).total_seconds() >= AUTO_EXPIRE_GRACE_SEC

_DB_ERRORS = (DBError, ConfigError, PyMongoError)
_LIST_FIELDS = (
    "doc_id", "file_title", "doc_type", "source_org", "effective_date",
    "status", "chunk_count", "import_status", "created_at",
)


def _serialize(doc: dict, milvus_count: Optional[int] = None) -> dict[str, Any]:
    """只保留前端需要的字段，补充 Milvus 实时切片数与一致性标记。"""
    item = {field: doc.get(field) for field in _LIST_FIELDS}
    created_at = item.get("created_at")
    item["created_at"] = created_at.isoformat() if hasattr(created_at, "isoformat") else str(created_at or "")
    expected = int(item.get("chunk_count") or 0)
    item["milvus_chunk_count"] = milvus_count
    item["vector_synced"] = None if milvus_count is None else (milvus_count == expected)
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
    """按 doc_type / status 可选筛选，并实时核对 Milvus 实际切片数，返回 {"total", "milvus_ok", "items"}。"""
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
            .find(filters, {"_id": 0, "updated_at": 1, **{field: 1 for field in _LIST_FIELDS}})
            .sort("created_at", -1)
        )
        raw_docs = list(cursor)
    except _DB_ERRORS as exc:
        raise service_unavailable(exc, "MongoDB") from exc

    doc_ids = [d["doc_id"] for d in raw_docs if d.get("doc_id")]
    milvus_counts: Optional[dict[str, int]] = None
    milvus_ok = True
    if doc_ids:
        try:
            milvus_counts = milvus_client.count_chunks_by_doc_ids(doc_ids)
        except (DBError, ConfigError) as exc:
            milvus_ok = False
            logger.warning("台账实时对账失败（Milvus 暂不可达）: %s", redact_error(exc))

    # 读时自愈：已完成导入且超过宽限期的文档若在 Milvus 中切片数为 0，自动将状态置为 expired
    if milvus_counts is not None:
        now = datetime.now(timezone.utc)
        auto_expired: list[str] = []
        for doc in raw_docs:
            did = doc.get("doc_id", "")
            if (
                did
                and doc.get("import_status") == "done"
                and doc.get("status") == "effective"
                and milvus_counts.get(did, 0) == 0
                and _past_grace_period(doc, now)
            ):
                try:
                    mongo_client.update_document_status(did, "expired")
                    doc["status"] = "expired"
                    auto_expired.append(did)
                except _DB_ERRORS as exc:
                    logger.warning("自动下线向量缺失文档失败 (doc_id=%s): %s", did, redact_error(exc))
        if auto_expired:
            logger.info("已自动将 %s 份向量缺失文档置为失效: %s", len(auto_expired), auto_expired)
            if status == "effective":
                raw_docs = [d for d in raw_docs if d.get("status") == "effective"]

    items = [
        _serialize(doc, None if milvus_counts is None else milvus_counts.get(doc.get("doc_id", ""), 0))
        for doc in raw_docs
    ]
    return {"total": len(items), "milvus_ok": milvus_ok, "items": items}


@router.patch("/{doc_id}/status")
def update_document_status(
    doc_id: str,
    payload: UpdateDocStatusRequest,
    current_user: dict = Depends(require_admin),
) -> dict:
    """上下线资料：仅更新 MongoDB documents.status，不重写 Milvus 向量；文档不存在返回 404。"""
    if payload.status == "effective":
        try:
            counts = milvus_client.count_chunks_by_doc_ids([doc_id])
        except (DBError, ConfigError) as exc:
            raise service_unavailable(exc, "Milvus") from exc
        if counts.get(doc_id, 0) == 0:
            raise HTTPException(status_code=400, detail="该资料在 Milvus 中无向量切片，请重新导入后再上线")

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


@router.delete("/{doc_id}")
def delete_document(
    doc_id: str,
    current_user: dict = Depends(require_admin),
) -> dict:
    """彻底删除资料：联动删除 Milvus 向量切片 → MongoDB 台账记录 → MinIO 原始/解析文件。"""
    try:
        doc = mongo_client.get_db()[DOCUMENTS_COLLECTION].find_one({"doc_id": doc_id}, {"_id": 0})
    except _DB_ERRORS as exc:
        raise service_unavailable(exc, "MongoDB") from exc
    if doc is None:
        raise HTTPException(status_code=404, detail="资料不存在")

    # 先删 Milvus，确保失败时不残留孤儿向量
    try:
        deleted_chunks = milvus_client.delete_by_doc_id(doc_id)
    except (DBError, ConfigError) as exc:
        raise service_unavailable(exc, "Milvus") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        mongo_client.delete_document(doc_id)
    except _DB_ERRORS as exc:
        raise service_unavailable(exc, "MongoDB") from exc

    # MinIO 清理按最佳努力执行，不阻塞已完成的删除
    minio_keys: list[str] = []
    if doc.get("minio_key"):
        minio_keys.append(str(doc["minio_key"]))
    file_md5 = doc.get("file_md5") or doc_id
    if file_md5:
        md_key = f"md/{file_md5}.md"
        if md_key not in minio_keys:
            minio_keys.append(md_key)

    deleted_minio_keys: list[str] = []
    for key in minio_keys:
        try:
            if minio_client.delete_object(key):
                deleted_minio_keys.append(key)
        except Exception as exc:
            logger.warning("清理 MinIO 对象失败 (%s): %s", key, redact_error(exc))
    if file_md5:
        try:
            deleted_minio_keys.extend(minio_client.delete_prefix(f"images/{file_md5}/"))
        except Exception as exc:
            logger.warning("清理 MinIO 图片目录失败 (images/%s/): %s", file_md5, redact_error(exc))

    logger.info(
        "资料已彻底删除: doc_id=%s, title=%s, milvus_chunks=%s, minio=%s（操作人 %s）",
        doc_id,
        doc.get("file_title") or "",
        deleted_chunks,
        deleted_minio_keys,
        current_user["username"],
    )
    return {
        "doc_id": doc_id,
        "deleted": True,
        "deleted_chunks": deleted_chunks,
        "deleted_minio_keys": deleted_minio_keys,
    }


@image_router.get("/{file_md5}/{img_name}")
def get_document_image(file_md5: str, img_name: str) -> Response:
    """代理读取 MinIO 中的文档图表（避免暴露虚拟机内网地址），强校验路径防穿越。"""
    if not _MD5_RE.match(file_md5) or not _SAFE_IMG_RE.match(img_name) or ".." in img_name:
        raise HTTPException(status_code=400, detail="非法的图片路径")
    object_key = f"images/{file_md5}/{img_name}"
    try:
        data, content_type = minio_client.get_object_bytes(object_key)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="图片不存在") from exc
    except (DBError, ConfigError) as exc:
        raise service_unavailable(exc, "MinIO") from exc
    return Response(
        content=data,
        media_type=content_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )

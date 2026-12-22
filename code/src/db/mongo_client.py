"""MongoDB 客户端：finance_kb 库的 documents / chat_history / qa_logs 三个集合。

强隔离约定：本模块只操作 finance_kb 库，不触碰任何旧项目库。
会话历史按 user_id 强隔离，所有读写都必须同时携带 session_id 与 user_id。
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any, Optional, Sequence, Union

from pymongo import ASCENDING, DESCENDING, MongoClient
from pymongo.collection import Collection
from pymongo.database import Database

from config import base_config as cfg
from config.mongo_config import (
    CHAT_HISTORY_COLLECTION,
    DOCUMENTS_COLLECTION,
    MONGO_DB_NAME,
    MONGO_URL,
    QA_LOGS_COLLECTION,
)
from tool.constants import DOC_STATUS_VALUES
from tool.exceptions import ConfigError, DBError
from tool.logger import get_logger

logger = get_logger(__name__)

CHAT_ROLES: tuple[str, ...] = ("user", "assistant")

_client: Optional[MongoClient] = None
_db: Optional[Database] = None
# 可重入锁：get_db() 持锁后会调用同样需要该锁的 get_client()
_lock = threading.RLock()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def get_client() -> MongoClient:
    """获取 MongoClient 单例（自带连接池，线程安全）。"""
    global _client
    if _client is None:
        with _lock:
            if _client is None:
                if not MONGO_URL:
                    raise ConfigError("MONGO_URL 未配置，请在 code/.env 中填写")
                try:
                    client = MongoClient(MONGO_URL, serverSelectionTimeoutMS=5000, tz_aware=True)
                    client.admin.command("ping")
                except Exception as exc:
                    raise DBError(f"MongoDB 连接失败: {exc}") from exc
                _client = client
                logger.info("MongoDB 已连接，目标库: %s", MONGO_DB_NAME)
    return _client


def get_db() -> Database:
    """获取 finance_kb 库（首次访问时建好本项目集合的索引）。"""
    global _db
    if _db is None:
        with _lock:
            if _db is None:
                db = get_client()[MONGO_DB_NAME]
                _ensure_indexes(db)
                _db = db
    return _db


def _ensure_indexes(db: Database) -> None:
    """只在本项目三个集合上建索引。"""
    try:
        db[DOCUMENTS_COLLECTION].create_index([("doc_id", ASCENDING)], unique=True, name="uk_doc_id")
        db[DOCUMENTS_COLLECTION].create_index([("status", ASCENDING)], name="idx_status")
        db[CHAT_HISTORY_COLLECTION].create_index(
            [("session_id", ASCENDING), ("user_id", ASCENDING), ("created_at", ASCENDING)],
            name="idx_session_user_time",
        )
        db[QA_LOGS_COLLECTION].create_index([("trace_id", ASCENDING)], name="idx_trace_id")
    except Exception as exc:
        raise DBError(f"MongoDB 建索引失败: {exc}") from exc


def _collection(name: str) -> Collection:
    return get_db()[name]


def _require_text(value: Any, label: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{label} 不能为空")
    return text


def _require_user_id(user_id: Any) -> Any:
    """user_id 必须由调用方显式传入（来自 JWT），缺失即报错，防止越权读写会话。"""
    if user_id is None or (isinstance(user_id, str) and not user_id.strip()):
        raise ValueError("user_id 不能为空，会话读写必须校验用户归属")
    return user_id


# ---------------- documents：资料登记与时效管理 ----------------


def upsert_document(doc: dict[str, Any]) -> str:
    """按 doc_id 登记或更新资料，返回 doc_id。"""
    doc_id = _require_text(doc.get("doc_id"), "doc_id")
    now = _utcnow()
    payload = {k: v for k, v in doc.items() if k not in ("_id", "doc_id", "created_at")}
    try:
        _collection(DOCUMENTS_COLLECTION).update_one(
            {"doc_id": doc_id},
            {"$set": {**payload, "updated_at": now}, "$setOnInsert": {"created_at": now}},
            upsert=True,
        )
    except Exception as exc:
        raise DBError(f"写入 documents 失败 (doc_id={doc_id}): {exc}") from exc
    logger.info("documents 已 upsert: doc_id=%s", doc_id)
    return doc_id


def get_effective_doc_ids() -> list[str]:
    """返回 status == "effective" 的 doc_id 列表，供 Milvus `doc_id in [...]` 时效过滤（PRD R4）。"""
    try:
        cursor = _collection(DOCUMENTS_COLLECTION).find(
            {"status": "effective"}, {"doc_id": 1, "_id": 0}
        )
        return [d["doc_id"] for d in cursor if d.get("doc_id")]
    except Exception as exc:
        raise DBError(f"查询有效 doc_id 失败: {exc}") from exc


def update_document_status(doc_id: str, status: str) -> bool:
    """修改资料状态（effective / expired）；文档不存在返回 False。检索侧实时生效。"""
    doc_id = _require_text(doc_id, "doc_id")
    if status not in DOC_STATUS_VALUES:
        raise ValueError(f"status 非法: {status!r}，可选: {list(DOC_STATUS_VALUES)}")
    try:
        result = _collection(DOCUMENTS_COLLECTION).update_one(
            {"doc_id": doc_id},
            {"$set": {"status": status, "updated_at": _utcnow()}},
        )
    except Exception as exc:
        raise DBError(f"更新资料状态失败 (doc_id={doc_id}): {exc}") from exc
    logger.info("documents 状态更新: doc_id=%s -> %s (命中=%s)", doc_id, status, result.matched_count > 0)
    return result.matched_count > 0


def delete_document(doc_id: str) -> bool:
    """按 doc_id 删除 documents 台账记录；不存在返回 False。"""
    doc_id = _require_text(doc_id, "doc_id")
    try:
        result = _collection(DOCUMENTS_COLLECTION).delete_one({"doc_id": doc_id})
    except Exception as exc:
        raise DBError(f"删除 documents 失败 (doc_id={doc_id}): {exc}") from exc
    logger.info("documents 已删除: doc_id=%s (删除=%s)", doc_id, result.deleted_count > 0)
    return result.deleted_count > 0


# ---------------- chat_history：多轮会话（按 user_id 强隔离） ----------------


def append_chat_message(
    session_id: str,
    user_id: Union[int, str],
    role: str,
    content: str,
    rewritten_query: Optional[str] = None,
    intent: Optional[str] = None,
    citations: Optional[Sequence[dict[str, Any]]] = None,
    trace_id: Optional[str] = None,
) -> Any:
    """追加一条会话消息，返回插入的 _id。"""
    session_id = _require_text(session_id, "session_id")
    user_id = _require_user_id(user_id)
    if role not in CHAT_ROLES:
        raise ValueError(f"role 非法: {role!r}，可选: {list(CHAT_ROLES)}")
    content = _require_text(content, "content")
    message: dict[str, Any] = {
        "session_id": session_id,
        "user_id": user_id,
        "role": role,
        "content": content,
        "rewritten_query": rewritten_query,
        "intent": intent,
        "citations": list(citations) if citations else [],
        "trace_id": trace_id,
        "created_at": _utcnow(),
    }
    try:
        result = _collection(CHAT_HISTORY_COLLECTION).insert_one(message)
    except Exception as exc:
        raise DBError(f"写入 chat_history 失败: {exc}") from exc
    return result.inserted_id


def get_chat_history(
    session_id: str,
    user_id: Union[int, str],
    limit: Optional[int] = None,
) -> list[dict[str, Any]]:
    """查询会话最近 limit 条消息（按时间升序返回）；limit 默认 HISTORY_ROUNDS 轮（每轮一问一答）。

    强制按 session_id + user_id 双条件查询：非本人会话返回空列表。
    """
    session_id = _require_text(session_id, "session_id")
    user_id = _require_user_id(user_id)
    if limit is None:
        limit = cfg.HISTORY_ROUNDS * 2
    if limit <= 0:
        return []
    try:
        cursor = (
            _collection(CHAT_HISTORY_COLLECTION)
            .find({"session_id": session_id, "user_id": user_id})
            .sort("created_at", DESCENDING)
            .limit(limit)
        )
        messages = list(cursor)
    except Exception as exc:
        raise DBError(f"查询 chat_history 失败: {exc}") from exc
    messages.reverse()
    return messages


def delete_chat_history(session_id: str, user_id: Union[int, str]) -> int:
    """清空本人指定会话的历史，返回删除条数；不会删除其他用户的同名会话。"""
    session_id = _require_text(session_id, "session_id")
    user_id = _require_user_id(user_id)
    try:
        result = _collection(CHAT_HISTORY_COLLECTION).delete_many(
            {"session_id": session_id, "user_id": user_id}
        )
    except Exception as exc:
        raise DBError(f"删除 chat_history 失败: {exc}") from exc
    logger.info("chat_history 已清空: session_id=%s，删除 %s 条", session_id, result.deleted_count)
    return result.deleted_count


# ---------------- qa_logs：问答追溯日志 ----------------


def save_qa_log(log_doc: dict[str, Any]) -> Any:
    """保存一次问答的完整中间结果，返回插入的 _id。"""
    if not isinstance(log_doc, dict) or not log_doc:
        raise ValueError("qa_log 必须是非空字典")
    doc = dict(log_doc)
    doc.setdefault("created_at", _utcnow())
    try:
        result = _collection(QA_LOGS_COLLECTION).insert_one(doc)
    except Exception as exc:
        raise DBError(f"写入 qa_logs 失败: {exc}") from exc
    return result.inserted_id

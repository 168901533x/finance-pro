"""问答路由：流式问答（SSE）、会话历史查询与清空；全部依赖 require_user，并强制校验会话归属。

run_query 是同步函数：放到后台线程执行，on_progress / on_token 通过 asyncio.Queue +
loop.call_soon_threadsafe 实时推给 FastAPI 的 StreamingResponse。
"""
from __future__ import annotations

import asyncio
import threading
import time
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, HTTPException
from pymongo.errors import PyMongoError

from config.mongo_config import CHAT_HISTORY_COLLECTION
from db import mongo_client
from query_processor.graph import run_query
from tool.exceptions import ConfigError, DBError
from tool.logger import get_logger
from web.api._common import redact_error, service_unavailable
from web.api.auth_deps import require_user
from web.api.schemas import ChatStreamRequest
from web.api.sse import PING_COMMENT, PING_INTERVAL_SEC, format_sse, sse_response

logger = get_logger(__name__)

router = APIRouter(prefix="/api/chat", tags=["chat"])

HISTORY_LIMIT = 200  # 历史接口单次返回的消息条数上限
ERROR_MESSAGE = "服务繁忙，请稍后再试"
_DB_ERRORS = (DBError, ConfigError, PyMongoError)


def _assert_session_owner(session_id: str, user_id: int) -> None:
    """会话归属校验：该 session_id 已有他人记录时抛 403；无记录（本人或新会话）放行。"""
    try:
        owner = mongo_client.get_db()[CHAT_HISTORY_COLLECTION].find_one(
            {"session_id": session_id}, {"user_id": 1, "_id": 0}
        )
    except _DB_ERRORS as exc:
        raise service_unavailable(exc, "MongoDB") from exc
    if owner is not None and owner.get("user_id") != user_id:
        raise HTTPException(status_code=403, detail="无权访问该会话")


def _serialize_message(message: dict) -> dict[str, Any]:
    """把 MongoDB 文档转成前端可直接渲染的 JSON（不含 _id）。"""
    created_at = message.get("created_at")
    return {
        "role": message.get("role") or "",
        "content": message.get("content") or "",
        "rewritten_query": message.get("rewritten_query") or "",
        "intent": message.get("intent") or "",
        "citations": message.get("citations") or [],
        "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else str(created_at or ""),
    }


async def _stream_answer(payload: ChatStreamRequest, user_id: int, started: float) -> AsyncIterator[str]:
    """后台线程跑 run_query，本协程把队列里的事件转成 SSE。

    事件顺序：progress* → delta* → citations（仅非拒答且有引用）→ final；
    闲聊分支不发 citations；链路异常只推一条 error（友好提示，不含堆栈）。
    """
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()

    def put(item: tuple[str, Any]) -> None:
        """线程安全地把后台工作线程的事件推入 asyncio 队列。"""
        try:
            loop.call_soon_threadsafe(queue.put_nowait, item)
        except RuntimeError:  # 事件循环已关闭（服务退出），丢弃即可
            pass

    def on_progress(node: str, message: str) -> None:
        """接收问答图节点进度回调，转为 SSE progress 事件。"""
        put(("progress", {"node": node, "message": message}))

    def on_token(delta: str) -> None:
        """接收大模型流式吐字回调，转为 SSE delta 事件。"""
        put(("delta", {"text": delta}))

    def worker() -> None:
        """在独立后台线程中执行同步 LangGraph 问答主链路，避免阻塞事件循环。"""
        try:
            state = run_query(
                payload.query,
                session_id=payload.session_id,
                user_id=user_id,
                persist=True,
                on_progress=on_progress,
                on_token=on_token,
            )
            put(("state", state))
        except Exception as exc:
            logger.error("问答线程异常: %s", redact_error(exc))
            put(("failed", None))
        finally:
            put(("done", None))

    threading.Thread(target=worker, name=f"chat-{payload.session_id}", daemon=True).start()

    state: dict[str, Any] | None = None
    failed = False
    while True:
        try:
            kind, data = await asyncio.wait_for(queue.get(), timeout=PING_INTERVAL_SEC)
        except asyncio.TimeoutError:
            yield PING_COMMENT
            continue
        if kind == "done":
            break
        if kind == "state":
            state = data
        elif kind == "failed":
            failed = True
        else:
            yield format_sse(kind, data)

    if failed or state is None:
        yield format_sse("error", {"code": "internal_error", "message": ERROR_MESSAGE})
        return
    if state.get("error"):
        logger.warning("问答返回错误: trace_id=%s", state.get("trace_id"))
        yield format_sse(
            "error",
            {"code": "query_failed", "message": ERROR_MESSAGE, "trace_id": state.get("trace_id") or ""},
        )
        return

    citations = state.get("citations") or []
    is_refused = bool(state.get("is_refused"))
    if state.get("intent") != "chitchat" and not is_refused and citations:
        yield format_sse("citations", {"items": citations})
    yield format_sse(
        "final",
        {
            "trace_id": state.get("trace_id") or "",
            "session_id": payload.session_id,
            "intent": state.get("intent") or "",
            "rewritten_query": state.get("rewritten_query") or "",
            "answer": state.get("final_answer") or "",
            "is_refused": is_refused,
            "refuse_reason": state.get("refuse_reason") or "",
            "check_warnings": state.get("check_warnings") or [],
            "latency_ms": int((time.perf_counter() - started) * 1000),
        },
    )


@router.post("/stream")
async def chat_stream(payload: ChatStreamRequest, current_user: dict = Depends(require_user)):
    """流式问答：先校验会话归属（越权 403），再返回 text/event-stream。"""
    user_id = current_user["user_id"]
    await asyncio.to_thread(_assert_session_owner, payload.session_id, user_id)
    return sse_response(_stream_answer(payload, user_id, time.perf_counter()))


@router.get("/history/{session_id}")
def get_history(session_id: str, current_user: dict = Depends(require_user)) -> list[dict]:
    """查询本人指定会话的历史消息；他人会话返回 403。"""
    user_id = current_user["user_id"]
    _assert_session_owner(session_id, user_id)
    try:
        messages = mongo_client.get_chat_history(session_id, user_id, limit=HISTORY_LIMIT)
    except _DB_ERRORS as exc:
        raise service_unavailable(exc, "MongoDB") from exc
    return [_serialize_message(message) for message in messages]


@router.delete("/history/{session_id}")
def clear_history(session_id: str, current_user: dict = Depends(require_user)) -> dict:
    """清空本人指定会话的历史；他人会话返回 403。"""
    user_id = current_user["user_id"]
    _assert_session_owner(session_id, user_id)
    try:
        deleted = mongo_client.delete_chat_history(session_id, user_id)
    except _DB_ERRORS as exc:
        raise service_unavailable(exc, "MongoDB") from exc
    return {"session_id": session_id, "deleted": deleted}

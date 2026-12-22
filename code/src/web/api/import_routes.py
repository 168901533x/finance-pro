"""导入路由（仅 admin）：上传文件 → 后台线程跑离线导入图 → SSE 实时推送进度。

run_import 是同步函数：放到后台线程执行，on_progress 通过 asyncio.Queue +
loop.call_soon_threadsafe 推给 FastAPI 的 StreamingResponse；任务终态同时写入 MongoDB import_tasks。
"""
from __future__ import annotations

import asyncio
import re
import shutil
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pymongo.errors import PyMongoError

from config.mongo_config import IMPORT_TASKS_COLLECTION
from db import mongo_client
from import_processor.graph import run_import
from import_processor.nodes.n1_entry_validate import MAX_FILE_SIZE_BYTES, SUPPORTED_EXTS
from tool.constants import DOC_STATUS_VALUES, DOC_TYPE_VALUES
from tool.exceptions import ConfigError, DBError
from tool.logger import get_logger
from web.api._common import redact_error, service_unavailable
from web.api.auth_deps import require_admin
from web.api.sse import PING_COMMENT, PING_INTERVAL_SEC, format_sse, sse_response

logger = get_logger(__name__)

router = APIRouter(prefix="/api/import", tags=["import"])

CHUNK_BYTES = 1024 * 1024
MAX_TASKS_IN_MEMORY = 100  # 内存里保留的导入任务数上限（只保留最近的）
TERMINAL_EVENTS = ("final", "error")
_DB_ERRORS = (DBError, ConfigError, PyMongoError)
_UNSAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class _Task:
    """内存中的导入任务：保存已发生的事件，供晚连接的客户端回放。"""

    def __init__(self, task_id: str) -> None:
        self.task_id = task_id
        self.events: list[tuple[str, dict]] = []
        self.subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []
        self.lock = threading.Lock()

    def publish(self, event: str, data: dict) -> None:
        """线程安全地记录事件并推给所有订阅者（可从后台线程调用）。"""
        with self.lock:
            self.events.append((event, data))
            for loop, queue in self.subscribers:
                try:
                    loop.call_soon_threadsafe(queue.put_nowait, (event, data))
                except RuntimeError:  # 事件循环已关闭
                    pass

    def subscribe(self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue) -> list[tuple[str, dict]]:
        """原子地取回历史事件并登记订阅，保证回放与实时推送之间不丢、不重。"""
        with self.lock:
            history = list(self.events)
            if not history or history[-1][0] not in TERMINAL_EVENTS:
                self.subscribers.append((loop, queue))
        return history


_tasks: dict[str, _Task] = {}
_tasks_lock = threading.Lock()


def _register_task(task_id: str) -> _Task:
    with _tasks_lock:
        if len(_tasks) >= MAX_TASKS_IN_MEMORY:
            for old_id in [k for k, t in _tasks.items() if t.events and t.events[-1][0] in TERMINAL_EVENTS][
                : len(_tasks) - MAX_TASKS_IN_MEMORY + 1
            ]:
                _tasks.pop(old_id, None)
        task = _Task(task_id)
        _tasks[task_id] = task
        return task


def _task_doc(task_id: str) -> Optional[dict]:
    try:
        return mongo_client.get_db()[IMPORT_TASKS_COLLECTION].find_one({"task_id": task_id}, {"_id": 0})
    except _DB_ERRORS as exc:
        raise service_unavailable(exc, "MongoDB") from exc


def _update_task_doc(task_id: str, fields: dict[str, Any]) -> None:
    """更新 import_tasks 记录；写失败只记日志，不影响导入本身。"""
    try:
        mongo_client.get_db()[IMPORT_TASKS_COLLECTION].update_one(
            {"task_id": task_id}, {"$set": {**fields, "updated_at": datetime.now(timezone.utc)}}
        )
    except Exception as exc:
        logger.warning("更新 import_tasks 失败 (task_id=%s): %s", task_id, redact_error(exc))


def _safe_stem(name: str) -> str:
    """把用户提供的文件名主干变成安全的临时文件名（导入链路用文件名作为资料标题）。"""
    stem = _UNSAFE_NAME_RE.sub("_", name).strip(" .")
    return stem[:100] or "未命名文件"


def _build_overrides(
    doc_type: Optional[str],
    source_org: Optional[str],
    effective_date: Optional[str],
    status: Optional[str],
) -> dict[str, str]:
    """校验并组装人工覆盖字段；非法值返回 400。"""
    overrides: dict[str, str] = {}
    for key, value, allowed in (
        ("doc_type", doc_type, DOC_TYPE_VALUES),
        ("status", status, DOC_STATUS_VALUES),
    ):
        if value is not None and value.strip():
            text = value.strip()
            if text not in allowed:
                raise HTTPException(status_code=400, detail=f"非法的 {key}：{text}，可选：{' / '.join(allowed)}")
            overrides[key] = text
    if source_org is not None and source_org.strip():
        overrides["source_org"] = source_org.strip()[:128]
    if effective_date is not None and effective_date.strip():
        text = effective_date.strip()
        if not _DATE_RE.match(text):
            raise HTTPException(status_code=400, detail="effective_date 必须是 YYYY-MM-DD 格式")
        try:
            datetime.strptime(text, "%Y-%m-%d")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"effective_date 不是合法日期：{text}") from exc
        overrides["effective_date"] = text
    return overrides


async def _save_upload(file: UploadFile, target: Path) -> int:
    """流式落盘并统计大小；超过上限立即中止并返回 400。"""
    size = 0
    with target.open("wb") as out:
        while True:
            chunk = await file.read(CHUNK_BYTES)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_FILE_SIZE_BYTES:
                raise HTTPException(status_code=400, detail="文件过大，超过 50MB 上限")
            out.write(chunk)
    if size == 0:
        raise HTTPException(status_code=400, detail="文件内容为空")
    return size


def _run_import_task(
    task: _Task,
    target: Path,
    temp_dir: Path,
    overrides: dict[str, str],
    username: str,
) -> None:
    """后台线程：执行导入图、推送进度与终态，finally 清理临时文件。"""
    task_id = task.task_id

    def on_progress(node: str, progress: int, message: str) -> None:
        task.publish("progress", {"task_id": task_id, "node": node, "progress": progress, "message": message})
        _update_task_doc(task_id, {"status": "running", "node": node, "progress": progress, "message": message})

    try:
        state = run_import(str(target), overrides=overrides, task_id=task_id, on_progress=on_progress)
        if state.get("error"):
            detail = str(state["error"])[:300]
            task.publish("error", {"task_id": task_id, "message": "导入失败", "detail": detail})
            _update_task_doc(task_id, {"status": "failed", "error": detail, "message": "导入失败"})
        else:
            inserted = int(state.get("inserted_count") or 0)
            message = f"导入完成，共 {inserted} 个切片"
            task.publish(
                "final",
                {
                    "task_id": task_id,
                    "status": "done",
                    "doc_id": state.get("doc_id") or "",
                    "file_title": state.get("file_title") or "",
                    "inserted_count": inserted,
                    "message": message,
                },
            )
            _update_task_doc(
                task_id,
                {
                    "status": "done",
                    "doc_id": state.get("doc_id") or "",
                    "inserted_count": inserted,
                    "message": message,
                    "error": "",
                },
            )
    except Exception as exc:
        logger.error("导入线程异常 (task_id=%s): %s", task_id, redact_error(exc))
        task.publish("error", {"task_id": task_id, "message": "导入失败，请检查文件后重试"})
        _update_task_doc(task_id, {"status": "failed", "message": "导入失败，请检查文件后重试"})
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
        _update_task_doc(task_id, {"finished_at": datetime.now(timezone.utc)})
        logger.info("导入任务结束: task_id=%s（操作人 %s）", task_id, username)


@router.post("/upload")
async def upload(
    file: UploadFile = File(...),
    doc_type: Optional[str] = Form(None),
    file_title: Optional[str] = Form(None),
    source_org: Optional[str] = Form(None),
    effective_date: Optional[str] = Form(None),
    status: Optional[str] = Form(None),
    current_user: dict = Depends(require_admin),
) -> dict:
    """上传资料并立即启动后台导入；格式非法或超过 50MB 返回 400。"""
    filename = Path(file.filename or "").name
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTS:
        raise HTTPException(
            status_code=400,
            detail=f"不支持的文件格式：{ext or '无扩展名'}（支持 {' / '.join(SUPPORTED_EXTS)}）",
        )
    overrides = _build_overrides(doc_type, source_org, effective_date, status)
    # 导入链路用文件名主干作为资料标题（file_title 覆盖项即通过临时文件名生效）
    stem = _safe_stem(file_title.strip() if file_title and file_title.strip() else Path(filename).stem)

    task_id = uuid.uuid4().hex
    temp_dir = Path(tempfile.mkdtemp(prefix="finance_upload_"))
    target = temp_dir / f"{stem}{ext}"
    try:
        size = await _save_upload(file, target)
        mongo_client.get_db()[IMPORT_TASKS_COLLECTION].insert_one(
            {
                "task_id": task_id,
                "file_name": filename,
                "file_size": size,
                "status": "queued",
                "node": "",
                "progress": 0,
                "message": "",
                "error": "",
                "operator": current_user["username"],
                "created_at": datetime.now(timezone.utc),
                "updated_at": datetime.now(timezone.utc),
            }
        )
    except HTTPException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    except _DB_ERRORS as exc:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise service_unavailable(exc, "MongoDB") from exc

    task = _register_task(task_id)
    threading.Thread(
        target=_run_import_task,
        args=(task, target, temp_dir, overrides, current_user["username"]),
        name=f"import-{task_id[:8]}",
        daemon=True,
    ).start()
    logger.info("导入任务已创建: task_id=%s, 文件=%s (%s bytes)", task_id, filename, size)
    return {"task_id": task_id, "status": "queued"}


async def _progress_events(task_id: str, task: Optional[_Task], doc: dict) -> AsyncIterator[str]:
    """先回放已发生的事件，再实时推送；任务已结束则回放终态后直接结束。"""
    if task is None:
        # 服务重启后内存任务丢失：直接回放 MongoDB 里的终态
        if doc.get("status") == "done":
            yield format_sse(
                "final",
                {
                    "task_id": task_id,
                    "status": "done",
                    "doc_id": doc.get("doc_id") or "",
                    "inserted_count": int(doc.get("inserted_count") or 0),
                    "message": doc.get("message") or "导入完成",
                },
            )
        elif doc.get("status") == "failed":
            yield format_sse(
                "error",
                {"task_id": task_id, "message": doc.get("message") or "导入失败", "detail": doc.get("error") or ""},
            )
        else:
            yield format_sse("error", {"task_id": task_id, "message": "任务状态已丢失，请重新上传"})
        return

    queue: asyncio.Queue = asyncio.Queue()
    history = task.subscribe(asyncio.get_running_loop(), queue)
    for event, data in history:
        yield format_sse(event, data)
    if history and history[-1][0] in TERMINAL_EVENTS:
        return
    while True:
        try:
            event, data = await asyncio.wait_for(queue.get(), timeout=PING_INTERVAL_SEC)
        except asyncio.TimeoutError:
            yield PING_COMMENT
            continue
        yield format_sse(event, data)
        if event in TERMINAL_EVENTS:
            return


@router.get("/progress/{task_id}")
async def import_progress(task_id: str, current_user: dict = Depends(require_admin)):
    """SSE 推送导入进度：progress 事件 + final / error 终态；任务不存在返回 404。"""
    doc = await asyncio.to_thread(_task_doc, task_id)
    if doc is None:
        raise HTTPException(status_code=404, detail="导入任务不存在")
    return sse_response(_progress_events(task_id, _tasks.get(task_id), doc))

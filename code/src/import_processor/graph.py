"""导入图组装：n1 → n2 → n2b → n3 → n4 → n6 → n7 → END；任意节点异常即短路到 END。

统一入口 run_import()：异常不向外抛出，而是写入 state["error"] 并把 documents.import_status 置为 failed。
"""
from __future__ import annotations

import re
import uuid
from typing import Any, Callable, Optional

from langgraph.graph import END, StateGraph

from db import mongo_client
from import_processor.nodes import (
    n1_entry_validate,
    n2_parse_to_md,
    n2b_process_images,
    n3_clean_and_classify,
    n4_split_chunks,
    n6_embed_bge,
    n7_upsert_milvus,
)
from import_processor.state import ImportGraphState
from tool.logger import get_logger

logger = get_logger(__name__)

ProgressCallback = Callable[[str, int, str], None]  # (节点名, 进度百分比, 说明)

# (节点名, 节点模块, 开始进度, 进度说明)；MVP 裁剪 n5_extract_entities
NODES = [
    ("n1_entry_validate", n1_entry_validate, 5, "入口校验"),
    ("n2_parse_to_md", n2_parse_to_md, 25, "解析为 Markdown"),
    ("n2b_process_images", n2b_process_images, 40, "图表识别与上传"),
    ("n3_clean_and_classify", n3_clean_and_classify, 55, "清洗与自动分类"),
    ("n4_split_chunks", n4_split_chunks, 70, "差异化切分"),
    ("n6_embed_bge", n6_embed_bge, 82, "向量化"),
    ("n7_upsert_milvus", n7_upsert_milvus, 95, "写入向量库"),
]

_URL_QUERY_RE = re.compile(r"(https?://[^\s?\"']+)\?[^\s\"']+")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE)
_ERROR_MAX_LEN = 500


def _sanitize(message: str) -> str:
    """错误信息脱敏并截断：去掉 URL 查询串（可能含预签名签名）和 Bearer 令牌。"""
    text = _BEARER_RE.sub(r"\1<redacted>", _URL_QUERY_RE.sub(r"\1?<redacted>", str(message)))
    return text if len(text) <= _ERROR_MAX_LEN else text[:_ERROR_MAX_LEN] + "…"


def _notify(on_progress: Optional[ProgressCallback], node: str, progress: int, message: str) -> None:
    """回调进度；回调自身异常不影响导入。"""
    if on_progress is None:
        return
    try:
        on_progress(node, progress, message)
    except Exception as exc:
        logger.warning("进度回调异常（已忽略）: %s", exc)


def _mark_failed(state: ImportGraphState, error: str) -> None:
    """把失败状态写回 documents；写失败只记日志。"""
    doc_id = state.get("doc_id")
    if not doc_id:
        return
    try:
        mongo_client.upsert_document({"doc_id": doc_id, "import_status": "failed", "error": error})
    except Exception as exc:
        logger.error("写入 documents 失败状态时出错: %s", exc)


def _wrap(node_name: str, module: Any, progress: int, label: str, on_progress: Optional[ProgressCallback]):
    """包装单个导入节点：统一负责进度推送、异常捕获脱敏与失败状态落库。"""

    def _run(state: ImportGraphState) -> dict:
        """执行具体节点；一旦抛异常则截断写入 state['error']，触发短路结束。"""
        _notify(on_progress, node_name, progress, f"开始{label}")
        try:
            return module.run(state) or {}
        except Exception as exc:
            error = _sanitize(f"{type(exc).__name__}: {exc}")
            logger.error("导入节点 %s 失败: %s", node_name, error)
            _mark_failed(state, error)
            _notify(on_progress, node_name, progress, f"{label}失败: {error}")
            return {"error": error}

    return _run


def _route(next_node: Optional[str]):
    """条件边：有 error 直接到 END，否则进入下一节点。"""

    def _decide(state: ImportGraphState) -> str:
        """判断当前状态是否出现错误：有错则直接结束，无错则继续下一节点。"""
        return END if state.get("error") else next_node

    return _decide


def _build_graph(on_progress: Optional[ProgressCallback]):
    """组装并编译 LangGraph 离线导入状态图（n1 -> n2 -> n2b -> n3 -> n4 -> n6 -> n7）。"""
    builder = StateGraph(ImportGraphState)
    for node_name, module, progress, label in NODES:
        builder.add_node(node_name, _wrap(node_name, module, progress, label, on_progress))
    builder.set_entry_point(NODES[0][0])
    for i, (node_name, *_rest) in enumerate(NODES):
        next_node = NODES[i + 1][0] if i + 1 < len(NODES) else None
        if next_node is None:
            builder.add_edge(node_name, END)
        else:
            builder.add_conditional_edges(node_name, _route(next_node), {next_node: next_node, END: END})
    return builder.compile()


def run_import(
    file_path: str,
    overrides: Optional[dict] = None,
    task_id: Optional[str] = None,
    force_reparse: bool = False,
    on_progress: Optional[ProgressCallback] = None,
) -> ImportGraphState:
    """导入单个文件并返回最终状态。

    :param file_path: 本地文件路径（.pdf / .docx / .md / .txt，<= 50MB）
    :param overrides: 人工覆盖字段，可选 doc_type / status / effective_date / source_org
    :param task_id: 导入任务 ID，默认自动生成
    :param force_reparse: True 时忽略本地解析缓存，重新调用 MinerU
    :param on_progress: 进度回调 (节点名, 进度百分比, 说明)
    :return: 最终状态；失败时 state["error"] 非空，documents.import_status 为 failed
    """
    initial: ImportGraphState = {
        "task_id": task_id or uuid.uuid4().hex,
        "file_path": str(file_path),
        "overrides": dict(overrides or {}),
        "force_reparse": bool(force_reparse),
    }
    final: ImportGraphState = _build_graph(on_progress).invoke(initial)
    if final.get("error"):
        _notify(on_progress, "done", 100, f"导入失败: {final['error']}")
    else:
        _notify(on_progress, "done", 100, f"导入完成，共 {final.get('inserted_count', 0)} 个切片")
    return final

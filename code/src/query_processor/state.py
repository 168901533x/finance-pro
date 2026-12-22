"""问答图状态定义（QueryGraphState）。"""
from __future__ import annotations

from typing import Annotated, Any, TypedDict


def _merge_timings(left: dict[str, int] | None, right: dict[str, int] | None) -> dict[str, int]:
    """合并并发节点的耗时字典，避免 LangGraph 并行扇出时发生覆盖冲突。"""
    return {**(left or {}), **(right or {})}


class QueryGraphState(TypedDict, total=False):
    """在线问答链路的共享状态；各节点返回需要更新的字段。

    纯数据字典：只放可序列化的标量、列表与字典；运行期回调与开关通过 RunnableConfig 传递。
    """

    trace_id: str  # 单次问答追踪 ID
    user_id: int  # 当前用户 ID（来自 JWT），会话与日志按它隔离
    session_id: str  # 会话 ID
    original_query: str  # 用户原始提问
    history: list[dict[str, Any]]  # 近 HISTORY_ROUNDS 轮对话 [{"role", "content"}]
    rewritten_query: str  # 指代消解后的标准问题
    intent: str  # fact / advice / out_of_scope / chitchat
    doc_type_hint: list[str]  # 意图分类建议的资料类型（仅记录，不做硬过滤）

    # ---- 多路并发召回产物（n3a / n3b / n3c → n4 跨路 RRF 融合） ----
    recall_branches: list[str]  # 本次启用的召回分支列表（用于 LangGraph 动态扇出）
    hybrid_chunks: list[dict[str, Any]]  # n3a 混合检索候选
    hyde_doc: str  # n3b 生成的假设性答案
    hyde_chunks: list[dict[str, Any]]  # n3b HyDE 检索候选
    web_chunks: list[dict[str, Any]]  # n3c 博查联网搜索候选
    search_error: str  # n3a 主路检索异常信息

    retrieved_chunks: list[dict[str, Any]]  # n4 跨路 RRF 融合后的候选 Top20
    reranked_chunks: list[dict[str, Any]]  # n4 精排 + 断崖截断后的切片（3~8 条）
    top1_score: float  # 最高分（rerank 分数；降级或消融时为检索分，不参与拒答判定）
    rerank_degraded: bool  # True 表示未走通 rerank（开关关闭或 API 异常降级）
    is_refused: bool  # 是否拒答
    refuse_reason: str  # advice / out_of_scope / low_confidence / ""
    prompt_messages: list[dict[str, Any]]  # 组装好的 LLM 消息列表
    raw_answer: str  # LLM 生成的原始回答
    final_answer: str  # 最终回答（含固定话术 / 闲聊回复 / 风险提示）
    citations: list[dict[str, Any]]  # [{n, file_title, section_path, effective_date, doc_type, snippet, images}]
    check_warnings: list[str]  # 数字后校验告警（不阻塞主流程）
    node_timings_ms: Annotated[dict[str, int], _merge_timings]  # 各节点耗时（支持并发合并）
    error: str  # 异常信息，非空表示本次问答出错

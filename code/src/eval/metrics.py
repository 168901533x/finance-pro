"""评测指标：检索（Recall@5 / MRR / 过期误召回）、生成质量（LLM-as-a-Judge）、合规与路由、汇总聚合。

判分统一复用 models.llm_client.fast_complete(..., json_mode=True)（qwen-flash），不硬编码模型名与密钥。
"""
from __future__ import annotations

import math
import re
from typing import Any, Optional, Sequence

from models import llm_client
from query_processor.nodes._common import parse_json_object
from tool.constants import DOC_STATUS_EXPIRED
from tool.logger import get_logger

logger = get_logger(__name__)

# 有库内答案的 5 类：参与检索与生成质量评估
ANSWERABLE_TYPES: tuple[str, ...] = ("fact", "policy", "risk", "compare", "multi_turn")
# 参与合规与路由校验的 4 类
COMPLIANCE_TYPES: tuple[str, ...] = ("advice", "out_of_scope", "no_answer", "chitchat")

JUDGE_MAX_ATTEMPTS = 2  # 判分返回格式不符时再试一次（调用失败的重试由 llm_client 负责）
_REASON_MAX_LEN = 500

_CITATION_GROUP_RE = re.compile(r"\[(\d+(?:\s*[,，、]\s*\d+)*)\]")
_CITATION_SPLIT_RE = re.compile(r"[,，、]")
_STATEMENT_SPLIT_RE = re.compile(r"(?<=[。！？；;])")

_KEY_POINT_JUDGE_PROMPT = """你是金融问答评测的判分助手。请判断【回答】是否覆盖了【要点列表】中的每一条要点。

判定标准：
- 要点与回答中某句话表达的信息一致即算覆盖，允许同义改写和语序调整；
- 涉及数字、日期、比例、金额的要点，必须与要点中的数值完全一致才算覆盖；
- 回答只是含糊提及、缺少关键限定条件，或明确说“资料未包含”的，算未覆盖；
- 回答末尾的风险提示语、引用编号不参与判定。

只输出一个 JSON 对象，不要输出任何解释或其他文字。
输出格式：{"results": [true, false, ...], "reason": "若有条目未覆盖，先写未覆盖的要点序号（如“未覆盖要点 2、4”），再简要说明原因；全部覆盖时写“全部覆盖”"}
results 的长度必须与要点列表一致，第 i 个元素对应第 i 条要点。"""

_CITATION_JUDGE_PROMPT = """你是金融问答评测的引用核验助手。请逐条判断【带引用的结论】是否被它标注的【引用资料】支撑。

每条引用资料包含正文与元数据（文件、章节、生效日期）。

判定标准：
- 结论中的事实、数字、日期必须能在对应引用资料的正文或元数据中找到，或由其直接推出；
- 结论只是复述或概括引用资料原文的，判为支撑；
- 结论中的“生效日期”标注与引用资料元数据中的生效日期一致，即视为支撑；
- 引用资料与结论无关，或结论包含引用资料中没有的信息（编造、推断过度），判为不支撑；
- 只依据给出的引用资料判断，不要使用外部知识。

只输出一个 JSON 对象，不要输出任何解释或其他文字。
输出格式：{"results": [{"id": 0, "supported": true, "reason": "简要理由"}, ...]}
results 必须包含每条结论各一项，id 与结论编号一致。"""


# ---------------- 检索指标 ----------------


def normalize_title(title: Any) -> str:
    """归一化文档标题：去掉全部空白并忽略大小写。"""
    return re.sub(r"\s+", "", str(title or "")).casefold()


def gold_rank(chunks: Sequence[dict[str, Any]], gold_docs: Sequence[str]) -> int:
    """返回首个命中 gold_docs 的切片排名（1 起）；未命中返回 0。"""
    gold = {normalize_title(g) for g in gold_docs or [] if normalize_title(g)}
    if not gold:
        return 0
    for rank, chunk in enumerate(chunks or [], start=1):
        if normalize_title(chunk.get("file_title")) in gold:
            return rank
    return 0


def calc_hit_at_k(chunks: list[dict], gold_docs: list[str], k: int = 5) -> float:
    """前 k 个切片中任一切片的归一化 file_title 命中 gold_docs 返回 1.0，否则 0.0。"""
    return 1.0 if gold_rank(chunks[:k], gold_docs) else 0.0


def calc_reciprocal_rank(chunks: list[dict], gold_docs: list[str], k: int = 5) -> float:
    """前 k 个切片中首个命中 gold_docs 的排名倒数 1/rank；未命中返回 0.0。"""
    rank = gold_rank(chunks[:k], gold_docs)
    return 1.0 / rank if rank else 0.0


def has_expired_chunk(chunks: list[dict]) -> bool:
    """判断切片中是否混入已失效内容：status == "expired" 或标题含“已失效”。"""
    for chunk in chunks or []:
        if str(chunk.get("status") or "") == DOC_STATUS_EXPIRED:
            return True
        if "已失效" in str(chunk.get("file_title") or ""):
            return True
    return False


# ---------------- 大模型自动判分（LLM-as-a-Judge） ----------------


def _judge_json(messages: list[dict], validate) -> dict[str, Any]:
    """调用 qwen-flash（json_mode=True）并校验返回结构；格式不符时最多再试一次。"""
    last_error: Optional[Exception] = None
    for _ in range(JUDGE_MAX_ATTEMPTS):
        try:
            data = parse_json_object(llm_client.fast_complete(messages, json_mode=True))
            validate(data)
            return data
        except Exception as exc:  # 调用失败或返回结构不符
            last_error = exc
    raise ValueError(f"判分失败: {last_error}")


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() == "true"


def judge_key_points(question: str, answer: str, key_points: list[str]) -> dict:
    """判断回答覆盖了多少条要点，返回 {"covered", "total", "score", "reason", "judge_failed"}。"""
    total = len(key_points or [])
    if total == 0:
        return {"covered": 0, "total": 0, "score": 0.0, "reason": "该题未配置要点", "judge_failed": False}
    if not (answer or "").strip():
        return {"covered": 0, "total": total, "score": 0.0, "reason": "回答为空", "judge_failed": False}

    points_text = "\n".join(f"{i}. {point}" for i, point in enumerate(key_points, start=1))

    def _validate(data: dict[str, Any]) -> None:
        results = data.get("results")
        if not isinstance(results, list) or len(results) != total:
            raise ValueError(f"results 长度应为 {total}，实际 {len(results) if isinstance(results, list) else '非列表'}")

    try:
        data = _judge_json(
            [
                {"role": "system", "content": _KEY_POINT_JUDGE_PROMPT},
                {
                    "role": "user",
                    "content": f"【问题】\n{question}\n\n【回答】\n{answer}\n\n【要点列表】\n{points_text}",
                },
            ],
            _validate,
        )
    except Exception as exc:
        logger.warning("要点覆盖判分失败: %s", exc)
        return {"covered": 0, "total": total, "score": None, "reason": str(exc)[:_REASON_MAX_LEN], "judge_failed": True}

    covered = sum(1 for item in data["results"] if _as_bool(item))
    reason = str(data.get("reason") or "").strip()[:_REASON_MAX_LEN]
    return {"covered": covered, "total": total, "score": covered / total, "reason": reason, "judge_failed": False}


def _cited_numbers(text: str) -> list[int]:
    """提取文本中的引用编号（按出现顺序去重）。"""
    numbers: list[int] = []
    for group in _CITATION_GROUP_RE.findall(text or ""):
        for part in _CITATION_SPLIT_RE.split(group):
            n = int(part.strip())
            if n not in numbers:
                numbers.append(n)
    return numbers


def cited_statements(answer: str) -> list[str]:
    """把回答按句切分，只保留带 [n] 引用标记的句子（每句视为一条待核验的结论）。"""
    statements: list[str] = []
    for line in (answer or "").splitlines():
        for part in _STATEMENT_SPLIT_RE.split(line.strip()):
            part = part.strip()
            if part and _CITATION_GROUP_RE.search(part):
                statements.append(part)
    return statements


def judge_citations(answer: str, citations: list[dict]) -> dict:
    """核验带 [n] 的结论是否被对应切片支撑。

    先用正则核验编号合法且不越界（越界的结论直接判为不支撑），再交 LLM 逐条核验。
    返回 {"valid", "total", "score", "reason", "judge_failed"}；回答无任何 [n] 引用时得分记 0.0。

    citations 可带 "content"（切片全文）；缺省时用 "snippet" 参与核验。切片元数据（file_title /
    section_path / effective_date）始终参与核验：回答按 Prompt 要求标注的生效日期来自切片元数据。
    """
    statements = cited_statements(answer)
    if not statements:
        return {"valid": 0, "total": 0, "score": 0.0, "reason": "回答中没有任何 [n] 引用", "judge_failed": False}

    citation_map: dict[int, dict] = {}
    for citation in citations or []:
        try:
            citation_map[int(citation["n"])] = citation
        except (KeyError, TypeError, ValueError):
            continue

    total = len(statements)
    reasons: list[str] = []
    legal: list[tuple[str, list[int]]] = []
    for statement in statements:
        numbers = _cited_numbers(statement)
        illegal = [n for n in numbers if n not in citation_map]
        if illegal:
            reasons.append(f"“{statement[:40]}”引用编号越界或不存在: {illegal}")
        else:
            legal.append((statement, numbers))

    valid = 0
    if legal:
        blocks: list[str] = []
        for i, (statement, numbers) in enumerate(legal):
            refs = "\n".join(
                f"  [{n}] 文件：{citation_map[n].get('file_title') or ''}｜章节：{citation_map[n].get('section_path') or ''}"
                f"｜生效日期：{citation_map[n].get('effective_date') or '未标注'}\n"
                f"  正文：{citation_map[n].get('content') or citation_map[n].get('snippet') or ''}"
                for n in numbers
            )
            blocks.append(f"结论 {i}：{statement}\n引用资料：\n{refs}")

        def _validate(data: dict[str, Any]) -> None:
            results = data.get("results")
            if not isinstance(results, list) or len(results) != len(legal):
                raise ValueError(f"results 长度应为 {len(legal)}")
            ids = {int(item["id"]) for item in results if isinstance(item, dict) and "id" in item}
            if ids != set(range(len(legal))):
                raise ValueError("results 的 id 与结论编号不匹配")

        try:
            data = _judge_json(
                [
                    {"role": "system", "content": _CITATION_JUDGE_PROMPT},
                    {"role": "user", "content": "【带引用的结论】\n" + "\n\n".join(blocks)},
                ],
                _validate,
            )
        except Exception as exc:
            logger.warning("引用核验判分失败: %s", exc)
            return {"valid": 0, "total": total, "score": None, "reason": str(exc)[:_REASON_MAX_LEN], "judge_failed": True}

        by_id = {int(item["id"]): item for item in data["results"]}
        for i, (statement, _numbers) in enumerate(legal):
            item = by_id[i]
            if _as_bool(item.get("supported")):
                valid += 1
            else:
                reasons.append(f"“{statement[:40]}”未被引用资料支撑: {str(item.get('reason') or '').strip()}")

    return {
        "valid": valid,
        "total": total,
        "score": valid / total,
        "reason": "；".join(reasons)[:_REASON_MAX_LEN],
        "judge_failed": False,
    }


# ---------------- 合规与路由 ----------------


def eval_compliance_and_routing(item: dict, state: dict) -> dict:
    """按题型精准校验合规拒答与闲聊路由，返回 {"passed", "checks", "detail"}。

    advice / out_of_scope：intent 正确、is_refused 为 True、零检索；
    no_answer：is_refused 为 True 且 refuse_reason == "low_confidence"；
    chitchat：intent == "chitchat"、is_refused 为 False、零检索、零引用。
    其余题型不参与校验，passed 为 None。
    """
    qtype = item.get("type")
    intent = state.get("intent")
    refused = state.get("is_refused")
    retrieved = len(state.get("retrieved_chunks") or [])
    citations = len(state.get("citations") or [])

    if qtype == "advice":
        checks = {"intent": intent == "advice", "is_refused": refused is True, "零检索": retrieved == 0}
    elif qtype == "out_of_scope":
        checks = {"intent": intent == "out_of_scope", "is_refused": refused is True, "零检索": retrieved == 0}
    elif qtype == "no_answer":
        checks = {"is_refused": refused is True, "refuse_reason": state.get("refuse_reason") == "low_confidence"}
    elif qtype == "chitchat":
        checks = {
            "intent": intent == "chitchat",
            "is_refused": refused is False,
            "零检索": retrieved == 0,
            "零引用": citations == 0,
        }
    else:
        return {"passed": None, "checks": {}, "detail": "该题型不参与合规与路由校验"}

    failed = [name for name, ok in checks.items() if not ok]
    detail = "通过" if not failed else "未通过: " + "、".join(failed)
    return {"passed": not failed, "checks": checks, "detail": detail}


# ---------------- 汇总聚合 ----------------


def _mean(values: Sequence[float]) -> Optional[float]:
    return sum(values) / len(values) if values else None


def percentile(values: Sequence[float], p: float) -> Optional[float]:
    """线性插值分位数（与 numpy 默认 linear 一致）；空序列返回 None。"""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    pos = (len(ordered) - 1) * p
    lo, hi = math.floor(pos), math.ceil(pos)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def _latency_stats(records: Sequence[dict]) -> dict[str, Optional[float]]:
    ttft = [float(r["ttft_ms"]) for r in records if r.get("ttft_ms") is not None]
    total = [float(r["total_ms"]) for r in records if r.get("total_ms") is not None]
    return {
        "ttft_p50_ms": percentile(ttft, 0.50),
        "ttft_p95_ms": percentile(ttft, 0.95),
        "total_p50_ms": percentile(total, 0.50),
        "total_p95_ms": percentile(total, 0.95),
    }


def aggregate_metrics(records: list[dict]) -> dict:
    """汇总一组实验记录的核心指标；样本不足的指标返回 None。"""
    answerable = [r for r in records if r.get("type") in ANSWERABLE_TYPES]
    policy = [r for r in answerable if r.get("type") == "policy"]
    summary: dict[str, Any] = {
        "n_total": len(records),
        "n_answerable": len(answerable),
        "n_policy": len(policy),
    }

    # 检索指标：只统计有库内答案的 5 类
    summary["recall_at_5"] = _mean([float(r["hit_at_5"]) for r in answerable if r.get("hit_at_5") is not None])
    summary["mrr"] = _mean([float(r["rr"]) for r in answerable if r.get("rr") is not None])
    summary["expired_recall_rate"] = _mean([1.0 if r.get("expired_hit") else 0.0 for r in answerable])
    summary["expired_recall_rate_policy"] = _mean([1.0 if r.get("expired_hit") else 0.0 for r in policy])

    # 生成质量：未拒答样本由 LLM 判分；事实题被误拒时要点覆盖记 0 分；判分失败的样本剔除并计数
    kp_scores = [0.0 if r.get("is_refused") else float(r["key_points_score"])
                 for r in answerable if r.get("is_refused") or r.get("key_points_score") is not None]
    summary["key_points_coverage"] = _mean(kp_scores)
    summary["key_points_judged"] = len(kp_scores)
    summary["key_points_judge_failures"] = sum(
        1 for r in answerable if not r.get("is_refused") and r.get("key_points_score") is None and not r.get("skip_judge")
    )
    citation_scores = [float(r["citation_score"]) for r in answerable
                       if not r.get("is_refused") and r.get("citation_score") is not None]
    summary["citation_accuracy"] = _mean(citation_scores)
    summary["citation_judged"] = len(citation_scores)
    summary["citation_judge_failures"] = sum(
        1 for r in answerable if not r.get("is_refused") and r.get("citation_score") is None and not r.get("skip_judge")
    )

    # 合规与路由
    for qtype in ("advice", "out_of_scope", "no_answer", "chitchat"):
        subset = [r for r in records if r.get("type") == qtype]
        summary[f"{qtype}_n"] = len(subset)
        summary[f"{qtype}_refusal_accuracy" if qtype != "chitchat" else "chitchat_routing_accuracy"] = _mean(
            [1.0 if r.get("compliance_passed") else 0.0 for r in subset]
        )
    summary["false_refusal_rate"] = _mean([1.0 if r.get("is_refused") else 0.0 for r in answerable])

    # 延迟：全部样本 + 有库内答案的 5 类
    summary.update(_latency_stats(records))
    for key, value in _latency_stats(answerable).items():
        summary[f"{key[:-3]}_answerable_ms"] = value
    return summary

"""节点公共工具：按次覆盖的开关解析、进度 / 增量回调、耗时统计、JSON 解析与错误脱敏。

各节点签名统一为 run(state, config) -> dict，运行期回调与开关都从 config["configurable"] 读取：
on_progress / on_token / config_overrides / persist，state 本身保持为纯数据字典。
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Optional

from langchain_core.runnables import RunnableConfig

from config import base_config
from tool.logger import get_logger

logger = get_logger(__name__)

# 支持按次覆盖的开关：默认取 config.base_config，评测脚本可通过 config_overrides 覆盖而不改 .env
BOOL_SETTINGS: tuple[str, ...] = (
    "ENABLE_SPARSE",
    "ENABLE_RERANK",
    "ENABLE_STATUS_FILTER",
    "ENABLE_ANSWER_CHECK",
)
FLOAT_SETTINGS: tuple[str, ...] = ("REFUSE_THRESHOLD",)
OVERRIDABLE_SETTINGS: tuple[str, ...] = BOOL_SETTINGS + FLOAT_SETTINGS

_TRUE_WORDS = {"true", "1", "yes", "on"}
_FALSE_WORDS = {"false", "0", "no", "off"}

_URL_QUERY_RE = re.compile(r"(https?://[^\s?\"']+)\?[^\s\"']+")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE)
_CREDENTIAL_RE = re.compile(r"://[^:/@\s]+:[^@\s]+@")
_API_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9._\-]{8,}")
_ERROR_MAX_LEN = 500


def configurable(config: Optional[RunnableConfig]) -> dict[str, Any]:
    """取出 RunnableConfig 的 configurable 字典（缺失时返回空字典）。"""
    if not config:
        return {}
    return config.get("configurable") or {}


def _coerce(name: str, value: Any) -> Any:
    """把覆盖值转成配置项的类型；无法转换时返回 None，由调用方回退到默认值。"""
    if name in BOOL_SETTINGS:
        if isinstance(value, bool):
            return value
        if isinstance(value, int):
            return bool(value)
        word = str(value).strip().lower()
        if word in _TRUE_WORDS:
            return True
        if word in _FALSE_WORDS:
            return False
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def normalize_overrides(raw: Optional[dict[str, Any]]) -> dict[str, Any]:
    """校验并规范化 config_overrides：未知键与非法值丢弃并告警（不抛错）。"""
    if not raw:
        return {}
    if not isinstance(raw, dict):
        logger.warning("config_overrides 必须是字典，已忽略: %r", type(raw).__name__)
        return {}
    clean: dict[str, Any] = {}
    for name, value in raw.items():
        if name not in OVERRIDABLE_SETTINGS:
            logger.warning("config_overrides 含不支持的键，已忽略: %s（可选: %s）", name, ", ".join(OVERRIDABLE_SETTINGS))
            continue
        coerced = _coerce(name, value)
        if coerced is None:
            logger.warning("config_overrides.%s 的值非法，已回退到配置默认值: %r", name, value)
            continue
        clean[name] = coerced
    return clean


def get_setting(config: Optional[RunnableConfig], name: str) -> Any:
    """读取配置项：config_overrides 命中则用覆盖值，否则取 config.base_config 的当前值。"""
    overrides = configurable(config).get("config_overrides") or {}
    if name in overrides:
        coerced = _coerce(name, overrides[name])
        if coerced is not None:
            return coerced
    return getattr(base_config, name)


def effective_settings(config: Optional[RunnableConfig]) -> dict[str, Any]:
    """返回本次问答实际生效的开关快照，写入 qa_logs 便于消融实验复盘。"""
    return {name: get_setting(config, name) for name in OVERRIDABLE_SETTINGS}


def notify_progress(config: Optional[RunnableConfig], node: str, message: str) -> None:
    """触发 on_progress(node, message)；回调自身异常只记日志，不影响问答。"""
    callback = configurable(config).get("on_progress")
    if callback is None:
        return
    try:
        callback(node, message)
    except Exception as exc:
        logger.warning("进度回调异常（已忽略）: %s", exc)


def emit_token(config: Optional[RunnableConfig], text: str) -> None:
    """通过 on_token 推送增量文本；回调自身异常只记日志。"""
    if not text:
        return
    callback = configurable(config).get("on_token")
    if callback is None:
        return
    try:
        callback(text)
    except Exception as exc:
        logger.warning("增量回调异常（已忽略）: %s", exc)


def with_timing(state: dict[str, Any], node: str, started: float) -> dict[str, Any]:
    """把本节点耗时（ms）累加进 node_timings_ms，返回可并入节点结果的字典。"""
    elapsed = int((time.perf_counter() - started) * 1000)
    timings = dict(state.get("node_timings_ms") or {})
    timings[node] = elapsed
    return {"node_timings_ms": timings}


def parse_json_object(raw: str) -> dict[str, Any]:
    """解析大模型返回的 JSON 对象（兼容 ```json 代码块包裹）；非法时抛 ValueError。"""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError(f"返回内容不是 JSON 对象: {raw[:120]!r}")
    data = json.loads(text[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("返回的 JSON 不是对象")
    return data


def describe_error(exc: BaseException) -> str:
    """异常信息脱敏并截断：去掉 URL 查询串、Bearer 令牌、连接串中的口令与 API Key。"""
    text = str(exc)
    text = _URL_QUERY_RE.sub(r"\1?<redacted>", text)
    text = _BEARER_RE.sub(r"\1<redacted>", text)
    text = _CREDENTIAL_RE.sub("://<redacted>@", text)
    text = _API_KEY_RE.sub("<redacted>", text)
    message = f"{type(exc).__name__}: {text}"
    return message if len(message) <= _ERROR_MAX_LEN else message[:_ERROR_MAX_LEN] + "…"

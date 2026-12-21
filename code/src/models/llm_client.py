"""Qwen 大模型调用封装（DashScope OpenAI 兼容接口）：同步、JSON 模式、流式。

重试策略（PRD 第 12 节）：调用失败后指数退避重试 2 次；改写、意图分类等节点失败时由上层降级。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Iterator, Optional, Sequence

import openai

from config import model_config
from tool.exceptions import ModelError
from tool.logger import get_logger

logger = get_logger(__name__)

MAX_RETRIES = 2  # 失败后的重试次数（不含首次调用）
RETRY_BASE_DELAY_SEC = 1.0  # 指数退避基数：1s、2s

_client: Optional[openai.OpenAI] = None
_lock = threading.Lock()


def get_client() -> openai.OpenAI:
    """获取 OpenAI 兼容客户端单例（线程安全）。"""
    global _client
    if _client is None:
        with _lock:
            if _client is None:
                if not model_config.OPENAI_API_KEY:
                    raise ModelError("OPENAI_API_KEY 未配置，请在 code/.env 中填写")
                _client = openai.OpenAI(
                    api_key=model_config.OPENAI_API_KEY,
                    base_url=model_config.OPENAI_API_BASE,
                    timeout=model_config.LLM_TIMEOUT_SEC,
                )
                logger.info(
                    "LLM 客户端已创建: base_url=%s, timeout=%ss",
                    model_config.OPENAI_API_BASE,
                    model_config.LLM_TIMEOUT_SEC,
                )
    return _client


def _check_messages(messages: Sequence[dict[str, Any]]) -> None:
    if not messages:
        raise ValueError("messages 不能为空")
    for i, msg in enumerate(messages):
        if not isinstance(msg, dict) or "role" not in msg or "content" not in msg:
            raise ValueError(f"messages[{i}] 必须是包含 role 和 content 的字典")


def _is_retryable(exc: Exception) -> bool:
    """4xx 客户端错误（鉴权、参数错误）重试无意义；限流(429)、超时、网络错误和服务端错误可重试。"""
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and 400 <= status < 500 and status != 429:
        return False
    return True


def _create_completion(messages: Sequence[dict[str, Any]], model: str, temperature: float,
                       json_mode: bool, stream: bool):
    kwargs: dict[str, Any] = {
        "model": model,
        "messages": list(messages),
        "temperature": temperature,
        "stream": stream,
    }
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}
    return get_client().chat.completions.create(**kwargs)


def chat_complete(
    messages: Sequence[dict[str, Any]],
    model: Optional[str] = None,
    temperature: Optional[float] = None,
    json_mode: bool = False,
) -> str:
    """同步调用大模型，返回完整文本；默认使用 LLM_MODEL(qwen-plus)。

    :param json_mode: True 时要求模型输出 JSON 对象（response_format={"type": "json_object"}）。
    :raises ModelError: 重试 MAX_RETRIES 次后仍失败
    """
    _check_messages(messages)
    model = model or model_config.LLM_MODEL
    temperature = model_config.LLM_TEMPERATURE if temperature is None else temperature

    last_exc: Optional[Exception] = None
    for attempt in range(MAX_RETRIES + 1):
        try:
            response = _create_completion(messages, model, temperature, json_mode, stream=False)
            content = response.choices[0].message.content
            return content or ""
        except Exception as exc:
            last_exc = exc
            if attempt >= MAX_RETRIES or not _is_retryable(exc):
                break
            delay = RETRY_BASE_DELAY_SEC * (2 ** attempt)
            logger.warning("LLM 调用失败（第 %s 次），%ss 后重试: %s", attempt + 1, delay, exc)
            time.sleep(delay)
    raise ModelError(f"LLM 调用失败 (model={model}, 重试 {MAX_RETRIES} 次): {last_exc}") from last_exc


def fast_complete(
    messages: Sequence[dict[str, Any]],
    temperature: float = 0.0,
    json_mode: bool = False,
) -> str:
    """使用 LLM_FAST_MODEL(qwen-flash) 的快捷调用：用于改写、意图分类、自动分类、闲聊等轻量任务。"""
    return chat_complete(
        messages,
        model=model_config.LLM_FAST_MODEL,
        temperature=temperature,
        json_mode=json_mode,
    )


def chat_stream(
    messages: Sequence[dict[str, Any]],
    model: Optional[str] = None,
    temperature: Optional[float] = None,
) -> Iterator[str]:
    """流式生成器：逐块 yield 文本增量，供带引用答案生成与闲聊节点使用。

    流式不做重试（重试会重复输出已推送的内容）；失败抛 ModelError，由上层推送 error 事件。
    """
    _check_messages(messages)
    model = model or model_config.LLM_MODEL
    temperature = model_config.LLM_TEMPERATURE if temperature is None else temperature
    try:
        stream = _create_completion(messages, model, temperature, json_mode=False, stream=True)
        for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta.content
            if delta:
                yield delta
    except ModelError:
        raise
    except Exception as exc:
        raise ModelError(f"LLM 流式调用失败 (model={model}): {exc}") from exc

"""Qwen 大模型调用封装（DashScope OpenAI 兼容接口）：同步、JSON 模式、流式。

重试策略（PRD 第 12 节）：调用失败后指数退避重试 2 次；改写、意图分类等节点失败时由上层降级。
"""
from __future__ import annotations

import base64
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


_IMAGE_CAPTION_SYSTEM_PROMPT = """你是金融知识库的专业图表解析助手。请结合提供的文档标题、章节标题和前后文，对图片内容进行客观、准确的结构化文字描述。

要求：
1. 若图片仅为公司 Logo、纯装饰图案、页眉页脚图标、分割线、二维码或公章（不含实质业务数据或流程信息），只输出英文单词 SKIP，不要输出任何其他内容。
2. 若图片为数据图表（柱状图、折线图、饼图、表格图、流程图等），请结合上下文给出 1 段清晰、简洁、可检索的中文描述：
   - 先说明图表主题及归属产品/机构/统计截止时间（若上下文或图中有体现）；
   - 再逐项列出关键数据（年份/类别、精确数值及单位，如 %、亿元等）或流程步骤；
   - 严禁猜测或编造图中未显示或模糊不清的数字；若某处数值确实看不清，明确写“图中无法辨认”；
   - 不做任何投资建议或主观评价，只陈述客观事实。"""


def describe_image(
    image_bytes: bytes,
    mime_type: str = "image/jpeg",
    context_hint: str = "",
    model: Optional[str] = None,
) -> str:
    """调用视觉大模型（默认 qwen-vl-plus）结合上下文解析金融图表。

    :return: 结构化中文描述；纯装饰图/Logo 返回空串；调用失败抛 ModelError（由上层节点降级跳过）
    """
    if not image_bytes:
        return ""
    model = model or model_config.VLM_MODEL
    b64 = base64.b64encode(image_bytes).decode("ascii")
    user_text = "请结合以下文档上下文解析这张金融文档图片："
    if context_hint.strip():
        user_text = f"{user_text}\n\n{context_hint.strip()}"
    messages = [
        {"role": "system", "content": _IMAGE_CAPTION_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": user_text},
                {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64}"}},
            ],
        },
    ]
    raw = chat_complete(messages, model=model, temperature=0.1, json_mode=False).strip()
    if not raw or raw.upper() == "SKIP" or raw.upper().startswith("SKIP"):
        return ""
    return raw

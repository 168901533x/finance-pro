"""Web 层公共工具：错误脱敏与数据库不可用映射（绝不把密钥、口令或连接串写进日志与响应）。"""
from __future__ import annotations

import re

from fastapi import HTTPException

from tool.logger import get_logger

logger = get_logger(__name__)

_MAX_LEN = 300
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)(password|passwd|pwd|secret|token|api[_-]?key)\s*[=:]\s*[^\s,;)\"']+"
)
_CREDENTIAL_RE = re.compile(r"://[^:/@\s]+:[^@\s]+@")
_API_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9._\-]{8,}")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE)


def redact_error(exc: BaseException) -> str:
    """日志用：脱敏异常文本（口令、令牌、API Key、连接串凭据）并截断，不带堆栈。"""
    text = str(exc)
    text = _SECRET_ASSIGN_RE.sub(r"\1=<redacted>", text)
    text = _CREDENTIAL_RE.sub("://<redacted>@", text)
    text = _API_KEY_RE.sub("<redacted>", text)
    text = _BEARER_RE.sub(r"\1<redacted>", text)
    message = f"{type(exc).__name__}: {text}"
    return message if len(message) <= _MAX_LEN else message[:_MAX_LEN] + "…"


def service_unavailable(exc: BaseException, component: str, *, log: bool = True) -> HTTPException:
    """把数据库 / 存储中间件异常映射为 HTTP 503；响应体只含友好提示。"""
    if log:
        logger.error("%s 不可用: %s", component, redact_error(exc))
    return HTTPException(status_code=503, detail=f"{component} 暂不可用，请稍后再试")

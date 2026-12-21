"""SSE 工具：标准事件格式化与带防缓冲响应头的 StreamingResponse。"""
from __future__ import annotations

import json
from typing import AsyncIterator

from fastapi.responses import StreamingResponse

# 反向代理（nginx 等）默认会缓冲响应，必须显式关闭，否则前端收不到实时增量
SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}
PING_INTERVAL_SEC = 15  # 长时间无事件时发送注释行保活
PING_COMMENT = ": ping\n\n"


def format_sse(event: str, data: dict) -> str:
    """按标准 SSE 格式输出一个事件。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


def sse_response(generator: AsyncIterator[str]) -> StreamingResponse:
    """把异步生成器包装成 text/event-stream 响应。"""
    return StreamingResponse(generator, media_type="text/event-stream", headers=SSE_HEADERS)

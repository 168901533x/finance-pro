"""健康检查（公开免鉴权）：逐项安全探活 Milvus / MongoDB / MinIO / MySQL / bge-m3。

只返回 ok / error / loaded / not_loaded 等状态词，绝不返回地址、账号、口令或异常详情。
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Callable

from fastapi import APIRouter

from config import model_config
from config.milvus_config import CHUNKS_COLLECTION
from config.minio_config import BUCKET_NAME
from db import milvus_client, minio_client, mongo_client, mysql_client
from models import embedder
from tool.logger import get_logger
from web.api._common import redact_error

logger = get_logger(__name__)

router = APIRouter(tags=["health"])

PROBE_TIMEOUT_SEC = 5


def _probe_milvus() -> str:
    milvus_client.get_client().has_collection(CHUNKS_COLLECTION)
    return "ok"


def _probe_mongodb() -> str:
    mongo_client.get_client().admin.command("ping")
    return "ok"


def _probe_minio() -> str:
    minio_client.get_client().bucket_exists(BUCKET_NAME)
    return "ok"


def _probe_mysql() -> str:
    with mysql_client.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
    return "ok"


def _probe_bge_m3() -> str:
    """已加载返回 loaded；权重目录存在但尚未加载返回 not_loaded（首次查询时自动加载）。"""
    if getattr(embedder, "_model", None) is not None:
        return "loaded"
    path = model_config.BGE_M3_PATH
    return "not_loaded" if path and Path(path).is_dir() else "unavailable"


PROBES: dict[str, Callable[[], str]] = {
    "milvus": _probe_milvus,
    "mongodb": _probe_mongodb,
    "minio": _probe_minio,
    "mysql": _probe_mysql,
    "bge_m3": _probe_bge_m3,
}


async def _safe_probe(name: str, probe: Callable[[], str]) -> str:
    """单个探活：异常或超时只返回状态词，细节仅进脱敏日志。"""
    try:
        return await asyncio.wait_for(asyncio.to_thread(probe), timeout=PROBE_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        logger.warning("健康检查 %s 超时", name)
        return "timeout"
    except Exception as exc:
        logger.warning("健康检查 %s 失败: %s", name, redact_error(exc))
        return "error"


@router.get("/api/health")
async def health() -> dict:
    """返回各组件状态；四项中间件全 ok 且 bge-m3 可用时 status 为 ok，否则为 degraded。"""
    names = list(PROBES)
    results = await asyncio.gather(*(_safe_probe(name, PROBES[name]) for name in names))
    status = dict(zip(names, results))
    middleware_ok = all(status[name] == "ok" for name in ("milvus", "mongodb", "minio", "mysql"))
    bge_ok = status["bge_m3"] in ("loaded", "not_loaded")
    return {"status": "ok" if middleware_ok and bge_ok else "degraded", **status}

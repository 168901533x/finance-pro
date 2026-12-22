"""MinIO 客户端：建桶、上传本地文件与文本（raw / md / images 路径由导入链路拼装）。

强隔离约定：本模块只操作 finance-kb 桶，不触碰任何旧项目桶。
"""
from __future__ import annotations

import io
import mimetypes
import threading
from pathlib import Path
from typing import Optional

from minio import Minio

from config import minio_config
from tool.exceptions import ConfigError, DBError
from tool.logger import get_logger

logger = get_logger(__name__)

_client: Optional[Minio] = None
_lock = threading.Lock()


def get_client() -> Minio:
    """获取 MinIO 单例客户端。"""
    global _client
    if _client is None:
        with _lock:
            if _client is None:
                if not minio_config.MINIO_ENDPOINT:
                    raise ConfigError("MINIO_ENDPOINT 未配置，请在 code/.env 中填写")
                if not minio_config.ACCESS_KEY or not minio_config.SECRET_KEY:
                    raise ConfigError("MINIO_ACCESS_KEY / MINIO_SECRET_KEY 未配置，请在 code/.env 中填写")
                _client = Minio(
                    minio_config.MINIO_ENDPOINT,
                    access_key=minio_config.ACCESS_KEY,
                    secret_key=minio_config.SECRET_KEY,
                    secure=minio_config.SECURE,
                )
                logger.info(
                    "MinIO 客户端已创建: %s (secure=%s)", minio_config.MINIO_ENDPOINT, minio_config.SECURE
                )
    return _client


def ensure_bucket(bucket_name: str = minio_config.BUCKET_NAME) -> str:
    """确保桶存在，不存在则创建；返回桶名。"""
    client = get_client()
    try:
        if client.bucket_exists(bucket_name):
            logger.info("MinIO 桶已存在: %s", bucket_name)
        else:
            client.make_bucket(bucket_name)
            logger.info("MinIO 桶已创建: %s", bucket_name)
    except Exception as exc:
        raise DBError(f"创建 MinIO 桶 {bucket_name} 失败: {exc}") from exc
    return bucket_name


def upload_file(object_key: str, local_path: str, content_type: Optional[str] = None) -> str:
    """上传本地文件到指定 object_key，返回 object_key。"""
    path = Path(local_path)
    if not path.is_file():
        raise FileNotFoundError(f"待上传文件不存在: {local_path}")
    if not object_key:
        raise ValueError("object_key 不能为空")
    content_type = content_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    try:
        get_client().fput_object(
            minio_config.BUCKET_NAME,
            object_key,
            str(path),
            content_type=content_type,
        )
    except Exception as exc:
        raise DBError(f"上传 MinIO 对象失败 ({object_key}): {exc}") from exc
    logger.info("MinIO 已上传文件: %s (%s bytes)", object_key, path.stat().st_size)
    return object_key


def upload_text(object_key: str, text: str, content_type: str = "text/markdown; charset=utf-8") -> str:
    """上传文本内容（默认按 Markdown 处理）到指定 object_key，返回 object_key。"""
    if not object_key:
        raise ValueError("object_key 不能为空")
    if text is None:
        raise ValueError("text 不能为 None")
    data = text.encode("utf-8")
    try:
        get_client().put_object(
            minio_config.BUCKET_NAME,
            object_key,
            io.BytesIO(data),
            length=len(data),
            content_type=content_type,
        )
    except Exception as exc:
        raise DBError(f"上传 MinIO 文本失败 ({object_key}): {exc}") from exc
    logger.info("MinIO 已上传文本: %s (%s bytes)", object_key, len(data))
    return object_key


def delete_object(object_key: str, bucket_name: str = minio_config.BUCKET_NAME) -> bool:
    """删除 MinIO 中的指定对象；桶或对象不存在时幂等返回 False。"""
    if not object_key:
        return False
    client = get_client()
    try:
        if not client.bucket_exists(bucket_name):
            return False
        client.remove_object(bucket_name, object_key)
    except Exception as exc:
        raise DBError(f"删除 MinIO 对象失败 ({object_key}): {exc}") from exc
    logger.info("MinIO 已删除对象: %s", object_key)
    return True


def upload_bytes(object_key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
    """上传二进制字节流（如文档内嵌图片）到指定 object_key，返回 object_key。"""
    if not object_key:
        raise ValueError("object_key 不能为空")
    if data is None:
        raise ValueError("data 不能为 None")
    try:
        get_client().put_object(
            minio_config.BUCKET_NAME,
            object_key,
            io.BytesIO(data),
            length=len(data),
            content_type=content_type,
        )
    except Exception as exc:
        raise DBError(f"上传 MinIO 二进制对象失败 ({object_key}): {exc}") from exc
    logger.info("MinIO 已上传对象: %s (%s bytes)", object_key, len(data))
    return object_key


def get_object_bytes(object_key: str, bucket_name: str = minio_config.BUCKET_NAME) -> tuple[bytes, str]:
    """读取 MinIO 对象字节与 Content-Type；不存在时抛出 FileNotFoundError。"""
    if not object_key:
        raise FileNotFoundError("object_key 不能为空")
    client = get_client()
    response = None
    try:
        response = client.get_object(bucket_name, object_key)
        content_type = response.headers.get("Content-Type") or mimetypes.guess_type(object_key)[0] or "application/octet-stream"
        return response.read(), content_type
    except Exception as exc:
        code = getattr(exc, "code", "")
        if code in ("NoSuchKey", "NoSuchBucket"):
            raise FileNotFoundError(f"MinIO 对象不存在: {object_key}") from exc
        raise DBError(f"读取 MinIO 对象失败 ({object_key}): {exc}") from exc
    finally:
        if response is not None:
            response.close()
            response.release_conn()


def delete_prefix(prefix: str, bucket_name: str = minio_config.BUCKET_NAME) -> list[str]:
    """按前缀批量删除 MinIO 对象（如 images/{file_md5}/），返回已删除的 object_key 列表。"""
    if not prefix:
        return []
    client = get_client()
    deleted: list[str] = []
    try:
        if not client.bucket_exists(bucket_name):
            return []
        for obj in client.list_objects(bucket_name, prefix=prefix, recursive=True):
            client.remove_object(bucket_name, obj.object_name)
            deleted.append(obj.object_name)
    except Exception as exc:
        raise DBError(f"按前缀删除 MinIO 对象失败 ({prefix}): {exc}") from exc
    if deleted:
        logger.info("MinIO 按前缀 %s 删除对象 %s 个", prefix, len(deleted))
    return deleted

"""MinIO 配置：API 端点、凭证与本项目专用桶名。

只允许操作 finance-kb 桶；旧项目的 knowledge-base 等桶严禁触碰。
"""
from __future__ import annotations

import os

from config import base_config  # noqa: F401  确保 .env 已加载

MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT", "").strip()
ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "").strip()
SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "").strip()
BUCKET_NAME = "finance-kb"
SECURE = os.getenv("MINIO_SECURE", "false").strip().lower() == "true"

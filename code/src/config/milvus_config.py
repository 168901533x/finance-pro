"""Milvus 配置：连接地址与本项目专用集合名。

只允许操作 fin_chunks；旧项目的 kb_chunks / kb_item_names / demo_collection 等集合严禁触碰。
"""
from __future__ import annotations

import os

from config import base_config  # noqa: F401  确保 .env 已加载

MILVUS_URL = os.getenv("MILVUS_URL", "").strip()
CHUNKS_COLLECTION = "fin_chunks"

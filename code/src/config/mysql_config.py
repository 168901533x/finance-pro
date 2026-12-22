"""MySQL 配置：连接参数、finance_kb 库名与初始管理员账号。

密码与初始管理员口令只从 .env 读取。
"""
from __future__ import annotations

import os

from config import base_config  # noqa: F401  确保 .env 已加载

MYSQL_HOST = os.getenv("MYSQL_HOST", "").strip()
PORT = int(os.getenv("MYSQL_PORT", "3306").strip() or 3306)
USER = os.getenv("MYSQL_USER", "").strip()
PASSWORD = os.getenv("MYSQL_PASSWORD", "")
DB = os.getenv("MYSQL_DB", "").strip() or "finance_kb"

ADMIN_INIT_USER = os.getenv("ADMIN_INIT_USER", "").strip()
ADMIN_INIT_PASSWORD = os.getenv("ADMIN_INIT_PASSWORD", "")

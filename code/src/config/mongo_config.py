"""MongoDB 配置：连接地址、finance_kb 库名与本项目三个集合名。

只允许操作 finance_kb 库；旧项目的 kb001 等库严禁触碰。
"""
from __future__ import annotations

import os

from config import base_config  # noqa: F401  确保 .env 已加载

MONGO_URL = os.getenv("MONGO_URL", "").strip()
MONGO_DB_NAME = "finance_kb"

DOCUMENTS_COLLECTION = "documents"
CHAT_HISTORY_COLLECTION = "chat_history"
QA_LOGS_COLLECTION = "qa_logs"
IMPORT_TASKS_COLLECTION = "import_tasks"  # Web 导入任务的进度与终态记录（PRD 8.2）

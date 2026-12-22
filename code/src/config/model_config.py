"""模型配置：Qwen（DashScope 兼容接口）/ qwen3.7-text-rerank / 本地 bge-m3 / MinerU。

密钥只从 .env 读取；地址与模型名在代码内给出默认值，.env 可覆盖。
"""
from __future__ import annotations

import os

from config import base_config  # noqa: F401  确保 .env 已加载

# ---- Qwen 大模型与重排（阿里云百炼，OpenAI 兼容模式） ----
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
OPENAI_API_BASE = (
    os.getenv("OPENAI_API_BASE", "").strip()
    or "https://dashscope.aliyuncs.com/compatible-mode/v1"
)
LLM_MODEL = os.getenv("LLM_MODEL", "").strip() or "qwen-plus"
LLM_FAST_MODEL = os.getenv("LLM_FAST_MODEL", "").strip() or "qwen-flash"
VLM_MODEL = os.getenv("VLM_MODEL", "").strip() or "qwen3-vl-plus"
# 重排模型：qwen3.7-text-rerank（gte-rerank 在当前百炼账号下返回 403 AccessDenied）
RERANK_MODEL = os.getenv("RERANK_MODEL", "").strip() or "qwen3.7-text-rerank"
LLM_TEMPERATURE = base_config._env_float("LLM_TEMPERATURE", 0.1)
LLM_TIMEOUT_SEC = base_config._env_int("LLM_TIMEOUT_SEC", 30)

# ---- 本地 bge-m3 嵌入（PRD 6.5） ----
BGE_M3_PATH = os.getenv("BGE_M3_PATH", "").strip()
BGE_DEVICE = os.getenv("BGE_DEVICE", "").strip() or "cuda:0"
BGE_USE_FP16 = os.getenv("BGE_USE_FP16", "true").strip().lower() == "true"
EMBED_BATCH_SIZE = 16
EMBED_MAX_LENGTH = 1024

# ---- MinerU PDF 解析 ----
MINERU_API_TOKEN = os.getenv("MINERU_API_TOKEN", "").strip()
MINERU_BASE_URL = os.getenv("MINERU_BASE_URL", "").strip() or "https://mineru.net/api/v4"

# ---- 博查联网搜索（默认关闭，ENABLE_WEB_SEARCH=true 时启用） ----
BOCHA_API_KEY = os.getenv("BOCHA_API_KEY", "").strip()
BOCHA_SEARCH_URL = os.getenv("BOCHA_SEARCH_URL", "").strip() or "https://api.bochaai.com/v1/web-search"

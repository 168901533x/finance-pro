"""基础配置：加载 code/.env，定义切分、检索、重排拒答、会话、JWT 与消融开关。

敏感项（密钥、地址）只从 code/.env 读取，代码内不写死；
本文件中的数值是 PRD 第 14 节的默认值，评测脚本可按实验组动态覆盖。
"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

from tool.exceptions import ConfigError
from tool.logger import get_logger

logger = get_logger(__name__)

# code/src/config/base_config.py -> parents[2] 即 code/ 目录
CODE_DIR = Path(__file__).resolve().parents[2]
ENV_PATH = CODE_DIR / ".env"

if ENV_PATH.is_file():
    # override=False：已存在的系统环境变量优先，便于评测时临时覆盖
    load_dotenv(ENV_PATH, override=False)
else:
    logger.warning("未找到 %s，敏感配置将只从系统环境变量读取", ENV_PATH)


def _env_int(name: str, default: int) -> int:
    """读取整数类型环境变量；未配置时返回默认值。"""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} 必须是整数，当前值: {raw!r}") from exc


def _env_float(name: str, default: float) -> float:
    """读取浮点数类型环境变量；未配置时返回默认值。"""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} 必须是数字，当前值: {raw!r}") from exc


def _env_bool(name: str, default: bool) -> bool:
    """读取布尔类型环境变量（支持 true/1/yes/on）；未配置时返回默认值。"""
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("true", "1", "yes", "on")


# ---- 切分参数（PRD 6.2） ----
MAX_CHUNK_LEN = 800
MIN_CHUNK_LEN = 200
CHUNK_OVERLAP = 50

# ---- 检索参数（PRD 7.3） ----
DENSE_TOPK = 30
SPARSE_TOPK = 30
RRF_K = 60
FUSION_TOPK = 20

# ---- 重排与拒答（PRD 7.4） ----
RERANK_MIN_KEEP = 3
RERANK_MAX_KEEP = 8
CLIFF_ABS = 0.15
CLIFF_REL = 0.25
REFUSE_THRESHOLD = _env_float("REFUSE_THRESHOLD", 0.3)

# ---- 会话与上下文预算（PRD 7.1） ----
HISTORY_ROUNDS = _env_int("HISTORY_ROUNDS", 5)
CHITCHAT_HISTORY_ROUNDS = 3
MAX_CONTEXT_CHARS = _env_int("MAX_CONTEXT_CHARS", 8000)  # 组装引用 Prompt 时的参考资料字符总上限

# ---- JWT（密钥只从 .env 读取，无默认值） ----
JWT_SECRET = os.getenv("JWT_SECRET", "").strip()
JWT_EXPIRE_HOURS = _env_int("JWT_EXPIRE_HOURS", 24)

# ---- 消融与扩展开关（PRD 11.3） ----
ENABLE_SPARSE = True
ENABLE_RERANK = _env_bool("ENABLE_RERANK", True)
ENABLE_STATUS_FILTER = _env_bool("ENABLE_STATUS_FILTER", True)
ENABLE_IMAGE_CAPTION = _env_bool("ENABLE_IMAGE_CAPTION", True)
ENABLE_HYDE = _env_bool("ENABLE_HYDE", False)
ENABLE_WEB_SEARCH = _env_bool("ENABLE_WEB_SEARCH", False)
WEB_SEARCH_TOPK = 5
ENABLE_ENTITY_FILTER = False
ENABLE_ANSWER_CHECK = False


def get_jwt_secret() -> str:
    """返回 JWT 密钥；未配置则报错，绝不使用代码内置的兜底密钥。"""
    if not JWT_SECRET:
        raise ConfigError("JWT_SECRET 未配置，请在 code/.env 中填写随机长串")
    if len(JWT_SECRET) < 32:
        logger.warning("JWT_SECRET 长度不足 32 位，建议更换为更长的随机串")
    return JWT_SECRET

"""FastAPI 入口：注册路由、配置 CORS、挂载静态页面。

启动（在 code/ 目录下）：
    uvicorn src.web.api.main:app --host 0.0.0.0 --port 8000
"""
from __future__ import annotations

import os
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path

# code/src：让 `uvicorn src.web.api.main:app` 与 `PYTHONPATH=code/src` 两种启动方式都能 import config / db / ...
SRC_DIR = Path(__file__).resolve().parents[2]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from fastapi import FastAPI  # noqa: E402
from fastapi.exceptions import RequestValidationError  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import JSONResponse, RedirectResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402

from db import mysql_client  # noqa: E402
from models import embedder  # noqa: E402
from tool.logger import get_logger  # noqa: E402
from web.api import auth_routes, chat_routes, document_routes, health_routes, import_routes  # noqa: E402
from web.api._common import redact_error  # noqa: E402

logger = get_logger(__name__)

PAGES_DIR = SRC_DIR / "web" / "pages"
# 允许跨域的前端来源（逗号分隔）；默认 * 便于本地开发，生产环境请在环境变量里收紧
CORS_ORIGINS = [origin.strip() for origin in os.getenv("CORS_ORIGINS", "*").split(",") if origin.strip()]


def _warm_up_bge_m3() -> None:
    """后台预加载 bge-m3，避免第一条问答等待模型加载。"""
    try:
        embedder.get_model()
        logger.info("bge-m3 预加载完成")
    except Exception as exc:
        logger.warning("bge-m3 预加载失败（首次问答时会重试）: %s", redact_error(exc))


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """启动时初始化 users 表与默认管理员（只打印初始化结果，绝不打印密码），并后台预加载 bge-m3。"""
    try:
        created = mysql_client.init_users_table()
        logger.info("users 表初始化完成（%s）", "本次新建了管理员账号" if created else "管理员账号已存在或未配置")
    except Exception as exc:
        logger.error("users 表初始化失败，登录注册暂不可用: %s", redact_error(exc))
    threading.Thread(target=_warm_up_bge_m3, name="bge-m3-warmup", daemon=True).start()
    yield


app = FastAPI(title="金融知识库问答系统", version="1.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=False,  # 鉴权走 Bearer Token，不使用 Cookie
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(RequestValidationError)
async def _validation_exception_handler(_request, exc: RequestValidationError) -> JSONResponse:
    """422 响应只保留字段位置与错误类型，不回显用户输入（避免把密码写进响应体或中间件日志）。"""
    errors = [
        {"loc": list(error.get("loc", ())), "msg": error.get("msg", ""), "type": error.get("type", "")}
        for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": errors})


app.include_router(health_routes.router)
app.include_router(auth_routes.router)
app.include_router(import_routes.router)
app.include_router(document_routes.router)
app.include_router(document_routes.image_router)
app.include_router(chat_routes.router)


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/login.html")


app.mount("/", StaticFiles(directory=str(PAGES_DIR), html=True), name="pages")

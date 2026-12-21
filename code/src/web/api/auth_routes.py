"""认证路由：注册 / 登录 / 当前用户。密码哈希与用户读写全部复用 db.mysql_client。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from db import mysql_client
from tool.exceptions import ConfigError, DBError
from tool.logger import get_logger
from web.api._common import service_unavailable
from web.api.auth_deps import create_access_token, require_user
from web.api.schemas import AuthResponse, LoginRequest, RegisterRequest, UserInfoResponse

logger = get_logger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _auth_response(user: dict) -> AuthResponse:
    """用用户记录签发令牌并组装响应。"""
    token = create_access_token(user["id"], user["username"], user["role"])
    return AuthResponse(token=token, user_id=user["id"], username=user["username"], role=user["role"])


@router.post("/register", response_model=AuthResponse)
def register(payload: RegisterRequest) -> AuthResponse:
    """注册新用户：role 强制为 user（请求体中的 role 被忽略），重名 409，MySQL 不可用 503。"""
    try:
        user = mysql_client.create_user(payload.username, payload.password)
    except mysql_client.DuplicateUserError as exc:
        raise HTTPException(status_code=409, detail="用户名已被注册") from exc
    except (DBError, ConfigError) as exc:
        raise service_unavailable(exc, "MySQL") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _auth_response(user)


@router.post("/login", response_model=AuthResponse)
def login(payload: LoginRequest) -> AuthResponse:
    """登录：用户名或密码错误 401，MySQL 不可用 503。"""
    try:
        user = mysql_client.authenticate_user(payload.username, payload.password)
    except (DBError, ConfigError) as exc:
        raise service_unavailable(exc, "MySQL") from exc
    if user is None:
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    return _auth_response(user)


@router.get("/me", response_model=UserInfoResponse)
def me(current_user: dict = Depends(require_user)) -> UserInfoResponse:
    """返回当前登录用户信息（来自 JWT）。"""
    return UserInfoResponse(**current_user)

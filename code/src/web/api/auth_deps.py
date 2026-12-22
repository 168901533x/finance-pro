"""JWT 签发与校验守卫：require_user / require_admin。

密钥与过期时间只从 config.base_config 读取（JWT_SECRET / JWT_EXPIRE_HOURS），代码内不写死。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import jwt
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from config import base_config
from tool.exceptions import ConfigError
from tool.logger import get_logger

logger = get_logger(__name__)

JWT_ALGORITHM = "HS256"
_TOKEN_FIELDS = ("user_id", "username", "role", "exp")

_bearer = HTTPBearer(auto_error=False)  # auto_error=False：缺 Token 时由我们自己返回 401


def _unauthorized(message: str) -> HTTPException:
    """构造标准 401 未认证异常响应（携带 WWW-Authenticate: Bearer 头）。"""
    return HTTPException(
        status_code=401,
        detail=message,
        headers={"WWW-Authenticate": "Bearer"},
    )


def create_access_token(user_id: int, username: str, role: str) -> str:
    """签发 JWT，payload 固定为 user_id / username / role / exp 四个字段。"""
    try:
        secret = base_config.get_jwt_secret()
    except ConfigError as exc:
        logger.error("JWT 密钥未配置，无法签发令牌")
        raise HTTPException(status_code=500, detail="服务配置异常，请联系管理员") from exc
    payload = {
        "user_id": int(user_id),
        "username": username,
        "role": role,
        "exp": datetime.now(timezone.utc) + timedelta(hours=base_config.JWT_EXPIRE_HOURS),
    }
    return jwt.encode(payload, secret, algorithm=JWT_ALGORITHM)


def decode_access_token(token: str) -> dict:
    """校验并解析 JWT；过期、签名无效或字段缺失时抛 HTTP 401。"""
    try:
        secret = base_config.get_jwt_secret()
    except ConfigError as exc:
        logger.error("JWT 密钥未配置，无法校验令牌")
        raise HTTPException(status_code=500, detail="服务配置异常，请联系管理员") from exc
    try:
        payload = jwt.decode(token, secret, algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError as exc:
        raise _unauthorized("登录已过期，请重新登录") from exc
    except jwt.InvalidTokenError as exc:
        raise _unauthorized("无效的登录凭证") from exc
    if not isinstance(payload, dict) or any(field not in payload for field in _TOKEN_FIELDS):
        raise _unauthorized("无效的登录凭证")
    return payload


def require_user(credentials: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> dict:
    """校验 Bearer Token，返回 {"user_id", "username", "role"}；缺失或无效返回 401。"""
    if credentials is None or credentials.scheme.lower() != "bearer" or not credentials.credentials:
        raise _unauthorized("未登录或缺少访问令牌")
    payload = decode_access_token(credentials.credentials)
    try:
        user_id = int(payload["user_id"])
    except (TypeError, ValueError) as exc:
        raise _unauthorized("无效的登录凭证") from exc
    return {"user_id": user_id, "username": str(payload["username"]), "role": str(payload["role"])}


def require_admin(current_user: dict = Depends(require_user)) -> dict:
    """要求 admin 角色；普通用户返回 403。"""
    if current_user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return current_user

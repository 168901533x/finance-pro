"""Web 层请求 / 响应模型（Pydantic v2）。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from db.mysql_client import MAX_USERNAME_LEN, MIN_PASSWORD_LEN

MAX_QUERY_LEN = 2000
MAX_SESSION_ID_LEN = 128


class RegisterRequest(BaseModel):
    """注册请求；请求体里的 role 等多余字段一律忽略，后端强制 role="user"。"""

    model_config = ConfigDict(extra="ignore")

    username: str = Field(..., min_length=1, max_length=MAX_USERNAME_LEN)
    password: str = Field(..., min_length=MIN_PASSWORD_LEN)

    @field_validator("username")
    @classmethod
    def _strip_username(cls, value: str) -> str:
        name = value.strip()
        if not name:
            raise ValueError("用户名不能为空")
        return name


class LoginRequest(BaseModel):
    """登录请求；密码不设长度下限，密码错误统一返回 401。"""

    username: str = Field(..., min_length=1, max_length=MAX_USERNAME_LEN)
    password: str = Field(..., min_length=1)

    @field_validator("username")
    @classmethod
    def _strip_username(cls, value: str) -> str:
        name = value.strip()
        if not name:
            raise ValueError("用户名不能为空")
        return name


class AuthResponse(BaseModel):
    """登录 / 注册成功后的令牌与用户信息。"""

    token: str
    user_id: int
    username: str
    role: str


class UserInfoResponse(BaseModel):
    """当前登录用户信息。"""

    user_id: int
    username: str
    role: str


class ChatStreamRequest(BaseModel):
    """流式问答请求。"""

    session_id: str = Field(..., min_length=1, max_length=MAX_SESSION_ID_LEN)
    query: str = Field(..., min_length=1, max_length=MAX_QUERY_LEN)

    @field_validator("session_id", "query")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("内容不能为空")
        return text


class UpdateDocStatusRequest(BaseModel):
    """资料上下线请求。"""

    status: Literal["effective", "expired"]

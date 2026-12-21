"""MySQL 客户端：自动建 users 表、按 .env 初始化管理员、注册 / 登录 / 按 ID 查询。

密码使用 Python 标准库 hashlib.pbkdf2_hmac('sha256', ...) 加随机盐哈希，不引入额外依赖。
强隔离约定：本模块只操作 finance_kb 库的 users 表。
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
from contextlib import contextmanager
from typing import Any, Iterator, Optional

import pymysql
from pymysql.cursors import DictCursor

from config import mysql_config
from tool.exceptions import ConfigError, DBError
from tool.logger import get_logger

logger = get_logger(__name__)

PBKDF2_ALGORITHM = "sha256"
PBKDF2_ITERATIONS = 600_000
SALT_BYTES = 16
MIN_PASSWORD_LEN = 6
MAX_USERNAME_LEN = 64
HASH_PREFIX = "pbkdf2_sha256"

_USERS_DDL = """
CREATE TABLE IF NOT EXISTS `users` (
    `id` BIGINT AUTO_INCREMENT PRIMARY KEY,
    `username` VARCHAR(64) NOT NULL UNIQUE,
    `password_hash` VARCHAR(256) NOT NULL,
    `role` ENUM('user', 'admin') NOT NULL DEFAULT 'user',
    `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

# 用户不存在时也做一次同耗时的哈希计算，缩小登录接口的耗时差异（防用户名枚举）
_DUMMY_SALT = b"dummy-salt-16byt"

_init_lock = threading.Lock()


class DuplicateUserError(DBError):
    """用户名已存在（上层接口映射为 HTTP 409）。"""


def _connect() -> pymysql.connections.Connection:
    if not mysql_config.MYSQL_HOST or not mysql_config.USER:
        raise ConfigError("MYSQL_HOST / MYSQL_USER 未配置，请在 code/.env 中填写")
    try:
        return pymysql.connect(
            host=mysql_config.MYSQL_HOST,
            port=mysql_config.PORT,
            user=mysql_config.USER,
            password=mysql_config.PASSWORD,
            database=mysql_config.DB,
            charset="utf8mb4",
            cursorclass=DictCursor,
            connect_timeout=10,
            autocommit=True,
        )
    except pymysql.err.OperationalError as exc:
        hint = ""
        if exc.args and exc.args[0] == 1049:
            hint = f"（请先执行 CREATE DATABASE {mysql_config.DB};）"
        raise DBError(f"MySQL 连接失败: {exc}{hint}") from exc
    except Exception as exc:
        raise DBError(f"MySQL 连接失败: {exc}") from exc


@contextmanager
def get_connection() -> Iterator[pymysql.connections.Connection]:
    """获取一个 MySQL 连接（用完自动关闭）。"""
    conn = _connect()
    try:
        yield conn
    finally:
        conn.close()


# ---------------- 密码哈希 ----------------


def _pbkdf2_hash(password: str) -> str:
    """PBKDF2-SHA256 加随机盐哈希，返回 `pbkdf2_sha256$迭代次数$盐$哈希`（十六进制）。"""
    salt = secrets.token_bytes(SALT_BYTES)
    digest = hashlib.pbkdf2_hmac(PBKDF2_ALGORITHM, password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"{HASH_PREFIX}${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def hash_password(password: str) -> str:
    """对用户密码做哈希；注册密码长度不能少于 MIN_PASSWORD_LEN 位。"""
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LEN:
        raise ValueError(f"密码长度不能少于 {MIN_PASSWORD_LEN} 位")
    return _pbkdf2_hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    """校验明文密码与存储的哈希是否匹配；哈希格式非法时返回 False。"""
    try:
        prefix, iterations, salt_hex, digest_hex = password_hash.split("$")
        if prefix != HASH_PREFIX:
            return False
        digest = hashlib.pbkdf2_hmac(
            PBKDF2_ALGORITHM, password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations)
        )
    except (AttributeError, ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), digest_hex)


def _validate_username(username: str) -> str:
    name = (username or "").strip()
    if not name:
        raise ValueError("用户名不能为空")
    if len(name) > MAX_USERNAME_LEN:
        raise ValueError(f"用户名长度不能超过 {MAX_USERNAME_LEN} 位")
    return name


# ---------------- 表与管理员初始化 ----------------


def init_users_table() -> bool:
    """建 users 表（IF NOT EXISTS）；若 .env 配置了 ADMIN_INIT_PASSWORD 且管理员不存在则自动创建。

    :return: 本次是否新建了管理员账号。
    """
    with _init_lock, get_connection() as conn:
        try:
            with conn.cursor() as cur:
                cur.execute(_USERS_DDL)
        except Exception as exc:
            raise DBError(f"创建 users 表失败: {exc}") from exc

        if not mysql_config.ADMIN_INIT_PASSWORD:
            logger.warning("未配置 ADMIN_INIT_PASSWORD，跳过管理员初始化")
            return False
        if len(mysql_config.ADMIN_INIT_PASSWORD) < MIN_PASSWORD_LEN:
            # 不阻断启动（.env 是管理员自己的选择），但明确告警
            logger.warning("ADMIN_INIT_PASSWORD 长度不足 %s 位，建议在 code/.env 中换成更长的口令", MIN_PASSWORD_LEN)

        admin_name = _validate_username(mysql_config.ADMIN_INIT_USER or "admin")
        existing = _get_user_by_username(conn, admin_name)
        if existing:
            if existing["role"] != "admin":
                logger.warning("用户 %s 已存在且不是 admin，保留原角色，不自动提权", admin_name)
            else:
                logger.info("管理员账号已存在: %s", admin_name)
            return False
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO users (username, password_hash, role) VALUES (%s, %s, 'admin')",
                    (admin_name, _pbkdf2_hash(mysql_config.ADMIN_INIT_PASSWORD)),
                )
        except Exception as exc:
            raise DBError(f"初始化管理员账号失败: {exc}") from exc
        logger.info("已初始化管理员账号: %s", admin_name)
        return True


# ---------------- 用户读写 ----------------


def _get_user_by_username(conn: pymysql.connections.Connection, username: str) -> Optional[dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute("SELECT id, username, role FROM users WHERE username = %s", (username,))
        return cur.fetchone()


def create_user(username: str, password: str) -> dict[str, Any]:
    """注册新用户；role 强制为 'user'（忽略任何外部传入的角色，防止提权）。

    :return: {"id", "username", "role"}
    :raises DuplicateUserError: 用户名已存在
    """
    name = _validate_username(username)
    password_hash = hash_password(password)  # 密码长度校验在这里完成
    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO users (username, password_hash, role) VALUES (%s, %s, 'user')",
                    (name, password_hash),
                )
                user_id = cur.lastrowid
    except pymysql.err.IntegrityError as exc:
        if exc.args and exc.args[0] == 1062:
            raise DuplicateUserError(f"用户名已存在: {name}") from exc
        raise DBError(f"创建用户失败: {exc}") from exc
    except Exception as exc:
        raise DBError(f"创建用户失败: {exc}") from exc
    logger.info("新用户注册成功: %s (id=%s, role=user)", name, user_id)
    return {"id": user_id, "username": name, "role": "user"}


def authenticate_user(username: str, password: str) -> Optional[dict[str, Any]]:
    """校验用户名与密码；成功返回 {"id", "username", "role"}，失败返回 None。"""
    name = (username or "").strip()
    if not name or not isinstance(password, str):
        return None
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, username, password_hash, role FROM users WHERE username = %s", (name,))
            user = cur.fetchone()
    if not user:
        hashlib.pbkdf2_hmac(PBKDF2_ALGORITHM, password.encode("utf-8"), _DUMMY_SALT, PBKDF2_ITERATIONS)
        return None
    if not verify_password(password, user["password_hash"]):
        return None
    return {"id": user["id"], "username": user["username"], "role": user["role"]}


def get_user_by_id(user_id: int) -> Optional[dict[str, Any]]:
    """按主键查询用户，返回 {"id", "username", "role"}；不存在返回 None。"""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, username, role FROM users WHERE id = %s", (user_id,))
            return cur.fetchone()

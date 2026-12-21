"""
一键检查 Finance-pro 基础设施连通性与本地环境：
1. .env 关键配置是否填写（OPENAI_API_KEY / MINERU_API_TOKEN / ADMIN_INIT_PASSWORD / JWT_SECRET>=32，不打印明文）
2. 虚拟机 Milvus / MongoDB / MinIO / MySQL 连通性
3. 本地 GPU 与 bge-m3 权重路径
"""
import os
import sys
from pathlib import Path

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"


def load_env_file(path: Path) -> None:
    if not path.exists():
        print(f"[WARN] 未找到 {path}")
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


def check_key(name: str, min_len: int = 1) -> None:
    val = os.getenv(name, "").strip()
    if not val or val.startswith("sk-xxxx"):
        print(f"[MISS] {name}: 未填写")
    elif len(val) < min_len:
        print(f"[WARN] {name}: 长度不足（当前 {len(val)}，要求 >= {min_len}）")
    else:
        print(f"[OK]   {name}: 已配置")


def check_milvus() -> None:
    url = os.getenv("MILVUS_URL", "").strip()
    if not url or "192.168.x.x" in url:
        print(f"[SKIP] Milvus: MILVUS_URL 未配置 ({url})")
        return
    try:
        from pymilvus import MilvusClient

        client = MilvusClient(uri=url, timeout=5)
        cols = client.list_collections()
        print(f"[OK]   Milvus ({url}): 已连通，现有集合数={len(cols)}")
    except Exception as e:
        print(f"[FAIL] Milvus ({url}): {e}")


def check_mongo() -> None:
    url = os.getenv("MONGO_URL", "").strip()
    if not url or "192.168.x.x" in url:
        print(f"[SKIP] MongoDB: MONGO_URL 未配置 ({url})")
        return
    try:
        from pymongo import MongoClient

        client = MongoClient(url, serverSelectionTimeoutMS=5000)
        client.admin.command("ping")
        db_name = os.getenv("MONGO_DB_NAME", "finance_kb")
        print(f"[OK]   MongoDB ({url}): 已连通，目标库={db_name}")
    except Exception as e:
        print(f"[FAIL] MongoDB ({url}): {e}")


def check_minio() -> None:
    endpoint = os.getenv("MINIO_ENDPOINT", "").strip()
    if not endpoint or "192.168.x.x" in endpoint:
        print(f"[SKIP] MinIO: MINIO_ENDPOINT 未配置 ({endpoint})")
        return
    try:
        from minio import Minio

        secure = os.getenv("MINIO_SECURE", "false").lower() == "true"
        client = Minio(
            endpoint,
            access_key=os.getenv("MINIO_ACCESS_KEY", ""),
            secret_key=os.getenv("MINIO_SECRET_KEY", ""),
            secure=secure,
        )
        buckets = [b.name for b in client.list_buckets()]
        print(f"[OK]   MinIO ({endpoint}): 已连通，现有桶数={len(buckets)}")
    except Exception as e:
        print(f"[FAIL] MinIO ({endpoint}): {e}")


def check_mysql() -> None:
    host = os.getenv("MYSQL_HOST", "").strip()
    if not host or "192.168.x.x" in host:
        print(f"[SKIP] MySQL: MYSQL_HOST 未配置 ({host})")
        return
    try:
        import pymysql

        conn = pymysql.connect(
            host=host,
            port=int(os.getenv("MYSQL_PORT", "3306")),
            user=os.getenv("MYSQL_USER", "root"),
            password=os.getenv("MYSQL_PASSWORD", ""),
            database=os.getenv("MYSQL_DB", "finance_kb"),
            connect_timeout=5,
        )
        conn.close()
        print(f"[OK]   MySQL ({host}): 已连通，目标库={os.getenv('MYSQL_DB', 'finance_kb')}")
    except Exception as e:
        hint = "（若提示 Unknown database，请先执行 CREATE DATABASE finance_kb;）" if "1049" in str(e) or "Unknown database" in str(e) else ""
        print(f"[FAIL] MySQL ({host}): {e}{hint}")


def check_gpu_and_bge() -> None:
    try:
        import torch

        cuda = torch.cuda.is_available()
        dev = torch.cuda.get_device_name(0) if cuda else "CPU"
        print(f"[{'OK' if cuda else 'WARN'}] PyTorch CUDA: {cuda} ({dev})")
    except Exception as e:
        print(f"[FAIL] PyTorch: {e}")

    bge_path = os.getenv("BGE_M3_PATH", "").strip()
    exists = Path(bge_path).exists() if bge_path else False
    print(f"[{'OK' if exists else 'WARN'}] BGE_M3_PATH ({bge_path}): {'本地存在' if exists else '本地不存在(运行将联网下载或请修正路径)'}")


def main() -> int:
    print(f"=== Finance-pro 基础设施连通性检查 ===")
    print(f"配置文件: {ENV_PATH}")
    load_env_file(ENV_PATH)
    check_key("OPENAI_API_KEY")
    check_key("MINERU_API_TOKEN")
    check_key("ADMIN_INIT_PASSWORD")
    check_key("JWT_SECRET", min_len=32)
    check_gpu_and_bge()
    check_milvus()
    check_mongo()
    check_minio()
    check_mysql()
    return 0


if __name__ == "__main__":
    sys.exit(main())

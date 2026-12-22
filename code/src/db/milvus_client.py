"""Milvus 客户端：fin_chunks 集合建表（稠密 + 稀疏双索引）、幂等删除、混合检索。

强隔离约定：本模块只操作 CHUNKS_COLLECTION（fin_chunks），不触碰任何旧项目集合。
"""
from __future__ import annotations

import ast
import json
import os
import re
import threading
from typing import Any, Optional, Sequence, Union
from urllib.parse import urlparse

from pymilvus import AnnSearchRequest, DataType, MilvusClient, RRFRanker

from config import base_config as cfg
from config.milvus_config import CHUNKS_COLLECTION, MILVUS_URL
from tool.constants import DOC_TYPE_VALUES
from tool.exceptions import ConfigError, DBError
from tool.logger import get_logger

logger = get_logger(__name__)

DENSE_FIELD = "dense_vector"
SPARSE_FIELD = "sparse_vector"

# 检索 / 删除后需要带回的标量字段
OUTPUT_FIELDS: list[str] = [
    "content",
    "embed_text",
    "doc_id",
    "file_md5",
    "file_title",
    "doc_type",
    "section_path",
    "part",
    "status",
    "effective_date",
    "source_org",
]

# insert_chunks 必填字段（缺失即报错，避免脏数据静默入库）
REQUIRED_INSERT_FIELDS: tuple[str, ...] = (
    "content",
    "embed_text",
    "dense_vector",
    "doc_id",
    "file_md5",
    "status",
)
# 可选字段及其默认值
OPTIONAL_INSERT_DEFAULTS: dict[str, Any] = {
    "file_title": "",
    "doc_type": "other",
    "section_path": "",
    "part": 1,
    "effective_date": "",
    "source_org": "",
}

_MD5_RE = re.compile(r"^[0-9a-fA-F]{32}$")
# doc_id 参与过滤表达式拼接，只允许安全字符，避免表达式注入
_SAFE_ID_RE = re.compile(r"^[\w\-.:]+$")

_client: Optional[MilvusClient] = None
_lock = threading.Lock()


def _bypass_proxy(host: str) -> None:
    """把 Milvus 主机加入 no_proxy：gRPC 会读取 http_proxy/no_proxy，虚拟机地址必须直连。"""
    for key in ("NO_PROXY", "no_proxy"):
        items = [x.strip() for x in os.environ.get(key, "").split(",") if x.strip()]
        if host not in items:
            items.append(host)
            os.environ[key] = ",".join(items)


def get_client() -> MilvusClient:
    """获取 Milvus 单例连接（线程安全）。"""
    global _client
    if _client is None:
        with _lock:
            if _client is None:
                if not MILVUS_URL:
                    raise ConfigError("MILVUS_URL 未配置，请在 code/.env 中填写")
                parsed = urlparse(MILVUS_URL if "://" in MILVUS_URL else f"http://{MILVUS_URL}")
                if not parsed.hostname:
                    raise ConfigError(f"MILVUS_URL 格式非法: {MILVUS_URL!r}")
                _bypass_proxy(parsed.hostname)
                try:
                    _client = MilvusClient(uri=MILVUS_URL, timeout=10)
                except Exception as exc:
                    raise DBError(f"Milvus 连接失败 ({MILVUS_URL}): {exc}") from exc
                logger.info("Milvus 已连接: %s", MILVUS_URL)
    return _client


def _field_dim(field: Optional[dict[str, Any]]) -> Optional[int]:
    """从 describe_collection 的字段描述里取稠密向量维度。

    pymilvus 返回的 params 可能是字典，也可能是其字符串形式（如 "{'dim': 1024}"），两种都要兼容。
    """
    if not field:
        return None
    params = field.get("params")
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except ValueError:
            try:
                params = ast.literal_eval(params)
            except (ValueError, SyntaxError):
                return None
    if not isinstance(params, dict) or "dim" not in params:
        return None
    try:
        return int(params["dim"])
    except (TypeError, ValueError):
        return None


def ensure_chunks_collection(dim: int = 1024) -> str:
    """确保 fin_chunks 集合存在；不存在则按 PRD 8.1 建表并建双索引。

    字段：chunk_id(INT64 自增主键)、content、embed_text、dense_vector(FLOAT_VECTOR, HNSW/COSINE)、
    sparse_vector(SPARSE_FLOAT_VECTOR, SPARSE_INVERTED_INDEX/IP) 及元数据标量字段。
    集合已存在时校验稠密向量维度是否一致。
    """
    client = get_client()
    try:
        if client.has_collection(CHUNKS_COLLECTION):
            info = client.describe_collection(CHUNKS_COLLECTION)
            dense = next((f for f in info["fields"] if f["name"] == DENSE_FIELD), None)
            existing_dim = _field_dim(dense)
            if existing_dim != dim:
                raise DBError(
                    f"{CHUNKS_COLLECTION} 已存在但稠密向量维度为 {existing_dim}，与要求的 {dim} 不一致"
                )
            logger.info("Milvus 集合已存在: %s (dim=%s)", CHUNKS_COLLECTION, dim)
            return CHUNKS_COLLECTION

        schema = client.create_schema(auto_id=True, enable_dynamic_field=False)
        schema.add_field("chunk_id", DataType.INT64, is_primary=True, auto_id=True)
        schema.add_field("content", DataType.VARCHAR, max_length=65535)
        schema.add_field("embed_text", DataType.VARCHAR, max_length=65535)
        schema.add_field(DENSE_FIELD, DataType.FLOAT_VECTOR, dim=dim)
        schema.add_field(SPARSE_FIELD, DataType.SPARSE_FLOAT_VECTOR)
        schema.add_field("doc_id", DataType.VARCHAR, max_length=64)
        schema.add_field("file_md5", DataType.VARCHAR, max_length=32)
        schema.add_field("file_title", DataType.VARCHAR, max_length=256)
        schema.add_field("doc_type", DataType.VARCHAR, max_length=32)
        schema.add_field("section_path", DataType.VARCHAR, max_length=512)
        schema.add_field("part", DataType.INT16)
        schema.add_field("status", DataType.VARCHAR, max_length=16)
        schema.add_field("effective_date", DataType.VARCHAR, max_length=10)
        schema.add_field("source_org", DataType.VARCHAR, max_length=128)

        index_params = client.prepare_index_params()
        index_params.add_index(
            field_name=DENSE_FIELD,
            index_type="HNSW",
            metric_type="COSINE",
            params={"M": 16, "efConstruction": 200},
        )
        index_params.add_index(
            field_name=SPARSE_FIELD,
            index_type="SPARSE_INVERTED_INDEX",
            metric_type="IP",
        )
        client.create_collection(
            collection_name=CHUNKS_COLLECTION,
            schema=schema,
            index_params=index_params,
        )
        logger.info("Milvus 集合已创建: %s (dim=%s, HNSW/COSINE + SPARSE_INVERTED_INDEX/IP)", CHUNKS_COLLECTION, dim)
        return CHUNKS_COLLECTION
    except DBError:
        raise
    except Exception as exc:
        raise DBError(f"创建 Milvus 集合 {CHUNKS_COLLECTION} 失败: {exc}") from exc


def insert_chunks(chunks: Sequence[dict[str, Any]]) -> list[int]:
    """批量写入切片，返回自增 chunk_id 列表（顺序与入参一致），供导入节点回写。

    每条切片需含 REQUIRED_INSERT_FIELDS；sparse_vector 缺省时按空稀疏向量写入。
    """
    if not chunks:
        return []
    rows: list[dict[str, Any]] = []
    for i, chunk in enumerate(chunks):
        missing = [f for f in REQUIRED_INSERT_FIELDS if chunk.get(f) is None]
        if missing:
            raise ValueError(f"第 {i} 条切片缺少必填字段: {missing}")
        row = {f: chunk[f] for f in REQUIRED_INSERT_FIELDS}
        for field, default in OPTIONAL_INSERT_DEFAULTS.items():
            row[field] = chunk.get(field, default)
        row[SPARSE_FIELD] = chunk.get(SPARSE_FIELD) or {}
        rows.append(row)

    try:
        result = get_client().insert(collection_name=CHUNKS_COLLECTION, data=rows)
    except Exception as exc:
        raise DBError(f"写入 Milvus 集合 {CHUNKS_COLLECTION} 失败: {exc}") from exc
    ids = [int(x) for x in result.get("ids", [])]
    logger.info("Milvus 写入切片 %s 条", len(ids))
    return ids


def delete_by_file_md5(file_md5: str) -> int:
    """按 file_md5 删除旧切片（重复导入幂等，PRD R8），返回删除条数。"""
    if not _MD5_RE.match(file_md5 or ""):
        raise ValueError(f"file_md5 必须是 32 位十六进制字符串: {file_md5!r}")
    try:
        result = get_client().delete(
            collection_name=CHUNKS_COLLECTION,
            filter=f'file_md5 == "{file_md5}"',
        )
    except Exception as exc:
        raise DBError(f"按 file_md5 删除 Milvus 切片失败: {exc}") from exc
    count = int(result.get("delete_count", result.get("delete_cnt", 0)))
    logger.info("Milvus 按 file_md5=%s 删除切片 %s 条", file_md5, count)
    return count


def delete_by_doc_id(doc_id: str) -> int:
    """按 doc_id 删除该文档在 Milvus 中的全部切片，返回删除条数；集合不存在时返回 0。"""
    if not isinstance(doc_id, str) or not _SAFE_ID_RE.match(doc_id):
        raise ValueError(f"doc_id 含非法字符: {doc_id!r}")
    client = get_client()
    try:
        if not client.has_collection(CHUNKS_COLLECTION):
            logger.info("Milvus 集合 %s 不存在，跳过按 doc_id=%s 删除", CHUNKS_COLLECTION, doc_id)
            return 0
        result = client.delete(
            collection_name=CHUNKS_COLLECTION,
            filter=f'doc_id == "{doc_id}"',
        )
    except Exception as exc:
        raise DBError(f"按 doc_id 删除 Milvus 切片失败 (doc_id={doc_id}): {exc}") from exc
    count = int(result.get("delete_count", result.get("delete_cnt", 0)))
    logger.info("Milvus 按 doc_id=%s 删除切片 %s 条", doc_id, count)
    return count


def count_chunks_by_doc_ids(doc_ids: Sequence[str]) -> dict[str, int]:
    """实时统计指定 doc_id 列表在 Milvus 中各自实际存在的切片数，供台账对账。"""
    unique_ids = list(dict.fromkeys(str(d) for d in doc_ids if d))
    if not unique_ids:
        return {}
    counts = {doc_id: 0 for doc_id in unique_ids}
    client = get_client()
    try:
        if not client.has_collection(CHUNKS_COLLECTION):
            return counts
        expr = f"doc_id in {_quote_list(unique_ids, 'doc_id')}"
        rows = client.query(
            collection_name=CHUNKS_COLLECTION,
            filter=expr,
            output_fields=["doc_id"],
            limit=16384,
        )
    except Exception as exc:
        raise DBError(f"查询 Milvus 切片数量失败: {exc}") from exc
    for row in rows or []:
        did = row.get("doc_id")
        if did in counts:
            counts[did] += 1
    return counts


def _quote_list(values: Sequence[str], label: str) -> str:
    for v in values:
        if not isinstance(v, str) or not _SAFE_ID_RE.match(v):
            raise ValueError(f"{label} 含非法字符，仅允许字母、数字、下划线、连字符、点、冒号: {v!r}")
    return "[" + ",".join(f'"{v}"' for v in values) + "]"


def _build_filter(
    effective_doc_ids: Optional[Sequence[str]],
    doc_type_filter: Optional[Union[str, Sequence[str]]],
) -> str:
    """拼装标量过滤表达式：doc_id in [...]（时效过滤）and doc_type in [...]。"""
    clauses: list[str] = []
    if effective_doc_ids is not None:
        clauses.append(f"doc_id in {_quote_list([str(d) for d in effective_doc_ids], 'doc_id')}")
    if doc_type_filter:
        types = [doc_type_filter] if isinstance(doc_type_filter, str) else list(doc_type_filter)
        invalid = [t for t in types if t not in DOC_TYPE_VALUES]
        if invalid:
            raise ValueError(f"doc_type_filter 含非法资料类型: {invalid}，可选: {list(DOC_TYPE_VALUES)}")
        clauses.append(f"doc_type in {_quote_list(types, 'doc_type')}")
    return " and ".join(clauses)


def _normalize_hits(hits: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """把 Milvus 返回的 hit 摊平成 {字段..., chunk_id, score}。

    pymilvus 3.x 的 hit 用主键字段名（chunk_id）作键，2.x 用 id；distance 即分数。
    """
    results: list[dict[str, Any]] = []
    for hit in hits:
        item = dict(hit.get("entity") or {})
        item["chunk_id"] = hit["chunk_id"] if "chunk_id" in hit else hit.get("id")
        item["score"] = float(hit.get("distance", 0.0))
        results.append(item)
    return results


def hybrid_search(
    dense_vec: Sequence[float],
    sparse_vec: Optional[dict[int, float]],
    effective_doc_ids: Optional[Sequence[str]],
    doc_type_filter: Optional[Union[str, Sequence[str]]] = None,
    enable_sparse: Optional[bool] = None,
) -> list[dict[str, Any]]:
    """混合检索：稠密 + 稀疏各召回 Top N，RRF 融合后取 Top FUSION_TOPK。

    :param dense_vec: 查询的稠密向量（1024 维）。
    :param sparse_vec: 查询的稀疏向量 {词索引: 权重}。
    :param effective_doc_ids: MongoDB 中 status == "effective" 的 doc_id 列表，用 `doc_id in [...]` 过滤失效版本；
        传 None 表示不做时效过滤（ENABLE_STATUS_FILTER=false 的消融）；传空列表表示无有效文档，直接返回空。
    :param doc_type_filter: 可选资料类型过滤，字符串或字符串列表。
    :param enable_sparse: None 时取配置 ENABLE_SPARSE；False 时走纯稠密基线（E1 消融），返回稠密 Top FUSION_TOPK。
    :return: 命中切片列表，按分数降序，含 score（RRF 融合分或稠密相似度）。
    """
    if effective_doc_ids is not None and len(effective_doc_ids) == 0:
        logger.warning("无有效 doc_id（MongoDB 中没有 status=effective 的文档），检索返回空")
        return []

    expr = _build_filter(effective_doc_ids, doc_type_filter)
    use_sparse = cfg.ENABLE_SPARSE if enable_sparse is None else enable_sparse
    if use_sparse and not sparse_vec:
        logger.warning("未提供稀疏向量，本次退化为纯稠密检索")
        use_sparse = False

    client = get_client()
    dense_params = {"metric_type": "COSINE", "params": {"ef": 64}}
    try:
        if use_sparse:
            reqs = [
                AnnSearchRequest(
                    data=[dense_vec],
                    anns_field=DENSE_FIELD,
                    param=dense_params,
                    limit=cfg.DENSE_TOPK,
                    expr=expr or None,
                ),
                AnnSearchRequest(
                    data=[sparse_vec],
                    anns_field=SPARSE_FIELD,
                    param={"metric_type": "IP", "params": {}},
                    limit=cfg.SPARSE_TOPK,
                    expr=expr or None,
                ),
            ]
            hits = client.hybrid_search(
                collection_name=CHUNKS_COLLECTION,
                reqs=reqs,
                ranker=RRFRanker(k=cfg.RRF_K),
                limit=cfg.FUSION_TOPK,
                output_fields=OUTPUT_FIELDS,
            )
        else:
            hits = client.search(
                collection_name=CHUNKS_COLLECTION,
                data=[dense_vec],
                anns_field=DENSE_FIELD,
                filter=expr,
                limit=cfg.FUSION_TOPK,
                output_fields=OUTPUT_FIELDS,
                search_params=dense_params,
            )
    except Exception as exc:
        raise DBError(f"Milvus 检索失败: {exc}") from exc

    results = _normalize_hits(hits[0] if hits else [])
    logger.info(
        "Milvus 检索完成: %s，命中 %s 条，过滤=%s",
        "稠密+稀疏 RRF" if use_sparse else "纯稠密",
        len(results),
        expr or "无",
    )
    return results

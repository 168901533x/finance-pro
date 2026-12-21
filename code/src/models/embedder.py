"""本地 bge-m3 嵌入：一次前向同时输出稠密向量（1024 维）和稀疏向量（词权重）。

模型只加载一次（线程安全单例）；推理加锁串行，避免 6GB 显存下并发推理导致 OOM。
"""
from __future__ import annotations

import threading
from typing import Any, Optional

from config import model_config
from tool.exceptions import ModelError
from tool.logger import get_logger

logger = get_logger(__name__)

_model: Optional[Any] = None
_load_lock = threading.Lock()
_infer_lock = threading.Lock()


def get_model() -> Any:
    """获取 BGEM3FlagModel 单例（首次调用时加载到 BGE_DEVICE）。"""
    global _model
    if _model is None:
        with _load_lock:
            if _model is None:
                if not model_config.BGE_M3_PATH:
                    raise ModelError("BGE_M3_PATH 未配置，请在 code/.env 中填写本地 bge-m3 模型路径")
                try:
                    from FlagEmbedding import BGEM3FlagModel

                    # FlagEmbedding 1.4.x 的设备参数名为 devices
                    _model = BGEM3FlagModel(
                        model_config.BGE_M3_PATH,
                        use_fp16=model_config.BGE_USE_FP16,
                        devices=model_config.BGE_DEVICE,
                    )
                except Exception as exc:
                    raise ModelError(f"bge-m3 模型加载失败 ({model_config.BGE_M3_PATH}): {exc}") from exc
                logger.info(
                    "bge-m3 已加载: path=%s, device=%s, fp16=%s",
                    model_config.BGE_M3_PATH,
                    model_config.BGE_DEVICE,
                    model_config.BGE_USE_FP16,
                )
    return _model


def encode_texts(texts: list[str]) -> dict[str, list]:
    """批量编码文本。

    :return: {"dense": list[list[float]], "sparse": list[dict[int, float]]}
        dense 为 1024 维 Python float 列表；sparse 的 key 强制为 int、value 为 float，
        可直接写入 Milvus 的 SPARSE_FLOAT_VECTOR 字段。
    :raises ModelError: 模型加载或推理失败
    """
    if not texts:
        return {"dense": [], "sparse": []}
    if any(not isinstance(t, str) for t in texts):
        raise ValueError("texts 必须是字符串列表")

    try:
        with _infer_lock:
            output = get_model().encode(
                texts,
                batch_size=model_config.EMBED_BATCH_SIZE,
                max_length=model_config.EMBED_MAX_LENGTH,
                return_dense=True,
                return_sparse=True,
                return_colbert_vecs=False,
            )
    except ModelError:
        raise
    except Exception as exc:
        raise ModelError(f"bge-m3 编码失败: {exc}") from exc

    dense = [[float(x) for x in vec] for vec in output["dense_vecs"]]
    sparse = [
        {int(token_id): float(weight) for token_id, weight in lexical.items()}
        for lexical in output["lexical_weights"]
    ]
    return {"dense": dense, "sparse": sparse}


def encode_query(query: str) -> tuple[list[float], dict[int, float]]:
    """单条查询快捷封装，返回 (稠密向量, 稀疏向量)。"""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query 不能为空")
    result = encode_texts([query])
    return result["dense"][0], result["sparse"][0]

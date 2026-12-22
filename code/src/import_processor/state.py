"""导入图状态定义（ImportGraphState）。"""
from __future__ import annotations

from typing import Any, TypedDict


class ImportGraphState(TypedDict, total=False):
    """离线导入链路的共享状态；各节点返回需要更新的字段。"""

    task_id: str  # 导入任务 ID，用于 SSE 推送进度
    file_path: str  # 本地待导入文件路径
    file_title: str  # 文件名（不含扩展名）
    file_ext: str  # 文件扩展名（.pdf / .docx / .md / .txt）
    file_md5: str  # 文件内容 MD5，幂等去重与更新依据
    doc_id: str  # MongoDB documents 主键，等于 file_md5
    minio_raw_key: str  # MinIO 原始文件 key
    raw_md: str  # 解析后的原始 Markdown（n2b 处理后含规范图片链接与图表摘要）
    minio_md_key: str  # MinIO MD 文件 key
    extracted_images: dict[str, bytes]  # n2 提取出的内嵌图片 {图片名: 字节}
    image_keys: list[str]  # n2b 上传到 MinIO 的图片 key 列表（images/{file_md5}/...）
    clean_md: str  # 清洗后的 Markdown
    doc_type: str  # faq / policy / risk / fund / other（n3 自动判定）
    meta: dict[str, Any]  # 文档元数据：发布机构(source_org)、生效日期(effective_date)、状态(status)
    chunks: list[dict[str, Any]]  # 切片列表，n4 → n6 → n7 逐节点补充字段
    inserted_count: int  # 最终入库切片数
    error: str  # 异常信息，非空表示导入失败
    overrides: dict[str, Any]  # 人工覆盖字段（doc_type / status / effective_date / source_org）
    force_reparse: bool  # True 时忽略本地解析缓存，重新调用 MinerU

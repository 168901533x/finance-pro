"""自定义异常：统一继承 FinanceKBError，便于上层按类型降级处理。"""


class FinanceKBError(Exception):
    """项目异常基类。"""


class ConfigError(FinanceKBError):
    """配置缺失或非法（如 .env 未填写必填项）。"""


class DBError(FinanceKBError):
    """数据库 / 存储中间件读写失败（Milvus、MongoDB、MinIO、MySQL）。"""


class ModelError(FinanceKBError):
    """模型调用失败（LLM、嵌入、重排、PDF 解析）。"""


class ParseError(FinanceKBError):
    """文档解析或切分失败。"""

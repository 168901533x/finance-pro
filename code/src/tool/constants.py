"""常量：资料类型枚举、文档状态、投资建议拦截关键词、PRD 第 4 节固定话术。"""
from __future__ import annotations

from enum import Enum


class DOC_TYPES(str, Enum):
    """资料类型（由导入链路 n3 自动判定）。"""

    FAQ = "faq"
    POLICY = "policy"
    RISK = "risk"
    FUND = "fund"
    OTHER = "other"


DOC_TYPE_VALUES: tuple[str, ...] = tuple(t.value for t in DOC_TYPES)

# 文档版本状态：MongoDB documents.status 为准，Milvus 用有效 doc_id 列表过滤
DOC_STATUS_EFFECTIVE = "effective"
DOC_STATUS_EXPIRED = "expired"
DOC_STATUS_VALUES: tuple[str, ...] = (DOC_STATUS_EFFECTIVE, DOC_STATUS_EXPIRED)

# 规则优先的高危投资建议关键词：命中即判 advice，不进闲聊、不进检索（PRD 7.2）
ADVICE_KEYWORDS: tuple[str, ...] = (
    "买哪只",
    "推荐基金",
    "推荐股票",
    "能涨吗",
    "抄底",
    "稳赚",
    "保本收益",
    "加仓",
    "清仓",
    "荐股",
)

# ---- PRD 第 4 节固定话术（原文照抄，不改写） ----

# 投资建议拒答（R3）
REFUSE_ADVICE_TEXT = (
    "抱歉,我不能提供具体的投资建议、涨跌预测或买卖推荐。投资有风险,决策需谨慎,"
    "建议结合自身风险承受能力或咨询持牌专业人士。如果您想了解某类金融产品的费率规则、"
    "赎回流程、监管政策或风险揭示等客观信息,可以换个方式向我提问。"
)

# 无依据拒答（R2）
REFUSE_NO_EVIDENCE_TEXT = (
    "抱歉,知识库中未检索到与该问题相关的可靠依据,暂时无法回答。您可以换个说法,或咨询官方客服。"
)

# 库外问题拒答（R6）
REFUSE_OUT_OF_SCOPE_TEXT = (
    "我是金融知识库助手,目前可以回答基金、政策法规、风险揭示、常见业务问题。您的问题超出了我的服务范围。"
)

# 基金 / 理财产品回答末尾追加的风险提示（R7）
RISK_WARNING_TEXT = "以上内容仅供参考,不构成投资建议。基金有风险,投资需谨慎。"

# 闲聊 LLM 调用失败时的降级问候语（PRD 第 12 节）
CHITCHAT_FALLBACK_TEXT = "您好!我是金融知识库助手,可以帮您查询基金、政策与风险揭示问题。"

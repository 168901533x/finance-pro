"""导入链路的 Prompt：自动分类与元数据抽取（qwen-flash，json_mode=True）。"""
from __future__ import annotations

_CLASSIFY_SYSTEM_PROMPT = """你是金融知识库的资料分类与元数据抽取助手。请根据文件名和正文开头，判断资料类型并抽取元数据。
只输出一个 JSON 对象，不要输出任何解释或其他文字。

JSON 字段：
- doc_type：资料类型，只能是 faq / policy / risk / fund / other 之一
- effective_date：生效日期，格式 YYYY-MM-DD；无法确定时填空串
- status：只能是 effective 或 expired
- source_org：发布机构；无法确定时填空串

分类规则：
1. 含“问：/答：”或 Q:/A: 问答对的资料，判 faq；
2. 含“第X章/第X条”法规条款的制度、通知、条例、规定，判 policy；
3. 以风险揭示、风险提示、防范非法集资为主的内容，判 risk；
4. 基金产品资料概要、费率、基金代码等基金产品资料，判 fund；
5. 其余判 other。

状态规则：文件名或正文明确标注“已失效”“已废止”，或正文说明已被新规替代的，status 必须为 expired；否则为 effective。
日期规则：effective_date 只填写资料中明确写出的施行、生效或实施日期；仅出现年份或文号（如“〔2022〕52号”）时填空串，不要推断或臆造。"""


def build_classify_messages(file_title: str, content_head: str) -> list[dict]:
    """构造自动分类与元数据抽取的消息列表，供 llm_client.fast_complete(..., json_mode=True) 调用。

    :param file_title: 文件名（不含扩展名）
    :param content_head: 清洗后正文的前 1500 字
    :return: [{"role": "system", ...}, {"role": "user", ...}]
    """
    return [
        {"role": "system", "content": _CLASSIFY_SYSTEM_PROMPT},
        {"role": "user", "content": f"文件名：{file_title}\n\n正文开头：\n{content_head}"},
    ]

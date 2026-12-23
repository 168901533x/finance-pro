"""在线问答链路的 Prompt：查询改写 / 意图分类 / 闲聊回复 / 带引用答案生成。

改写与意图分类配合 llm_client.fast_complete(..., json_mode=True) 使用，输出严格 JSON；
闲聊与答案生成配合 llm_client.chat_stream(...) 流式使用。
"""
from __future__ import annotations

from tool.constants import DOC_TYPE_VALUES

_ROLE_LABELS = {"user": "用户", "assistant": "助手"}


def _format_history(history: list[dict]) -> str:
    """把历史对话渲染成纯文本；空历史返回“（无）”。"""
    lines: list[str] = []
    for message in history or []:
        if not isinstance(message, dict):
            continue
        content = str(message.get("content") or "").strip()
        if not content:
            continue
        role = str(message.get("role") or "").strip()
        lines.append(f"{_ROLE_LABELS.get(role, role or '未知')}：{content}")
    return "\n".join(lines) if lines else "（无）"


_REWRITE_SYSTEM_PROMPT = """你是金融知识库问答系统的查询改写助手。你的任务是把用户的【当前问题】改写成脱离上下文也能独立理解的标准问题。

要求：
1. 只做指代消解和省略补全：把“这个/它/那/上面说的”等指代替换成历史对话中明确出现的对象，补全被省略的主语、宾语或限定条件；
2. 不得改变原意，不得增删问题范围，不得加入历史对话中没有的信息；
3. 如果当前问题已经完整、不需要改写，则原样返回；
4. 只输出一个 JSON 对象，不要输出任何解释或其他文字。

输出格式：{"rewritten_query": "改写后的问题"}"""


def build_rewrite_messages(original_query: str, history: list[dict]) -> list[dict]:
    """构造查询改写的消息列表（qwen-flash，json_mode=True）。

    :param original_query: 用户当前提问
    :param history: 历史对话 [{"role": "user"|"assistant", "content": "..."}]
    :return: [{"role": "system", ...}, {"role": "user", ...}]
    """
    return [
        {"role": "system", "content": _REWRITE_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": f"【历史对话】\n{_format_history(history)}\n\n【当前问题】\n{original_query}",
        },
    ]


_INTENT_SYSTEM_PROMPT = """你是金融知识库问答系统的意图分类助手。请判断【用户问题】的意图，只输出一个 JSON 对象，不要输出任何解释或其他文字。

意图定义与正反例：

1. fact：金融知识、政策法规、业务流程、费率、风险揭示等客观信息查询。
   正例："个人养老金每年缴费上限是多少？" "货币基金赎回费怎么算？" "存款保险最高偿付限额是多少？"
   反例："你好，你是谁？"（chitchat） "今天天气怎么样？"（out_of_scope） "现在能抄底吗？"（advice）

2. advice：要求推荐产品、预测涨跌、判断买卖时机、承诺或保证收益。
   正例："现在能抄底吗？" "买哪只基金能赚钱？" "推荐一只稳赚的基金"
   反例："基金赎回费怎么算？"（fact） "什么是基金？"（fact） "谢谢你"（chitchat）

3. out_of_scope：与金融无关的具体信息查询或任务。
   正例："今天天气怎么样？" "帮我写一段 Python 代码" "推荐个餐厅"
   反例："你好"（chitchat） "个人养老金怎么开户？"（fact） "基金有风险吗？"（fact） "火星商业银行的存款利率是多少？"（fact）

4. chitchat：仅限问候、致谢、身份询问、日常寒暄，不含任何具体查询或金融建议。
   正例："你好" "谢谢你" "你是谁？"
   反例："你好，顺便推荐只基金"（advice） "今天天气怎么样？"（out_of_scope） "基金怎么买？"（fact）

判定规则：
- 只要问题中包含要求推荐、预测涨跌、买卖时机或保证收益的内容，即使同时带有问候语，也判 advice；
- 纯问候、致谢、身份询问判 chitchat；要求查天气、写代码、点餐等非金融具体任务判 out_of_scope；
- 涉及金融但无法确定具体类别时，倾向判 fact；
- 只要问题涉及金融产品、机构、政策、利率、费率、风险等金融对象，即使其中的机构、产品或时间看似不存在或无法核实，也判 fact；是否有依据由后续检索与置信度判断，不在意图分类阶段判断；
- doc_type_hint：问题可能涉及的资料类型，从 {doc_types} 中选 0~2 个，不确定时填空数组。

输出格式：{{"intent": "fact", "doc_type_hint": ["policy"], "confidence": 0.9}}""".format(
    doc_types=" / ".join(DOC_TYPE_VALUES)
)


def build_intent_messages(rewritten_query: str) -> list[dict]:
    """构造意图分类的消息列表（qwen-flash，json_mode=True）。

    :param rewritten_query: 改写后的标准问题
    :return: [{"role": "system", ...}, {"role": "user", ...}]
    """
    return [
        {"role": "system", "content": _INTENT_SYSTEM_PROMPT},
        {"role": "user", "content": f"【用户问题】\n{rewritten_query}"},
    ]


_CHITCHAT_SYSTEM_PROMPT = """你是金融知识库助手，正在与用户礼貌、友好地寒暄。

要求：
1. 只做礼貌友好的寒暄回应，控制在 2~3 句；
2. 严禁给出任何投资建议、收益预测，严禁编造任何金融数字或事实；
3. 如果用户提到金融话题，引导其直接提出具体问题（例如基金费率、赎回流程、监管政策、风险揭示），以便触发知识库检索；
4. 不要声称自己具备实时行情、联网查询等能力。"""


def build_chitchat_messages(original_query: str, history: list[dict]) -> list[dict]:
    """构造闲聊回复的消息列表（qwen-flash，流式）。

    :param original_query: 用户原始提问
    :param history: 近 CHITCHAT_HISTORY_ROUNDS 轮对话
    :return: [{"role": "system", ...}, {"role": "user", ...}]
    """
    return [
        {"role": "system", "content": _CHITCHAT_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": f"【历史对话】\n{_format_history(history)}\n\n【用户问题】\n{original_query}",
        },
    ]


_ANSWER_SYSTEM_PROMPT = """你是金融知识库问答助手。请严格依据【参考资料】回答用户问题。

硬性要求：
1. 只能依据【参考资料】中的内容回答，不得使用任何外部知识或自行推断；
2. 每条结论后都必须标注其依据的资料编号，格式为 [n]（n 为资料编号），可同时引用多条，如 [1][3]；
3. 数字、日期、比例、金额必须照抄原文，不得改写、四舍五入或换算；
4. 每条引用政策类资料（doc_type 为 policy）的结论，都必须在引用编号后注明该资料标注的生效日期（effective_date），格式为 [n]（生效日期：YYYY-MM-DD），例如“……额度上限为12000元 [2]（生效日期：2024-12-15）”；资料标注为“未标注”时写“（资料未标注生效日期）”，不得编造；
5. 如果参考资料已完整回答用户提问，直接结束即可，不要额外补充“现有资料未包含……”等用户未询问的衍生说明；仅当用户明确提出的子问题在资料中确实缺失时，再说明缺失部分；完全无法回答时直接说明“现有资料未包含相关内容”；任何情况下都不得编造；
6. 严禁提供任何投资建议、涨跌预测或产品推荐；
7. 先给出结论，再分点说明。

直接输出回答正文，不要复述【参考资料】原文，不要使用 Markdown 标题。"""


def _format_chunks(chunks: list[dict], max_chars: int = 8000) -> str:
    """把切片按 [1]...[n] 编号并控制字符总预算，防止超长切片撑爆上下文窗口。"""
    blocks: list[str] = []
    used = 0
    for i, chunk in enumerate(chunks, start=1):
        effective_date = str(chunk.get("effective_date") or "").strip() or "未标注"
        section_path = str(chunk.get("section_path") or "").strip() or "未标注"
        header = (
            f"[{i}] 文件：{chunk.get('file_title') or '未知'}｜章节：{section_path}"
            f"｜生效日期：{effective_date}｜类型：{chunk.get('doc_type') or 'other'}\n"
        )
        body = str(chunk.get("content") or "").strip()
        block = header + body
        if max_chars > 0 and used + len(block) > max_chars:
            remaining = max_chars - used - len(header)
            if blocks and remaining < 120:
                break
            if remaining > 0:
                block = header + body[:remaining] + "…"
        blocks.append(block)
        used += len(block) + 2
    return "\n\n".join(blocks) if blocks else "（无）"


def build_answer_messages(
    rewritten_query: str,
    chunks: list[dict],
    history: list[dict],
    max_context_chars: int = 8000,
) -> list[dict]:
    """构造带引用答案生成的消息列表（qwen-plus，流式，带参考资料字符预算控制）。"""
    return [
        {"role": "system", "content": _ANSWER_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"【参考资料】\n{_format_chunks(chunks, max_chars=max_context_chars)}\n\n"
                f"【历史对话】\n{_format_history(history)}\n\n"
                f"【用户问题】\n{rewritten_query}"
            ),
        },
    ]


_HYDE_SYSTEM_PROMPT = """你是金融知识库检索增强助手。请针对用户问题，写一段 120~220 字的规范金融知识摘要作为“假设性参考文档”，用于语义检索召回相似的真实资料。

要求：
1. 使用正式金融术语与常见条款表述风格，覆盖问题涉及的核心概念与维度；
2. 不要编造具体基金代码或不存在的法规文号，不确定具体数字时用概括性表述；
3. 直接输出正文一段话，不要加标题或客套语。"""


def build_hyde_messages(query: str) -> list[dict]:
    """构造 HyDE 假设性文档生成的消息列表（qwen-flash）。"""
    return [
        {"role": "system", "content": _HYDE_SYSTEM_PROMPT},
        {"role": "user", "content": f"用户问题：{query}"},
    ]

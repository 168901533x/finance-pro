"""在线问答图（LangGraph）：n1 改写 → n2 意图分类 → [n2b 闲聊 | n4 混合检索 → n5 重排截断 → n6 置信度判断 → n7 组装 Prompt → n8 流式生成 → n9 后校验] → n10 持久化。

MVP 裁剪：跳过 n3_entity_confirm，不操作 fin_entities，不做实体澄清追问。
"""

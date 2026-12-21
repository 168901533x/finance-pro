# Finance-pro 金融知识库问答系统

## 目录结构
- `01-需求与PRD/`：PRD v1.3 文档与系统全景图
- `02-架构与设计/`：概要设计总纲 v1.1、模块与接口设计 v1.1、分层系统架构图与双工作流流程图
- `03-评测/`：评测集（含闲聊与混合句用例）与 E1~E6 消融实验结果
- `资料/`：金融知识库原始资料（5 真实官网 PDF + 5 DOCX + 5 TXT，扁平混放）与评测真值对照表
- `code/`：源代码与运维脚本（`code/src/` 下按 `config / db / models / tool / import_processor / query_processor / web / eval` 划分）

## 核心特性
- **离线导入图（7 节点）**：MinerU(PDF) / python-docx(DOCX) / TXT 解析 → `qwen-flash` 自动判定 `doc_type` 与元数据 → 差异化切分 → 本地 `bge-m3` 双向量 → 按 MD5 幂等入 Milvus
- **在线问答图（11 节点 + 4 路路由）**：多轮改写 → 规则优先 + LLM 意图分类 → `n2b_chitchat` 独立闲聊节点 / 合规纯拒答 / MongoDB 有效 `doc_id` 过滤 + Milvus 混合检索 → `gte-rerank` 断崖截断 → 低置信度拒答 → `qwen-plus` 强制引用流式生成
- **登录与角色隔离**：MySQL `users` 表 + JWT 鉴权（`login.html` 注册/登录，`user` 仅问答并按 `user_id` 隔离历史，`admin` 可选导入管理或问答）

## 技术栈
FastAPI + fetch SSE + JWT · LangGraph · Qwen(`qwen-plus` / `qwen-flash` / `gte-rerank`) · `bge-m3` 本地双向量 · MinerU · Milvus / MongoDB / MinIO / MySQL（虚拟机）

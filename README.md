# Finance-pro 金融知识库问答系统

## 目录结构
- `01-需求与PRD/`：PRD 文档与系统全景图
- `02-架构与设计/`：概要设计总纲、模块与接口设计、分层架构图与双工作流流程图
- `03-评测/`：评测集与消融实验结果
- `资料/`：金融知识库原始资料（5 真实官网 PDF + 5 DOCX + 5 TXT，扁平混放）
- `code/`：源代码与脚本（`code/src/` 下按 config / db / models / tool / import_processor / query_processor / web / eval 划分）

## 技术栈
FastAPI + SSE · LangGraph · Qwen(qwen-plus / qwen-flash / gte-rerank) · bge-m3 本地双向量 · MinerU · Milvus / MongoDB / MinIO（虚拟机）



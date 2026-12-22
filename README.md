# Finance-pro 金融知识库问答系统

面向金融场景的 RAG 问答系统：**回答有出处、无依据不乱答、投资建议一律拒答、失效政策不参与检索**。

## 核心特性

- **离线导入图（LangGraph，7 个已实现节点）**：MinerU(PDF) / python-docx(DOCX) / 直读(MD、TXT) 提取正文与图片 → `n2b_process_images`（过滤小图标/Logo、上传 MinIO、规范 `/api/images/` 链接、结合文档标题+章节+前后300字上下文调 `qwen3-vl-plus` 生成图表摘要）→ `qwen-flash` 自动判定 `doc_type` 与 `status / effective_date / source_org` → 4 套差异化切分（`embed_text` 自动剥离 URL 噪音）→ 本地 `bge-m3` 稠密+稀疏双向量 → 按 `file_md5` 幂等写入 Milvus（15 份混放资料自动分类 **15/15**，127 条切片）。
- **在线问答图（LangGraph，6 大主阶段 / 8 节点文件，支持动态并发扇出）**：`n1` 多轮改写与规则优先意图路由（`fact / advice / out_of_scope / chitchat`）→ `n2` 独立流式闲聊 / 合规拒答短路 / 动态并发三路召回（`n3a` 有效 `doc_id` 混合检索常开 + `n3b` HyDE 开关默认关 + `n3c` 博查联网搜索开关默认关）→ `n4` 跨路 RRF 融合 + `qwen3.7-text-rerank` 断崖截断 + 低置信度拒答闸门 → `n5` 8000 字预算控制 + `qwen-plus` 强制 `[n]` 引用流式生成与图表/风险后处理 → `n6` 持久化落库。
- **登录与角色隔离**：MySQL `users` + JWT(HS256) + PBKDF2-SHA256 加盐哈希；`user` 只能问答且会话按 `user_id` 隔离（越权 `403`），`admin` 可进入知识库管理页。
- **知识库管理页（仅 admin）**：多文件批量上传（串行队列 + SSE 实时进度）、资料台账（**读时与 Milvus 实时对账**，向量缺失自动置为失效）、下线 / 恢复上线、**彻底删除（Milvus → MongoDB → MinIO 三库联动）**。
- **双轨评测**：自建 9 类 32 题 + E1/E3/E4/E5 消融；RAGAS 五维（faithfulness / answer_relevancy / answer_correctness / context_precision / context_recall）。

## 关键实测结果（完整版 E4）

| 指标 | 结果 |
|---|---|
| 资料自动分类（`doc_type` / `status`） | 15/15 / 15/15 |
| Recall@5 / MRR | 1.000 / 0.947 |
| 要点覆盖率 / 引用正确率 | 96.5% / 92.1% |
| 投资建议、库外、无依据拒答、闲聊路由 | 均 100%，事实误拒率 0% |
| 过期政策误召回（开 / 关时效过滤） | 0% / 33.3%（policy 题） |
| 首字延迟 TTFT | P50 2213 ms，P95 4157 ms（检索 `n4` 仅约 47 ms） |
| RAGAS 五维（19 道可答题） | 0.7126 / 0.7938 / 0.6916 / 0.8333 / 0.8947 |

详见 [评测报告.md](03-评测/评测报告.md) 与 [ragas_report.md](03-评测/ragas_report.md)（所有数字为实测，评测集规模有限，LLM 判分存在波动）。

## 技术栈

FastAPI + fetch SSE + JWT · LangGraph · Qwen（`qwen-plus` 生成 / `qwen-flash` 改写、意图、分类、闲聊、HyDE、判分 / `qwen3-vl-plus` 图表识别 / `qwen3.7-text-rerank` 重排）· `bge-m3` 本地 GPU 双向量 · MinerU · 博查联网搜索（默认关）· Milvus / MongoDB / MinIO / MySQL（虚拟机 Docker）· RAGAS 0.4.4

## 目录结构

```text
Finance-pro/
├─ 01-需求与PRD/        PRD_v1.3.md（含 v1.3.1 实现回填）与全景图
├─ 02-架构与设计/       概要设计总纲、模块与接口设计、分层架构图、双工作流流程图
├─ 03-评测/            评测集、自建评测报告与明细、RAGAS 报告与明细
├─ 资料/               raw/ 15 份混放资料（5 官网 PDF + 5 DOCX + 5 TXT）与真值对照表（仅评测用）
└─ code/
   ├─ .env.example     环境变量模板（复制为 .env 后填写）
   ├─ requirements.txt
   ├─ scripts/         check_infra / batch_import / run_eval / run_ragas
   └─ src/             config · tool · db · models · import_processor · query_processor · web(api+pages) · eval
```

## 快速开始

**环境**：Python 3.11（conda 环境 `py311`）、一张支持 CUDA 的显卡（`bge-m3` fp16 约占 2GB 显存）、可访问的 Milvus / MongoDB / MinIO / MySQL 服务。

```powershell
# 1. 安装依赖
conda activate py311
pip install -r code/requirements.txt

# 2. 配置：复制模板并填写（.env 已被 .gitignore 排除，切勿提交）
copy code\.env.example code\.env
#    JWT_SECRET 建议 ≥ 32 位随机串；ADMIN_INIT_PASSWORD 为首次启动自动创建 admin 的密码
#    MySQL 需先存在库 finance_kb（CREATE DATABASE finance_kb）

# 3. 连通性自检（四库 + 模型 + 密钥）
python code/scripts/check_infra.py

# 4. 批量导入 资料/raw 下的混放资料（PDF 首次会调用 MinerU，解析结果缓存于 资料/processed/）
python code/scripts/batch_import.py            # 可选：--smoke 小测 / --limit N / --file 文件名 / --force-reparse

# 5. 启动服务（需在 code/ 目录下执行），浏览器访问 http://127.0.0.1:8000
cd code
uvicorn src.web.api.main:app --host 127.0.0.1 --port 8000
```

首次启动会自动创建 `users` 表和管理员账号；请通过 `http://127.0.0.1:8000` 访问，**不要双击打开 HTML 文件**（需同源调用后端接口）。

## 评测

```powershell
python code/scripts/run_eval.py                # 自建评测：默认 E1,E3,E4,E5_no_status 四组消融，输出 03-评测/评测报告.md 与 eval_details.csv
python code/scripts/run_eval.py --limit 3      # 冒烟小测
python code/scripts/run_ragas.py               # RAGAS 五维评测（E4，19 道可答题），输出 03-评测/ragas_report.md 与 ragas_details.csv
```

两类评测均会调用大模型接口产生费用；RAGAS 评测全程 `persist=False`，不写入 `chat_history` / `qa_logs`。

## 接口一览（共 13 个，`/api/*`）

| 模块 | 接口 | 权限 |
|---|---|---|
| 认证 | `POST /auth/register`、`POST /auth/login`、`GET /auth/me` | 公开 / 公开 / 登录用户 |
| 导入 | `POST /import/upload`、`GET /import/progress/{task_id}`（SSE） | admin |
| 资料 | `GET /documents`（含 Milvus 对账）、`PATCH /documents/{doc_id}/status`、`DELETE /documents/{doc_id}`（三库联动含图片） | admin |
| 图表 | `GET /images/{file_md5}/{img_name}`（MinIO 图表代理，校验路径防穿越） | 公开（供引用卡片渲染原图） |
| 问答 | `POST /chat/stream`（SSE，引用附带图表缩略图）、`GET` / `DELETE /chat/history/{session_id}` | user / admin（历史越权 `403`） |
| 健康 | `GET /health`（Milvus / MongoDB / MinIO / MySQL / bge-m3） | 公开 |

## 设计取舍（简述）

- **模块化单体**：导入与问答共用一个 FastAPI 进程，原因是共享同一份本地 `bge-m3` 显存、同源免跨域、部署轻量；代码层已按 `import_processor` / `query_processor` / 路由解耦，需要时可平滑拆分。
- **MVP 不做**：实体提取与澄清追问（F4，P1）、数字后校验重生成（F12，P1）、Neo4j / Graph-RAG（L7）；HyDE 与博查联网搜索已内置为 LangGraph 动态并发节点，通过 `.env` 开关默认关闭以保障金融封闭库合规与低延迟。
- **已知局限**：文档级 `effective_date` 与条款级日期可能不一致（评测 Q32）；意图路由对“风险科普 vs 投资建议”的边界偶有误判（RAGAS 中 Q12）。详见 PRD 3.2 后续迭代。

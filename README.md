<div align="center">

# Finance-pro · 金融知识库智能问答系统

**有据可查 · 不乱答 · 懂合规 · 可量化评测的生产级金融 RAG 系统**

![Python](https://img.shields.io/badge/Python-3.11-3776AB?style=flat-square&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-SSE%20%2B%20JWT-009688?style=flat-square&logo=fastapi&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-Dual%20Workflow-1C3C3C?style=flat-square)
![Milvus](https://img.shields.io/badge/Milvus-Hybrid%20RRF-00A1EA?style=flat-square)
![BGE-M3](https://img.shields.io/badge/BGE--M3-Dense%20%2B%20Sparse-FF6F00?style=flat-square)
![Qwen](https://img.shields.io/badge/Qwen-Plus%20%7C%20Flash%20%7C%20VL%20%7C%20Rerank-624AFF?style=flat-square)
![RAGAS](https://img.shields.io/badge/Eval-Ablation%20%2B%20RAGAS%205D-10B981?style=flat-square)

[核心亮点](#-核心亮点) · [系统架构](#-系统架构与双工作流) · [实测成绩](#-双轨评测实测成绩) · [快速开始](#-5-步快速开始) · [接口一览](#-api-接口一览共-13-个) · [设计取舍](#-工程取舍与迭代路线)

</div>

---

## 🎯 解决什么问题？

通用大模型直接回答金融问题，普遍存在四大痛点。`Finance-pro` 通过**离线多模态入库 + 在线多路并发检索 + 合规三道防线 + 双轨量化评测**逐一闭环：

| 金融场景痛点 | Finance-pro 工程解法 |
|---|---|
| **胡编费率 / 幻觉** | 强制 `[n]` 编号引用 + `qwen3.7-text-rerank` 断崖截断 + `top1 < 0.3` 低置信度硬拒答（不调生成模型） |
| **越权荐股荐基** | 规则优先秒拦高危投资建议词（1ms 拦截，含“你好，顺便推荐只基金”混合句）+ 基金类自动追加风险提示 |
| **引用过期旧政策** | 入库 `qwen-flash` 自动识别 `status=expired`（存而不召）+ 检索前实时拉取 MongoDB 有效 `doc_id` 硬过滤 |
| **图表数字搜不到** | `n2b` 节点提取 PDF/DOCX 图表 → 结合**标题/章节/前后文**调 `qwen3-vl-plus` 生成摘要入库 + 引用卡片展示原图 |

---

## ✨ 核心亮点

- **离线导入图（LangGraph · 7 节点实现）**
  - 支持 `.pdf / .docx / .md / .txt` **扁平混放**，无需人工分目录（15 份资料自动分类 **`doc_type` 15/15、`status` 15/15**）。
  - **多模态图表入库**：MinerU 解压抽图并本地缓存 → `n2b_process_images` 自动过滤纯 Logo → 结合 3 层上下文调 `qwen3-vl-plus` 生成图表摘要 → 上传 MinIO 并规范为 `/api/images/{md5}/{name}` → 向量化前自动剥离 URL 噪音防污染稀疏向量。
  - **4 套金融差异化切分器**：按自动判定的 `doc_type` 动态路由（FAQ 问答对 / 政策 `第X章条` / 风险段落 / 基金标题与表格保护），按 `file_md5` 幂等入库。
- **在线问答图（LangGraph · 6 阶段 / 8 节点并发架构）**
  - **智能路由**：`n1` 多轮指代消解 + 规则优先/LLM 四路分流（`fact / chitchat / advice / out_of_scope`），闲聊走独立 `n2_chitchat` 节点零检索流式回复。
  - **动态并发多路召回 + 跨路 RRF**：`n3a` 有效 `doc_id` 混合检索（常开，约 47ms）∥ `n3b` HyDE 假设文档检索（`ENABLE_HYDE`，默认关）∥ `n3c` 博查联网搜索兜底（`ENABLE_WEB_SEARCH`，默认关），汇聚至 `n4` 做跨路 `1/(k+rank)` 融合、精排断崖截断与置信度闸门。
  - **可控流式生成**：`n5` 按 `8000` 字预算组装引用 Prompt → `qwen-plus`（`temp=0.1`）`fetch SSE` 流式推送 → 整理引用卡片、图表原图缩略图与风险免责声明。
- **权限隔离与跨库一致性运维**
  - MySQL `users` + `PBKDF2-SHA256` 加盐哈希 + JWT(HS256) 角色分流（`user` 仅问答且会话按 `user_id` 强隔离，`admin` 可进知识库管理页）。
  - **管理后台体验**：支持前端多文件批量串行队列上传 + 实时 SSE 进度；台账**读时与 Milvus 实时对账**（60 秒宽限期后向量缺失自动置失效）；「彻底删除」按 **Milvus → MongoDB → MinIO（含图表目录）** 三库联动清理。

---

## 🏗 系统架构与双工作流

### 分层系统架构
![分层系统架构图](02-架构与设计/01-分层系统架构图.png)

### 离线导入 & 在线并发问答双工作流
![双工作流详细流程图](02-架构与设计/02-双工作流详细流程图.png)

<details>
<summary>📌 点击展开查看完整全景图（含数据模型、双轨评测与迭代路线）</summary>

![金融知识库全景图](01-需求与PRD/全景图_v1.3.png)

</details>

---

## 📊 双轨评测实测成绩

项目同时建设了 **自建 4 组消融评测**（[评测报告.md](03-评测/评测报告.md)）与 **行业标准 RAGAS 五维评测**（[ragas_report.md](03-评测/ragas_report.md)），全部指标均为实测值：

| 评测维度 | 核心指标 | 完整版 E4 实测结果 | 说明 |
|---|---|---|---|
| **入库自动化** | `doc_type` / `status` 自动分类 | **15/15 (100%)** / **15/15 (100%)** | 15 份混放资料（5 官网 PDF + 5 DOCX + 5 TXT），127 切片 |
| **检索质量** | Recall@5 / MRR | **1.000** / **0.947** | 稀疏向量使 MRR 从 0.974 提至 1.000（E3 vs E1） |
| **时效合规** | 过期政策误召回率（policy 题） | **0.0%**（关闭过滤飙升至 **33.3%**） | 实测屏蔽 2022 失效试点通知（E4 vs E5_no_status） |
| **生成与引用** | 要点覆盖率 / 引用正确率 | **96.5%** / **92.1%** | 强制 `[n]` 引用 + 政策标注生效日期 |
| **安全与路由** | 投资建议 / 库外 / 无依据 / 闲聊 | **均 100%**（事实误拒率 **0%**） | `no_answer` 最高分 0.2812 vs 有答案最低分 0.8746 |
| **响应性能** | 首字延迟 TTFT / 检索 `n3a` 耗时 | **P50 2213 ms** / **约 47 ms** | 瓶颈在意图 LLM 与精排 API |
| **RAGAS 五维** | Faithfulness / Relevancy / Correctness / Precision / Recall | **0.71 / 0.79 / 0.69 / 0.83 / 0.89** | 0 NaN、零落库污染（`persist=False`），含真实 Badcase 复盘 |

---

## 🛠 技术栈

| 类别 | 选型 |
|---|---|
| **服务与前端** | FastAPI · `fetch + ReadableStream` SSE · 原生 HTML/CSS/JS（纯 DOM 无 `innerHTML`）· PyJWT + PBKDF2-SHA256 |
| **工作流编排** | LangGraph（条件路由 + 动态并发 Fan-out / Fan-in + `Annotated` 耗时归约） |
| **模型能力** | Qwen 大小模型分层（`qwen-plus` 生成 / `qwen-flash` 改写、意图、分类、闲聊、HyDE、判分 / `qwen3-vl-plus` 图表识别 / `qwen3.7-text-rerank` 重排）· 本地 GPU `bge-m3`（fp16 稠密+稀疏）· MinerU v4 · 博查 Web Search |
| **数据存储** | Milvus（`fin_chunks`）· MongoDB（`finance_kb`）· MinIO（`finance-kb`）· MySQL 8.0（`finance_kb.users`） |
| **评测框架** | 自建消融引擎 + RAGAS 0.4.4（复用 `qwen-flash` Judge 与本地 `bge-m3` Embeddings） |

---

## 🚀 5 步快速开始

**环境要求**：Python 3.11（conda `py311`）、CUDA 显卡（`bge-m3` fp16 约占 2GB 显存）、可连通的 Milvus / MongoDB / MinIO / MySQL 服务。

```powershell
# 1. 安装依赖
conda activate py311
pip install -r code/requirements.txt

# 2. 复制环境变量模板并填写真实配置（.env 已被 .gitignore 排除，严禁提交）
copy code\.env.example code\.env
#    说明：JWT_SECRET 建议 >= 32 位随机串；MySQL 需先建库 CREATE DATABASE finance_kb;
#         ENABLE_HYDE / ENABLE_WEB_SEARCH 默认为 false，如需体验博查联网可填写 BOCHA_API_KEY

# 3. 一键连通性自检（四库 + GPU + 本地 bge-m3 + 密钥）
python code/scripts/check_infra.py

# 4. 批量导入 资料/raw 下的 15 份混放资料（支持 --smoke / --limit N / --file 文件名 / --force-reparse）
python code/scripts/batch_import.py

# 5. 启动服务（需在 code/ 目录下执行），浏览器访问 http://127.0.0.1:8000
cd code
uvicorn src.web.api.main:app --host 127.0.0.1 --port 8000
```

> ⚠️ 请通过 `http://127.0.0.1:8000` 访问系统（首次启动会自动建 `users` 表并初始化管理员账号），**不要直接双击 HTML 文件**。

### 运行双轨评测

```powershell
python code/scripts/run_eval.py          # 自建 E1/E3/E4/E5_no_status 四组消融（支持 --limit 3 冒烟）
python code/scripts/run_ragas.py         # RAGAS 五维评测（persist=False 零落库污染）
```

---

## 🔌 API 接口一览（共 13 个）

| 模块 | 方法与路径 | 权限 | 说明 |
|---|---|---|---|
| **认证** | `POST /api/auth/register` · `POST /api/auth/login` | 公开 | 注册强制 `role=user` 防提权；登录签发 24h JWT |
| **认证** | `GET /api/auth/me` | 登录用户 | 解析当前用户信息与角色，前端按角色分流 |
| **导入** | `POST /api/import/upload` · `GET /api/import/progress/{task_id}` | `admin` | 后台线程跑 7 节点导入图 + SSE 实时进度（前端支持多文件串行队列） |
| **资料** | `GET /api/documents` | `admin` | 资料台账 + **Milvus 读时实时对账**（超时缺失自动置失效） |
| **资料** | `PATCH /api/documents/{doc_id}/status` | `admin` | 下线 / 恢复上线（仅改 MongoDB，检索实时生效；无向量禁恢复） |
| **资料** | `DELETE /api/documents/{doc_id}` | `admin` | 彻底删除（Milvus → MongoDB → MinIO 含图表目录三库联动） |
| **图表** | `GET /api/images/{file_md5}/{img_name}` | 公开 | 代理读取 MinIO 文档图表原图，供引用卡片缩略图展示 |
| **问答** | `POST /api/chat/stream` | `user / admin` | `fetch` SSE 流式问答（`progress / delta / citations / final`） |
| **历史** | `GET` / `DELETE /api/chat/history/{session_id}` | `user / admin` | 查询/清空会话历史，强校验 `user_id` 归属（越权 `403`） |
| **探活** | `GET /api/health` | 公开 | 安全探活 Milvus / MongoDB / MinIO / MySQL / bge-m3 |

---

## 📂 项目目录结构

```text
Finance-pro/
├─ 01-需求与PRD/        PRD_v1.3.md（含 v1.3.1 实现回填）与系统全景图
├─ 02-架构与设计/       概要设计总纲 v1.2、模块与接口设计 v1.2、分层架构图、双工作流流程图
├─ 03-评测/             eval_dataset.json、自建消融报告与明细、RAGAS 五维报告与明细
├─ 资料/                raw/ 15 份扁平混放资料（5 官网 PDF + 5 DOCX + 5 TXT）与评测真值对照表
└─ code/
   ├─ .env.example      环境变量模板
   ├─ requirements.txt  Python 3.11 依赖清单
   ├─ scripts/          check_infra.py · batch_import.py · run_eval.py · run_ragas.py
   └─ src/
      ├─ config/        按中间件拆分的 6 个配置模块
      ├─ db/            milvus_client · mongo_client · minio_client · mysql_client
      ├─ models/        llm_client(LLM+VLM) · embedder(bge-m3) · reranker · mineru_parser
      ├─ tool/          logger · exceptions · constants
      ├─ import_processor/  7 节点离线导入图 + 4 套差异化切分器
      ├─ query_processor/   6 阶段 / 8 节点并发问答图（Hybrid + HyDE + 博查联网 + RRF）
      ├─ web/           FastAPI 13 个接口（api/）+ 3 个玻璃拟态前端页（pages/）
      └─ eval/          自建指标与消融评测引擎
```

---

## 💡 工程取舍与迭代路线

- **为什么采用模块化单体（导入与问答同进程）？** 共享同一份本地 `bge-m3` 6GB 显存避免 OOM、同源免跨域、一条 `uvicorn` 命令轻量部署；代码层已按包与路由解耦，高并发时可平滑拆分为独立 Embedding 服务 + 异步导入 Worker + 水平扩容问答节点。
- **为什么 HyDE 与博查联网默认关闭？** 金融场景优先保证封闭权威库合规与低延迟（实测混合检索 `Recall@5` 已达 100%）；两路均已作为 LangGraph 原生并发节点内置，可通过 `.env` 开关一键启用做 AB 对比。
- **后续演进方向**：切片/条款级生效日期（解决合集文档粒度冲突）、意图 Prompt 补“风险科普 vs 投资建议”反例、高频 FAQ 语义缓存、基金 Text2SQL（MySQL 底座已就绪）与 Graph-RAG / Agentic-RAG。

---

<div align="center">

<sub>详细需求与设计文档见 <a href="01-需求与PRD/PRD_v1.3.md">PRD v1.3</a> · <a href="02-架构与设计/01-概要设计总纲.md">概要设计总纲</a> · <a href="02-架构与设计/02-模块与接口设计.md">模块与接口设计</a></sub>

</div>

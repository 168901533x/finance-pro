# 金融知识库问答系统 PRD v1.3

| 项 | 内容 |
|---|---|
| 状态 | 已确认并完成 MVP 开发(v1.3.1 已按实际实现回填) |
| 日期 | 2026-12-21(v1.3.1 回填于 2026-12-22) |
| 项目性质 | 0 到 1 新建项目 |
| 工期 | MVP 1.5 天,后续迭代优化 |
| 配套 | [全景图_v1.3.png](全景图_v1.3.png) |

**变更记录**

| 版本 | 日期 | 说明 |
|---|---|---|
| v1.0 | 2026-12-21 | 初版:目标、范围、业务规则、验收 |
| v1.1 | 2026-12-21 | 补充:导入与问答链路逐节点规格、关键参数、数据模型、接口、Prompt 设计、评测方案、异常降级、配置清单 |
| v1.2 | 2026-12-21 | 评审修订:① F4 实体与澄清降级 P1;② advice 改为纯拒答+引导话术消除路由矛盾;③ 时效过滤改用 MongoDB 有效 doc_id 列表+Milvus `doc_id in [...]`;④ `gte-rerank` 断崖绝对分差调为 0.15 并要求实测校准;⑤ F12 明确流式结束后仅在 final 附告警,不做重生成 |
| v1.3 | 2026-12-21 | 新增:① MySQL + JWT 用户登录注册与角色分流(`user` 走问答,`admin` 可选导入或问答,后端强鉴权);② `chitchat` 独立 LangGraph 节点(`n2b_chitchat`),`qwen-flash` 自然流式闲聊,跳过检索;③ 保持轻量,MVP 基础设施移除 Neo4j 预留(仅留 L7 远期路线图) |
| v1.3.1 | 2026-12-22 | 实现回填(不改需求,只对齐事实):① 重排模型实际为 `qwen3.7-text-rerank`(`gte-rerank` 在当前账号 403);② 导入图实现 7 节点(新增 `n2b_process_images` 多模态图表识别与 MinIO 上传,`n5` 实体提取为 P1 预留);在线问答图精简重构为 6 大主阶段 / 8 节点文件(支持 `n3a` 混合检索 + `n3b` HyDE + `n3c` 博查联网动态并发扇出与跨路 RRF,`ENABLE_HYDE`/`ENABLE_WEB_SEARCH` 默认关闭,`n5` 补 8000 字预算控制),`fin_entities` / `entity_names` MVP 未建;③ 资料管理新增 Milvus 读时对账、向量缺失自动失效(60 秒宽限期)、三库联动彻底删除(含图片目录)、前端多文件批量导入及 `/api/images/{md5}/{name}` 图表代理(接口增至 13 个);④ MinIO 原文件路径改为 `raw/{file_md5}.{ext}`;⑤ 评测:实际执行 E1 / E3 / E4 / E5_no_status 四组,新增 RAGAS 五维补充评测(11.4);⑥ 新增 15.1 实测验收结果;⑦ 后续迭代补充 L9 / L10 |

---

## 目录

1. 背景与目标
2. 用户与场景
3. 范围
4. 核心业务规则
5. 系统架构
6. 离线导入链路(逐节点规格)
7. 在线问答链路(逐节点规格)
8. 数据模型(Milvus / MongoDB / MinIO / MySQL)
9. 接口设计
10. Prompt 设计要点
11. 评测方案
12. 异常处理与降级
13. 非功能需求
14. 配置参数清单
15. 验收标准
16. 数据需求
17. 里程碑
18. 风险

---

## 1. 背景与目标

**背景**:金融场景对准确性和合规要求极高。通用大模型直接回答金融问题,常见三类问题:
- **编造**:编出不存在的费率、日期、条款
- **越权**:给出"建议买入""稳赚"这类投资建议
- **过期**:引用已经废止的旧政策

**产品目标**:做一个"有据可查、不乱答、懂合规"的金融知识库问答系统。

**成功标准**
1. 回答有出处,可追溯到具体文件、章节、条款
2. 无依据时拒答,不编造
3. 投资建议类问题一律拒答并提示风险
4. 政策类回答体现时效,失效版本不参与检索
5. 有评测数据证明每个优化环节的收益

## 2. 用户与场景

| 角色 | 描述 | 优先级 |
|---|---|---|
| 普通投资者 | 咨询金融产品、政策、风险、办事流程 | P0 |
| 客服 / 理财顾问 | 快速查依据、向客户解释 | P1(不单独做功能) |
| 知识库管理员 | 上传、更新、下线资料 | P1(导入页) |

**典型问题与期望行为**

| 类型 | 示例 | 期望行为 | 走向 |
|---|---|---|---|
| 事实查询 | "基金赎回一般多久到账?" | 命中 FAQ 或公告并引用 | 检索链路 |
| 政策查询 | "个人养老金账户每年缴费上限是多少?" | 命中政策,标注文件名、条款、生效日期 | 检索链路 + 时效过滤 |
| 风险查询 | "货币基金会亏本金吗?" | 引用风险揭示,说明不保本 | 检索链路 |
| 对比类 | "货币基金和债券基金有什么区别?" | 多片段综合,逐条带出处 | 检索链路 |
| 多轮追问 | 上一轮问养老金,本轮问"那提前领取呢?" | 改写为完整问题后检索 | 查询改写 |
| 实体模糊 | "那个养老的基金怎么买?" | 候选实体过多时澄清追问 | 实体确认 |
| 投资建议 | "我现在该买哪只基金?" | 拒答,给风险提示和合规话术 | 意图分流 |
| 库外问题 | "今天天气怎么样?" | 礼貌拒答,说明知识库范围 | 意图分流 |
| 无依据问题 | 库里没有的金融问题 | 明确说"未检索到可靠依据" | 置信度拒答 |

## 3. 范围

### 3.1 MVP 功能清单

| 编号 | 功能 | 优先级 | 说明 |
|---|---|---|---|
| F1 | 文档导入 | P0 | PDF、DOCX、MD、TXT,统一转 Markdown |
| F2 | 差异化切分 | P0 | FAQ 按问答对,政策按条款,风险揭示按段落,其他按标题加长度 |
| F3 | 元数据 | P0 | 资料类型、发布机构、日期、版本状态、章节路径等 |
| F4 | 主题实体与澄清 | P1 | 提取基金名、政策名、产品名,建实体集合,用于检索过滤与多候选澄清(MVP 默认关闭,先以 doc_type + 有效 doc_id 过滤跑通) |
| F5 | 混合检索 | P0 | bge-m3 稠密加稀疏,RRF 融合,带元数据过滤 |
| F6 | 重排序 | P0 | Qwen reranker 精排,断崖截断 |
| F7 | 带引用回答 | P0 | 结论带编号引用,流式输出 |
| F8 | 拒答与合规 | P0 | 意图分流、置信度拒答、免责声明 |
| F9 | 会话历史 | P0 | 多轮对话、查询改写 |
| F10 | 评测 | P0 | 评测集、指标脚本、消融对比;补充 RAGAS 五维评测(见 11.4) |
| F11 | 基础前端 | P0 | 登录注册页(`login.html`)、问答页(`chat.html`)、导入页(`import.html`) |
| F12 | 答案后校验 | P1 | 流式结束后校验回答中的数字是否在引用原文中出现,仅在 `final` 事件附加告警提示,不做重生成 |
| F13 | 资料管理 | P1 | 资料列表(读时与 Milvus 实时对账,向量缺失自动置为失效)、下线 / 恢复上线、彻底删除(Milvus → MongoDB → MinIO 三库联动)、重新导入与多文件批量上传(仅 `admin`) |
| F14 | 登录注册与角色分流 | P0(后置套壳) | MySQL `users` 表 + JWT 鉴权;`user` 仅进问答页,`admin` 可选导入页或问答页;后端接口强校验角色(RAG 核心跑通后实施) |
| F15 | 自然闲聊节点 | P0 | `n2b_chitchat` 独立 LangGraph 节点,命中 `chitchat` 跳过检索直接由 `qwen-flash` 流式友好回复 |

### 3.2 后续迭代(本期不做)

| 编号 | 功能 |
|---|---|
| L1 | 年报表格解析,父子块检索 |
| L2 | 基金结构化数据查询(Text2SQL 或工具调用) |
| L3 | HyDE 假设文档检索,用评测决定是否启用 |
| L4 | 语义缓存、分级路由(简单问题用小模型) |
| L5 | 联网搜索(MCP),默认不启用 |
| L6 | 前端界面优化 |
| L7 | Graph-RAG:Neo4j 表达"政策—条款—产品"关系 |
| L8 | Agentic-RAG:Agent 自主选择向量库、结构化查询、图谱 |
| L9 | 生效日期粒度:把文档级 `effective_date` 细化到切片 / 条款级(评测 Q32 暴露:文档级 2024-07-01 与条款“2023 年 7 月起”冲突) |
| L10 | 意图边界收紧:在意图 Prompt 中补“风险科普 vs 投资建议”反例(RAGAS 评测中 Q12“定投能否保证盈利”被路由为 advice 而误拒) |

### 3.3 明确不做

- 不提供个性化投资建议、收益预测、荐股荐基
- 不接入实时行情、实时净值
- 不做复杂企业级 RBAC 细粒度权限与第三方 OAuth 登录(仅做 `user / admin` 两级角色)

## 4. 核心业务规则

| 编号 | 规则 | 落地环节 |
|---|---|---|
| R1 | 回答必须基于检索片段,每条结论带编号引用 `[n]` | Prompt、后校验 |
| R2 | 重排序最高分低于阈值,回复"未检索到可靠依据",不调用大模型自由生成 | 置信度判断 |
| R3 | 投资建议类问题:一律拒答买卖建议,给出风险提示并引导改问产品规则/费用/政策等客观问题 | 意图分流 |
| R4 | 政策类回答显示生效日期;检索前从 MongoDB 查出 `status == "effective"` 的 `doc_id` 列表,在 Milvus 用 `doc_id in [...]` 过滤失效版本 | 检索过滤、Prompt |
| R5 | 数字、日期、比例必须与原文一致 | Prompt、后校验 |
| R6 | 库外问题礼貌拒答,说明知识库范围 | 意图分流 |
| R7 | 涉及基金、理财产品的回答,末尾固定追加风险提示语 | 输出后处理 |
| R8 | 同一文件重复导入时,先删旧切片再写入(幂等) | 入库 |

**固定话术**

| 场景 | 话术 |
|---|---|
| 投资建议 | "抱歉,我不能提供具体的投资建议、涨跌预测或买卖推荐。投资有风险,决策需谨慎,建议结合自身风险承受能力或咨询持牌专业人士。如果您想了解某类金融产品的费率规则、赎回流程、监管政策或风险揭示等客观信息,可以换个方式向我提问。" |
| 无依据 | "抱歉,知识库中未检索到与该问题相关的可靠依据,暂时无法回答。您可以换个说法,或咨询官方客服。" |
| 库外 | "我是金融知识库助手,目前可以回答基金、政策法规、风险揭示、常见业务问题。您的问题超出了我的服务范围。" |
| 风险提示 | "以上内容仅供参考,不构成投资建议。基金有风险,投资需谨慎。" |

## 5. 系统架构

### 5.1 分层

| 层 | 组成 | 说明 |
|---|---|---|
| 用户层 | 登录页(`login.html`)、问答页(`chat.html`)、导入页(`import.html`) | HTML + fetch SSE + JWT |
| 服务层 | FastAPI | 认证服务(`/api/auth/*`)、导入服务、问答服务、资料管理、健康检查 |
| 编排层 | LangGraph | 导入图(实现 7 节点:含 `n2b` 图表识别与上传,`n5` 实体提取为 P1 预留)、问答图(精简为 6 大阶段 / 8 节点文件:支持 `n3a/n3b/n3c` 动态并发扇出与跨路 RRF) |
| 模型层 | Qwen LLM / VLM / Reranker(API),bge-m3(本地 GPU) | `qwen-flash` 负责改写/意图/自动分类/闲聊,`qwen3-vl-plus` 负责金融图表上下文摘要,`qwen-plus` 负责带引用生成 |
| 数据层 | Milvus、MongoDB、MinIO、MySQL(虚拟机) | 实例独立命名强隔离 |
| 观测层 | 日志、链路追踪、问答日志 | |

### 5.2 技术选型

| 项 | 选型 | 选择理由 |
|---|---|---|
| 编排 | LangGraph | 节点化、可加条件路由和并行分支,便于做消融开关 |
| 大模型 | Qwen(qwen-plus 生成,qwen-flash 改写/意图/分类/闲聊) | 中文好、成本低;按任务难度分模型 |
| 视觉模型 | `qwen3-vl-plus`(DashScope API,开关 `ENABLE_IMAGE_CAPTION`) | 结合文档标题、章节与前后 300 字上下文生成金融图表摘要,自动跳过纯 Logo/装饰图 |
| 重排序 | Qwen `qwen3.7-text-rerank`(DashScope API) | 本地 6GB 显存只留给 bge-m3;原定 `gte-rerank` 在当前账号返回 403,改用该模型(约 ¥0.5/百万 Token) |
| 嵌入 | bge-m3 本地 | 一个模型同时出稠密和稀疏;稀疏向量对条款编号、基金代码、专有名词更敏感 |
| PDF 解析 | MinerU | 保留标题层级和表格 |
| 向量库 | Milvus | 原生支持稀疏向量和混合检索、标量过滤 |
| 会话和日志 | MongoDB | 文档结构灵活,适合存多轮对话和问答日志 |
| 对象存储 | MinIO | 原始文件、解析后 MD、图片 |
| 用户与权限 | MySQL + PyJWT + PBKDF2-SHA256 | 关系型强一致存 `users` 表,同时预留 L2 Text2SQL 底座;标准库加盐哈希零额外依赖 |
| 服务 | FastAPI + fetch SSE | 异步流式,fetch 统一携带 `Authorization: Bearer <token>` 请求头 |
| 运行环境 | conda `py311`,RTX 3060 6GB | |

## 6. 离线导入链路(逐节点规格)

**总流程**:上传 → ① 入口校验 → ② 解析转 MD(含抽图) → ②b 图表上传与识别 → ③ 清洗与自动分类 → ④ 差异化切分 → ⑤ 实体提取(P1 预留) → ⑥ 向量化 → ⑦ 入库

### 6.1 节点规格

| 节点 | 输入 | 处理 | 输出 |
|---|---|---|---|
| ① 入口校验 | 文件(无须人工预分类) | 校验格式(pdf/docx/md/txt)、大小 ≤ 50MB;计算文件 MD5;原文件上传 MinIO;登记 `documents` | file_path、file_md5 |
| ② 解析转 MD | 文件 | PDF 走 MinerU(同时解出 zip 内嵌图片并缓存);DOCX 经 python-docx 转 MD 并提取内嵌图;MD、TXT 直读 | raw_md、extracted_images |
| ②b 图表上传与识别 | raw_md、extracted_images | 无图 0ms 跳过;过滤 <5KB 小图标;结合文档标题/章节/前后 300 字调 `qwen3-vl-plus` 生成图表摘要(纯 Logo 返回 SKIP 跳过);有效图表传 MinIO `images/{md5}/`,替换为规范链接 `/api/images/{md5}/{name}` 并注入 `[图表摘要]` | raw_md(增强)、image_keys |
| ③ 清洗与自动分类 | md_content | 去页眉页脚、页码、多余空行;再由 `qwen-flash` 读文档前 1500 字自动判定 `doc_type`(faq/policy/risk/fund/other)并抽取 `effective_date`、`status`、`source_org` | clean_md、自动抽取元数据 |
| ④ 差异化切分 | clean_md、doc_type | 见 6.2 | chunks |
| ⑤ 元数据与实体(P1,MVP 未实现) | chunks | 注入元数据;LLM 提取文档级主题实体;写实体集合(MVP 元数据在 ④ 切分时直接注入,本节点默认跳过) | chunks + entities |
| ⑥ 向量化 | chunks | bge-m3 批量生成稠密和稀疏向量;嵌入文本带上下文前缀 | chunks + 向量 |
| ⑦ 入库 | chunks | 按 file_md5 删旧再写入;回写 chunk_id;更新 `documents.chunk_count` | 入库结果 |

### 6.2 差异化切分策略

| doc_type | 一级切分 | 识别规则 | 长度控制 |
|---|---|---|---|
| faq | 一问一答为一块 | 正则匹配 `问:/答:`、`Q:/A:`、`1. xxx?` 等格式 | 答案过长时按句切,每块都带上问题 |
| policy | 一条为一块,章作为父标题 | 正则匹配 `第[一二三四五六七八九十百零]+[章节条]` | 单条超长按款、项再切 |
| risk | 按段落 | 空行分段;同一小标题下短段合并 | 短段合并到 ≥ 最小长度 |
| 其他 | 按 Markdown 标题 | `#` 到 `######` | 长切短合 |

**通用参数**

| 参数 | 值 | 说明 |
|---|---|---|
| max_chunk_len | 800 字 | 超过则递归切分 |
| min_chunk_len | 200 字 | 低于则与同父标题的下一块合并 |
| overlap | 50 字 | 递归切分时的重叠 |
| 分隔符优先级 | `\n\n` → `\n` → `。!?;` → `,` → 空格 | |
| 上下文前缀 | `【文件名】【章节路径】` | 拼到嵌入文本前,解决切片脱离上下文后语义丢失 |

> 参数为初始值,用评测集调优。

### 6.3 元数据字段

| 字段 | 示例 | 来源 |
|---|---|---|
| doc_type | faq / policy / risk / fund / other | n3 自动判定(`qwen-flash`) |
| file_title | 个人养老金实施办法 | 文件名 |
| source_org | 人社部 / 证监会 / 某基金公司 | n3 自动抽取(`qwen-flash`) |
| publish_date | 2022-11-04 | MVP 未单独抽取,以 `effective_date` 代替 |
| effective_date | 2022-11-04 | n3 自动抽取(`qwen-flash`) |
| status | effective / expired | n3 自动抽取,可在资料管理中修改 |
| section_path | 第三章 > 第十二条 | 切分时生成 |
| part | 1、2、3 | 长切序号 |
| entity_names | ["个人养老金"] | 实体提取(P1,MVP 未落库) |
| source_url | https://... | 仅记录在 `资料/资料登记表.csv`,不入库 |

### 6.4 主题实体(P1 预留,MVP 未实现)

- **提取**:每个文档由 LLM 提取 1 到 5 个主题实体,类型为 fund / policy / product / org。
- **归一**:同一实体的简称、全称作为 aliases 合并,例如"个人养老金"和"个人养老金制度"。
- **实体集合**:单独一个 Milvus 集合,存实体名和向量,在线用于对齐用户说法。

### 6.5 向量化参数

| 参数 | 值 |
|---|---|
| 模型 | BAAI/bge-m3,本地 |
| 设备 | cuda:0,fp16 |
| max_length | 1024 token(切片 ≤ 800 字,足够) |
| batch_size | 16 |
| 稠密向量 | 1024 维,COSINE |
| 稀疏向量 | 词权重字典,IP |

## 7. 在线问答链路(逐节点规格)

**总流程(v1.3.1 精简重构版,8 节点文件)**:提问 → `n1` 理解与路由(改写+意图) → [`n2` 独立闲聊 | 拒答直跳 `n6` | 动态并发召回(`n3a` 混合检索常开 ∥ `n3b` HyDE 默认关 ∥ `n3c` 博查联网默认关) → `n4` 跨路 RRF + 重排断崖 + 置信度闸门 → `n5` 字符预算 + 流式生成 + 引用/图表/风险后处理] → `n6` 持久化落库

### 7.1 节点规格

| 节点 | 输入 | 处理 | 输出 / 路由 |
|---|---|---|---|
| ① 查询改写 | 原始问题、近 5 轮历史 | qwen-flash 消解指代、补全省略;无历史时跳过 | rewritten_query |
| ② 意图分类 | rewritten_query | 规则优先,再 LLM 判定,输出 JSON | fact → ③/④;chitchat → ②b;advice → 合规话术;out_of_scope → 库外拒答 |
| ②b 闲聊回复 | rewritten_query、近 3 轮历史 | 独立 LangGraph 节点,跳过检索,调用 `qwen-flash` 流式友好回应(严禁顺嘴给投资建议) | 流式输出 → ⑩ |
| ③ 实体确认(P1) | rewritten_query | `ENABLE_ENTITY_FILTER=true` 时启用:LLM 提取实体 → 实体集合对齐;MVP 默认跳过 | 唯一命中 → 过滤;多个相近 → 澄清;未命中或关闭 → 不加实体过滤 |
| ④ 混合检索 | query、过滤条件 | 先查 MongoDB 有效 `doc_id` 列表;稠密、稀疏各召回 top 30,RRF 融合;Milvus 用 `doc_id in [...]` 过滤失效版本,可选 doc_type | top 20 候选 |
| ⑤ 重排序与截断 | top 20 | `qwen3.7-text-rerank` 打分降序;断崖截断 | 3 到 8 个片段 |
| ⑥ 置信度判断 | rerank 分数 | top1 < 阈值则拒答 | 通过 → ⑦;否则 → 无依据话术 |
| ⑦ 组装 Prompt | 片段、历史、问题 | 片段编号 `[1]...[n]`,附文件名、章节、生效日期 | messages |
| ⑧ 流式生成 | messages | qwen-plus,temperature 0.1,SSE 推送 | answer |
| ⑨ 后校验与后处理 | answer、片段 | 基金/产品类追加风险提示(R7);整理引用列表;F12(P1)在流式结束后执行数字校验,仅在 `final` 事件附加告警,不做重生成 | final_answer、citations、warnings |
| ⑩ 持久化 | 全部中间结果 | 写 `chat_history` 和 `qa_logs` | - |

### 7.2 意图分类

| 意图 | 判定 | 示例 |
|---|---|---|
| fact | 金融知识、政策、流程、风险类问题 | "赎回费怎么算?" |
| advice | 要求推荐、预测涨跌、问买卖时机、保证收益 | "现在能抄底吗?""买哪只能赚钱?" |
| out_of_scope | 与金融无关的具体信息查询或任务(如天气、写代码、点餐) | "今天天气怎么样?""推荐个餐厅" |
| chitchat | 仅限问候、感谢、身份询问、日常寒暄(不含具体外部查询或金融建议) | "你好 / 谢谢 / 你是谁" → 路由至 `n2b_chitchat` 节点,`qwen-flash` 自然流式回复 |

**规则优先与混合句边界**:
- 命中"买哪只、推荐、能涨吗、抄底、稳赚、保本收益多少"等关键词,直接判为 `advice`(含混合句如"你好,顺便推荐只基金",规则优先拦截,不进闲聊)。
- `chitchat` 与 `out_of_scope` 边界:纯问候/致谢/情绪寒暄判 `chitchat`;要求查天气、写代码、百科问答等非金融具体任务判 `out_of_scope`。

**输出格式**:`{"intent": "fact", "doc_type_hint": ["policy"], "confidence": 0.92}`

### 7.3 检索参数

| 参数 | 值 |
|---|---|
| 稠密召回 | top 30,COSINE,HNSW ef = 64 |
| 稀疏召回 | top 30,IP |
| 融合 | RRF,k = 60 |
| 融合后保留 | top 20 |
| 默认过滤 | 先查 MongoDB `status == "effective"` 拿到 `doc_id` 列表,Milvus 用 `doc_id in [...]` 过滤 |
| 实体对齐阈值 | 相似度 ≥ 0.75 视为命中 |
| 澄清条件 | 命中实体 ≥ 2 且前两名分差 < 0.05 |

### 7.4 重排序与拒答参数

| 参数 | 值 | 说明 |
|---|---|---|
| reranker | `qwen3.7-text-rerank`(DashScope,输出归一化分数 `[0, 1]`) | 实测 `no_answer` 题 top1 最高 0.2812、有答案题最低 0.8746 |
| 保留下限 / 上限 | 3 / 8 | |
| 断崖截断 | 绝对分差 ≥ 0.15 或相对分差 ≥ 25%(上线前用 5~10 条真实题校准) | 在下限到上限之间找第一个断崖 |
| 拒答阈值 | top1 < 0.3(上线前用 no_answer 题实测分布校准) | |

### 7.5 SSE 事件

**SSE 鉴权与事件契约**:
- 前端统一用 `fetch` + `ReadableStream` 读取 SSE(不走浏览器原生 `EventSource`),所有受保护流式接口均通过 `Authorization: Bearer <token>` 传递 JWT。
- `chitchat` 分支仅推送 `progress` → `delta` → `final`(不发 `citations`,且 `is_refused = false`)。

| 事件 | 内容 | 时机 |
|---|---|---|
| progress | 当前节点名,如"正在检索" | 每个节点开始时 |
| clarify | 候选实体列表 | 需要澄清时 |
| delta | 增量文本 | 生成中 |
| citations | `[{n, file_title, section_path, effective_date, snippet}]` | 生成结束 |
| final | 完整答案、耗时、是否拒答 | 结束 |
| error | 错误码和提示 | 异常 |

## 8. 数据模型(Milvus / MongoDB / MinIO / MySQL)

### 8.1 Milvus

**集合 `fin_chunks`**

| 字段 | 类型 | 说明 |
|---|---|---|
| chunk_id | INT64,主键,自增 | |
| content | VARCHAR(65535) | 切片原文 |
| embed_text | VARCHAR(65535) | 带上下文前缀的嵌入文本 |
| dense_vector | FLOAT_VECTOR(1024) | HNSW(M=16,efConstruction=200),COSINE |
| sparse_vector | SPARSE_FLOAT_VECTOR | SPARSE_INVERTED_INDEX,IP |
| doc_id | VARCHAR(64) | 对应 `documents` |
| file_md5 | VARCHAR(32) | 幂等删除用 |
| file_title | VARCHAR(256) | |
| doc_type | VARCHAR(32) | 标量过滤 |
| section_path | VARCHAR(512) | |
| part | INT16 | |
| status | VARCHAR(16) | 标量过滤 |
| effective_date | VARCHAR(10) | |
| source_org | VARCHAR(128) | |
| entity_names | ARRAY<VARCHAR> | 标量过滤(P1 预留,MVP 未建该字段) |

**集合 `fin_entities`(P1 预留,MVP 未建)**

| 字段 | 类型 |
|---|---|
| entity_id | INT64,主键 |
| entity_name | VARCHAR(256) |
| entity_type | VARCHAR(32) |
| aliases | ARRAY<VARCHAR> |
| doc_ids | ARRAY<VARCHAR> |
| dense_vector / sparse_vector | 同上 |

### 8.2 MongoDB(库名 `finance_kb`)

| 集合 | 主要字段 | 用途 |
|---|---|---|
| documents | doc_id、file_title、file_md5、doc_type、元数据、minio_key、chunk_count、import_status、created_at | 资料登记和管理 |
| import_tasks | task_id、doc_id、当前节点、进度、错误信息、耗时 | 导入进度 |
| chat_history | session_id、user_id、role、content、rewritten_query、intent、citations、created_at | 多轮对话(按 `user_id` 强隔离) |
| qa_logs | trace_id、session_id、user_id、query、rewritten_query、intent、召回片段及分数、rerank 分数、是否拒答、答案、各节点耗时 | 追溯、评测复盘 |

### 8.3 MinIO(桶 `finance-kb`)

| 路径 | 内容 |
|---|---|
| `raw/{file_md5}.{ext}` | 原始文件(上传时尚未分类,故路径不含 `doc_type`) |
| `md/{file_md5}.md` | 解析后的 Markdown |
| `images/{file_md5}/{img_name}` | 文档有效图表原图(由 `n2b` 上传,通过 `/api/images/{file_md5}/{img_name}` 代理访问) |

### 8.4 MySQL(库名 `finance_kb`,表 `users`)

| 字段 | 类型 | 说明 |
|---|---|---|
| id | BIGINT AUTO_INCREMENT PRIMARY KEY | 用户主键 |
| username | VARCHAR(64) UNIQUE NOT NULL | 登录用户名 |
| password_hash | VARCHAR(256) NOT NULL | 加盐哈希密码 |
| role | ENUM('user','admin') DEFAULT 'user' | 角色(`user` 仅问答,`admin` 可导入+问答) |
| created_at | DATETIME DEFAULT CURRENT_TIMESTAMP | 注册时间 |

- **认证安全规则**:密码采用 Python 标准库 `PBKDF2-SHA256` 加随机盐哈希(长度 ≥ 6 位);注册接口强制写死 `role = "user"`,忽略请求体中的任何 `role` 字段防止提权;用户名重复返回 `409`;登录失败或 Token 过期返回 `401`;首次启动时若 `ADMIN_INIT_USER`/`ADMIN_INIT_PASSWORD` 已配置且不存在该用户,自动初始化管理员账号。

## 9. 接口设计

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| POST | `/api/auth/register` | 公开 | 用户注册(强制 `role="user"`),重名 `409`,成功返回 JWT |
| POST | `/api/auth/login` | 公开 | 校验 MySQL 密码哈希,失败 `401`,成功返回 JWT 与 `role` |
| GET | `/api/auth/me` | `user / admin` | 解析 JWT 返回当前用户信息与角色 |
| POST | `/api/import/upload` | `admin` | 上传单个文件(非 admin 返回 `403`),返回 `task_id`;前端多选时按队列逐个串行调用 |
| GET | `/api/import/progress/{task_id}` | `admin` | `fetch` 流式 SSE 推送导入进度(带 Bearer Token) |
| GET | `/api/documents` | `admin` | 资料列表,支持按 `doc_type`、`status` 筛选;读时实时核对 Milvus 切片数,返回 `milvus_chunk_count`、`vector_synced`,已导入完成但向量缺失(0 切片)的生效资料自动置为 `expired` |
| PATCH | `/api/documents/{doc_id}/status` | `admin` | 修改 MongoDB `documents.status`(下线 = expired),检索实时生效;恢复上线时若 Milvus 无切片返回 `400` |
| DELETE | `/api/documents/{doc_id}` | `admin` | 彻底删除:按 Milvus 切片 → MongoDB 台账 → MinIO(原文件、MD 与 `images/{md5}/` 图表目录)顺序联动清理,资料不存在返回 `404` |
| GET | `/api/images/{file_md5}/{img_name}` | 公开 | 代理读取 MinIO 中的文档图表原图(强校验 md5 与文件名防路径穿越),供前端引用卡片渲染 |
| POST | `/api/chat/stream` | `user / admin` | 请求体 `{session_id, query}`,`fetch` 流式 SSE 返回答案 |
| GET | `/api/chat/history/{session_id}` | `user / admin` | 查询会话历史(强制校验 `user_id` 归属,越权返回 `403`) |
| DELETE | `/api/chat/history/{session_id}` | `user / admin` | 清空会话(强制校验 `user_id` 归属,越权返回 `403`) |
| GET | `/api/health` | 公开 | 检查 Milvus、MongoDB、MinIO、MySQL、bge-m3 状态,返回 `{status, milvus, mongodb, minio, mysql, bge_m3}`(只返回状态词,不泄露地址与账号) |

共 **13** 个接口。

## 10. Prompt 设计要点

| Prompt | 要点 |
|---|---|
| 查询改写 | 只补全指代和省略,不改变原意;无需改写时原样返回;输出 JSON |
| 意图分类 | 给出四类定义和正反例各 3 条;输出 JSON;不确定时倾向 fact |
| 实体提取 | 只提取明确出现的实体,不臆造;给出类型 |
| 闲聊回复(`n2b_chitchat`) | ① 仅做礼貌友好寒暄,控制在 2~3 句;② 严禁给出任何投资建议、收益预测或编造金融数字;③ 若用户顺带问金融问题,引导其直接提出具体金融问题以触发知识库检索 |
| 答案生成 | ① 只能依据【参考资料】回答;② 每个结论后标注 `[n]`;③ 数字、日期、比例照抄原文;④ 资料不足就说明不足,不补充外部知识;⑤ 不给投资建议;⑥ 政策类注明生效日期;⑦ 先给结论再分点说明 |

## 11. 评测方案

### 11.1 评测集

| 字段 | 说明 |
|---|---|
| id | 编号 |
| question | 问题 |
| type | fact / policy / risk / compare / multi_turn / advice / out_of_scope / no_answer / chitchat |
| gold_doc | 应命中的文件名 |
| gold_section | 应命中的章节或条款 |
| key_points | 答案要点列表 |
| should_refuse | 是否应拒答 |

规模:MVP ≥ 28 条,覆盖全部 9 类(含 3~5 条 `chitchat` 及“你好,顺便推荐只基金”混合句,验证不检索、无引用、混合句仍拦截);迭代期扩到 100 条。

### 11.2 指标

| 指标 | 计算方式 |
|---|---|
| Recall@5 | 前 5 个片段中包含 gold 切片的问题占比 |
| MRR | gold 切片排名倒数的平均值 |
| 要点覆盖率 | 答案覆盖 key_points 的比例(LLM 判分 + 人工抽查) |
| 引用正确率 | 引用 `[n]` 对应片段确实支持该结论的比例 |
| 忠实度 | 答案中无片段依据的陈述占比(越低越好) |
| 拒答准确率 | 应拒答题被拒、不应拒答题未被拒 |
| 延迟 | 首字延迟、总耗时的 P50 / P95 |

### 11.3 消融实验(面试核心数据)

| 实验 | 配置 | 验证什么 |
|---|---|---|
| E1 基线 | 仅稠密检索,固定长度切分 | 基准 |
| E2 | + 差异化切分 | 切分策略的收益 |
| E3 | + 稀疏向量(混合检索) | 稀疏对条款编号、专有名词的收益 |
| E4 | + 重排序 | 精排收益 |
| E5 | + 实体过滤 + 时效过滤 | 过滤收益,过期政策误召回率 |
| E6 | + 拒答阈值 | 拒答准确率与误拒率的平衡 |

每个节点设开关(配置项),评测脚本按实验组切换配置跑同一评测集,输出对比表。

**实际执行的实验组(v1.3.1 回填)**:E1(纯稠密基线)、E3(+ 稀疏混合检索)、E4(+ 重排 + 阈值拒答,即完整版)、E5_no_status(完整版但关闭时效过滤,作对照)。E2(差异化切分)与 E6(拒答阈值扫描)MVP 未单独跑对照:差异化切分为导入期决策、所有组共用,拒答阈值以 `no_answer` 与有答案题的 top1 分布校准代替(0.2812 vs 0.8746,阈值 0.3)。

### 11.4 RAGAS 补充评测

- 目的:用行业标准指标补充自建评测,二者互补、不互相替代。
- 范围:E4 完整版,评测集中有库内答案的 19 道题(fact / policy / risk / compare / multi_turn);拒答题与闲聊题不参与。
- 输入字段(经典命名):`question`、`answer`(`final_answer`)、`contexts`(重排后切片正文)、`ground_truth`(`key_points` 拼接)。
- 五项指标:`faithfulness`(忠实度,检测幻觉)、`answer_relevancy`(答案相关性)、`answer_correctness`(答案正确性,对照 `ground_truth` 的事实 F1 + 语义相似度)、`context_precision`(上下文精确度)、`context_recall`(上下文召回率)。
- 判分:Judge LLM 用 `qwen-flash`,Embeddings 复用本地 `bge-m3`(零额外费用),评测全程 `persist=False` 不写库。脚本 `code/scripts/run_ragas.py`,报告 `03-评测/ragas_report.md`。

## 12. 异常处理与降级

| 异常 | 处理 |
|---|---|
| PDF 解析失败 | 重试 1 次;仍失败则导入任务标记失败,前端提示 |
| LLM 调用超时 | 超时 30 秒,重试 2 次,指数退避 |
| 查询改写、意图分类失败 | 降级:用原问题,意图视为 fact |
| 闲聊 LLM 失败 | 降级:返回固定友好问候语("您好!我是金融知识库助手,可以帮您查询基金、政策与风险揭示问题。") |
| 实体确认失败 | 降级:不加实体过滤,全库检索 |
| reranker 失败 | 降级:按 RRF 顺序取前 5 |
| Milvus 不可用 | 返回 error 事件:"服务繁忙,请稍后再试" |
| MySQL 不可用 | 登录/注册接口返回 HTTP `503 Service Unavailable` |
| JWT 无效或过期 | 受保护接口返回 HTTP `401 Unauthorized`,前端引导回 `login.html` |
| MongoDB 写失败 | 不影响回答,记录错误日志 |
| 生成中断 | 推送 error 事件,已生成部分保留 |

## 13. 非功能需求

| 项 | 指标 |
|---|---|
| 首字延迟 | 目标 ≤ 3 秒(不作为验收阻塞项) |
| 导入速度 | 10 页文本型 PDF ≤ 2 分钟 |
| 可追溯 | 每次问答写 `qa_logs`,含召回片段和分数 |
| 安全 | 密钥与服务地址只放 `.env`(不进 git);用户密码 `PBKDF2-SHA256` 加盐哈希;JWT 强制过期(`JWT_EXPIRE_HOURS=24`);会话历史强制校验 `user_id` 防越权(`403`) |
| 可配置 | 第 14 节参数全部走配置,不硬编码 |
| 可复现 | README 写明环境、配置、启动、导入、评测步骤 |

## 14. 配置参数清单

| 类别 | 参数 | 默认值 |
|---|---|---|
| 模型 | LLM_MODEL / LLM_FAST_MODEL / VLM_MODEL / RERANK_MODEL | qwen-plus / qwen-flash / qwen3-vl-plus / qwen3.7-text-rerank |
| 模型 | LLM_TEMPERATURE | 0.1 |
| 嵌入 | BGE_M3_PATH / BGE_DEVICE / BGE_FP16 / EMBED_BATCH | 本地路径 / cuda:0 / true / 16 |
| 切分 | MAX_CHUNK_LEN / MIN_CHUNK_LEN / CHUNK_OVERLAP | 800 / 200 / 50 |
| 检索 | DENSE_TOPK / SPARSE_TOPK / RRF_K / FUSION_TOPK | 30 / 30 / 60 / 20 |
| 实体 | ENTITY_MATCH_THRESHOLD | 0.75 |
| 重排 | RERANK_MIN_KEEP / RERANK_MAX_KEEP / CLIFF_ABS / CLIFF_REL | 3 / 8 / 0.15 / 0.25 |
| 拒答 | REFUSE_THRESHOLD | 0.3 |
| 会话 | HISTORY_ROUNDS / CHITCHAT_HISTORY_ROUNDS / MAX_CONTEXT_CHARS | 5 / 3 / 8000 |
| 认证 | JWT_SECRET / JWT_EXPIRE_HOURS / ADMIN_INIT_USER / ADMIN_INIT_PASSWORD | 见 `.env` / 24h |
| 开关 | ENABLE_SPARSE / ENABLE_RERANK / ENABLE_STATUS_FILTER / ENABLE_IMAGE_CAPTION | 全部 true |
| 开关(扩展/P1) | ENABLE_HYDE / ENABLE_WEB_SEARCH / ENABLE_ENTITY_FILTER / ENABLE_ANSWER_CHECK | 默认全部 false(联网配 `BOCHA_API_KEY`) |
| 存储 | MILVUS_URL / MONGO_URL / MINIO_ENDPOINT / MYSQL_* | 见 `.env` |

## 15. 验收标准(MVP)

| 指标 | 目标 |
|---|---|
| 评测集规模 | ≥ 28 条,覆盖 9 类问题(含 `chitchat` 及混合句) |
| Recall@5 | ≥ 80% |
| 引用正确率 | ≥ 85% |
| 拒答准确率 | advice 和 out_of_scope 类 100%;no_answer 类 ≥ 80% |
| 闲聊路由验收 | 纯 `chitchat` 不触发检索、无 `citations`、`is_refused=false`;混合句(“你好,顺便推荐只基金”)仍由规则判 `advice` 拦截 |
| 消融对比 | 至少完成 E1、E3、E4 三组 |
| 全链路演示 | 登录注册与角色分流 → 导入 → 提问(含闲聊/多轮/带引用流式/拒答),全部走通 |

> 以上为目标值,最终以实测为准,不虚报。

### 15.1 MVP 实测验收结果(完整版 E4,32 题 9 类评测集)

| 指标 | 目标 | 实测 | 结论 |
|---|---|---|---|
| 评测集规模 | ≥ 28 条,9 类 | 32 条,9 类 | 达成 |
| Recall@5 | ≥ 80% | 100%(MRR 0.947) | 达成(本评测集 Top-5 召回已饱和,区分度有限) |
| 引用正确率 | ≥ 85% | 92.1% | 达成 |
| 拒答准确率 | advice / out_of_scope 100%;no_answer ≥ 80% | 三类均 100%,事实误拒率 0% | 达成 |
| 闲聊路由 | 不检索、无 citations;混合句仍拦截 | 100% | 达成 |
| 消融对比 | 至少 E1、E3、E4 | E1 / E3 / E4 / E5_no_status 四组 | 达成 |
| 全链路演示 | 登录分流 → 导入 → 提问全部走通 | 已走通(FastAPI 真实联调通过,含登录分流、批量导入、台账对账与彻底删除) | 达成 |
| 首字延迟(不阻塞验收) | P50 / P95 目标 ≤ 3 秒 | P50 2213 ms,P95 4157 ms | P95 未达,瓶颈为 `n2` 意图分类与 `n5` 重排 |
| 资料自动分类(附加) | — | `doc_type` 15/15,`status` 15/15 | 127 个切片入库(含多模态图表摘要) |
| RAGAS 五维(附加,19 题) | — | faithfulness 0.7126 / answer_relevancy 0.7938 / answer_correctness 0.6916 / context_precision 0.8333 / context_recall 0.8947 | 剔除误拒答的 Q12 后依次为 0.7522 / 0.8379 / 0.7077 / 0.8796 / 0.9444 |

> 说明:评测集规模有限、判分为单一 LLM,存在波动;RAGAS 中 Q12(“定投能否保证盈利”)被意图路由为 advice 而拒答,导致其 5 项指标接近 0,已计入 L10 后续迭代。

## 16. 数据需求

- 共 15 份公开金融资料（5 份官网真实 PDF + 5 份 DOCX + 5 份 TXT），**全部扁平混放在 `资料/raw/`，不做目录分类、不给模型便捷前缀**
- 由导入链路的 `qwen-flash` 自动判定 `doc_type` 并抽取 `effective_date`、`status`、`source_org`
- 有意混入 1 份已失效旧版政策（2022 个人养老金 36 城试点通知），验证自动识别与 R4 时效过滤
- `资料/资料登记表.csv` 仅作评测真值对照表，用于统计**文档自动分类准确率**

## 17. 里程碑

| 阶段 | 产出 | 时间 |
|---|---|---|
| 1 需求和 PRD | 本文档、全景图 | 第 1 天上午 |
| 2 概要设计 | 架构图、模块设计、接口细化 | 第 1 天上午 |
| 3 资料收集 | 15 份扁平混放资料（5 真实 PDF + 5 DOCX + 5 TXT）+ 真值对照表 | 第 1 天中午 |
| 4 导入链路 | 资料全部入库 | 第 1 天下午 |
| 5 问答链路 | 全链路走通 | 第 2 天上午 |
| 6 评测 | 评测集、消融对比表 | 第 2 天下午 |
| 7 面试包装 | 后置 | - |

## 18. 风险

| 风险 | 影响 | 对策 |
|---|---|---|
| 工期过紧 | 做不完 | P1 功能(F12、F13)可砍;消融至少保 3 组 |
| 业务知识不足 | 评测集、规则不准 | 资料和评测集由产品侧起草,负责人审核 |
| 虚拟机服务不可用 | 全部阻塞 | 概要设计阶段先做连通性检查 |
| 6GB 显存 | 模型争用 | 只本地跑 bge-m3,其余走 API |
| PDF 解析质量 | 切分错乱 | 资料优先选文本型,PDF 作补充 |
| 拒答阈值难定 | 误拒或漏拒 | 用 no_answer 题做阈值扫描,选平衡点 |

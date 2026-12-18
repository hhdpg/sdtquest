# 顺店通钉钉 RAG 问答机器人 — 面试技术问答全解

> 项目代号：sdtQuest（`dingtalk-qa-bot`）
> 适用场景：后端 / AI 应用 / RAG 工程岗位面试。读者即使没接触过本项目、对 RAG 不熟，也能按本文建立完整认知并回答面试官追问。
> 口径说明：本文以**当前代码**为准（`src/`、`config/`、`data/`、`tests/`），部分历史文档（README/旧设计文档）有滞后，文中已标出避坑点。关键数字为 2026-12-17 实测/统计口径，面试时建议按「量级 + 口径」表述，不要硬背到个位。

---

## 0. 先记住三句话：项目是什么、解决什么问题、技术亮点

**一句话定位**：在钉钉群里回答「顺店通」业务系统的操作与接口问题的 RAG 智能问答机器人，服务对象是不懂技术细节的业务人员，知识以人工维护的 YAML「知识卡」为唯一真相源。

**问题背景**（招聘方最关心的 Why）：
- 顺店通业务页面多（约 170 个可见菜单路由）、规则散落在操作手册/FAQ/前后端代码/配置表里；
- 业务人员遇到「怎么下单」「报错了怎么办」「这个字段在哪看」只能问人，重复问题比例极高（日志实测重复提问约占 95%，同一句「库存查询怎么看」一天连问 5 次）；
- 通用大模型不知道公司内部系统，直接答会编造按钮和菜单，且公司内部问题不能随便发给公网模型。

**技术亮点**（能主动抛出来的 5 个点）：
1. **知识卡 + 多视角索引**：一张卡=一个用户意图，拆成 qa / summary / detail 三种视图向量（当前 251 张卡 → 897 个向量），而不是粗暴切文档 chunk。
2. **混合检索 + 统一排序**：Dense（bge-m3 / Chroma）+ 内存 BM25 稀疏检索 + RRF 融合 + 九条防误召回规则 + ONNX cross-encoder 精排，最后收敛成一个加权归一化打分函数。
3. **可治理的蓝绿索引**：每次重建写新的版本化集合（`knowledge_base__v<时间戳>`），通过原子指针文件 `data/active_kb.json` 热切换，旧集合保留可秒级回滚。
4. **双模型 / 场景预设**：对话模型（GLM 免费模型 / 本地 Ollama）与 Embedding 模型解耦，预设「省心/高质/兜底」一键切；429 限流自动降级链；LLM 挂了降级返回卡片原文。
5. **可度量的质量闭环**：分阶段检索 trace 落库、接地校验（抓编造字段/数字/路径）、未命中分型（refusal/low_relevance/gap/clarify）、回放评测门禁、用户反馈回流评测集。

---

## 1. 30 秒 / 2 分钟自我介绍模板

**30 秒版**：
> 我做了一个部署在钉钉群里的业务智能问答机器人，基于 RAG 技术。知识不是直接切文档，而是我按「用户意图」整理成 250 多张 YAML 知识卡，每张卡再生成问答、摘要、正文块多路向量。检索侧用 bge-m3 向量 + 自研内存 BM25 + ONNX cross-encoder 精排，再用一套外置配置的规则做业务域隔离，最后交给 GLM 或本地 Ollama 生成。工程上做了异步消息队列、蓝绿索引热切换、可观测指标和离线评测门禁，目前全站 170 个菜单路由 100% 有知识覆盖，真实评测集 Top-1 约 87%。

**2 分钟版**（在 30 秒基础上补 4 段）：
1. **用户入口**：钉钉 Stream 回调收到消息立刻 ack，入有界队列由 4 个 worker 按「群+人」串行处理，避免 LLM 慢导致钉钉重投；支持互动卡片流式刷新、👍/👎 反馈、截图识别。
2. **检索**：追问先改写；向量召回按 card_id 聚合（一卡多视图取最高分）；字面通道把全库 `$contains` 扫表换成了进程内 BM25 倒排；两路 RRF 融合后进入统一排序：`总分的权重 = rule 0.1 + dense 0.05 + CE 0.6 + RRF 0.02`，其中 CE（cross-encoder）直接看「问题-文档」对，是主信号。
3. **生成与兜底**：上下文按「主要依据 / 补充资料 / 关联信息」分层喂给模型；模型回答后做拒答判定和接地校验；模型超时或挂了就降级直接返回卡片原文。
4. **运营与质量**：运营面板内置在 `/ops`，能看问答明细和检索链路；每次重建索引建新集合、切指针；评测有 251 卡×3 条口语问法的召回测试（753 条）、真实用户问法集（29 条）、黄金要点集（145 条），改参数按「一次一个变量」做 A/B 回归。

---

## 2. 核心数字速查表（回答时按口径说，不要死背）

| 项目 | 当前值（2026-12-17） | 说明 |
|---|---|---|
| 知识卡 | 251 张 YAML（`data/cards/**/*.yaml`） | 业务快速增长，以 `find data/cards -name '*.yaml' \| wc -l` 为准 |
| 卡型分布 | task 129 / rule 61 / trouble 31 / glossary 18 / flow 10 / faq 2 | 按用户意图分型，不是按页面 |
| 向量视图 | 897 个（qa 251 / summary 251 / detail 395） | 一卡多视图：`build_views()` 生成 |
| 活跃集合 | `knowledge_base__v20261216_204418` | 指针文件 `data/active_kb.json` |
| 菜单路由覆盖 | 170 / 170 = 100% | `scripts/route_coverage.py`；覆盖率≠问答正确率 |
| 全量卡片口语召回 | 585 / 753 = 77.7%（基线 518/744 = 69.6%） | 每卡 3 条 GLM 生成口语问法；Top-1 命中 |
| 真实问法集 | 23 条可答 + 6 条不可答（共 29） | `scripts/real_cases.py`；原 19 可答、4 部分相关、5 不可答 |
| 真实集指标 | Top-1 20/23 = 87%；Recall@3 91%；Recall@5 96%；MRR 0.902 | `eval_real.py --provider local` 实测 |
| 真实集延迟 | 检索 p50 2.36s / p95 2.42s | CPU 上 ONNX 精排 + 大窗口后的代价（优化前 p50≈1.38s） |
| 不可答误确认 | 0/6；澄清拦截 5/6 | 误确认越低越好 |
| 单测 | 1043 passed | 当前 `uv run pytest tests/ -q` |
| 精排配置 | `RERANKER_MODE=on`，`RERANKER_BACKEND=onnx`，`TOP_N=18`，`max_length=192`，`doc_max_chars=1000`，超时 3000ms | 本地 `bge-reranker-v2-m3` ONNX 量化版 |

---

## 3. 一条问题走完全程（先建立鸟瞰图）

```
钉钉群 @机器人
   │  Stream 回调（守护线程）→ 立刻 ack，入 asyncio.Queue(maxsize=500)
   │  4 个 worker，按「群+发送人」加 asyncio.Lock 串行；去重、限流(3s/人)
   ▼
BotHandler.on_message
   │  提取问题文本（去掉 @）；如有图 → VisionService 转文字描述（sha1 缓存）
   ▼
QAService.ask
   │  ① 取会话历史（Redis 或内存，按「群+人」隔离，存 10 轮/送 4 轮）
   │  ② 规则分类器 → 问题类型（影响阈值/top_k/温度，不调 LLM）
   │  ③ 答案缓存：规范化问题 + provider + 集合版本 + 分类 作 key（无图无历史才缓存）
   │  ④ 问候/致谢短路；指代不明（「这是什么报错」但没截图）→ 澄清
   │  ⑤ 追问改写（目前只对 GLM 开启，失败退回原问题）
   ▼
RAGPipeline → HybridRetriever（总超时 90s）
   │  Dense：embedding → Chroma 取 view_fetch=max(top_k*8,80) 个视图 → 按 card_id 聚合取最高分
   │  Sparse：进程内 BM25（以卡为文档、字段加权倒排）→ top_k*2
   │  RRF 融合 dense+sparse → 候选池 pool_size=max(top_k*6,30)
   │  统一排序：九条规则分(0.10) + dense(0.05) + CE 精排(0.60) + RRF(0.02) 归一加权
   │    CE：取前 18 候选，文档=title+body+anchors+detail 剩余预算，cross-encoder 打 0~1 分
   │  回填：候选只是视图文本，用 card_id 回全库原始卡重组；过滤过期卡；related 一跳扩展
   │  ContextAssembler：分层标注【主要依据/补充资料/关联信息】，GLM 单卡≤3000/总≤12000 字
   ▼
LLM 生成（GLM 或 Ollama；流式；可降级）
   │  失败/超时：已有检索结果 → 直接返回卡片原文（降级答案）；否则超时提示
   ▼
后处理与判定
   │  清洗  thinking；拒答判定（[[NOKB]] 标记 + 话术兜底）→ no_match_reason 分型
   │  接地校验：答案中的字段名/带单位数字/引号 UI 名/菜单路径回链到知识上下文
   │  低相关判定；不通过 → NO_MATCH + 「你是不是想问」近似卡标题
   ▼
落库（SQLite 异步 + MySQL 后台队列/Outbox）→ 卡片/文本回复（附来源链接、未命中 @ 当日值班人）
```
---

## 4. RAG 基础速成（面试前 10 分钟读一遍，不懂这块也能答）

### 4.1 RAG 是什么，为什么不用微调

- **RAG（Retrieval-Augmented Generation，检索增强生成）**：先把用户问题拿去「查资料」（检索），再把查到的资料塞进提示词（Prompt）让大模型基于资料回答。特点是**知识在外部、可随时增删改**、可溯源、不改变模型本身。
- **微调（Fine-tuning）**：改模型权重，让模型「记住」风格或知识。缺点：知识更新要重训、贵、难以引用出处、易幻觉。
- **本项目为什么选 RAG**：业务规则天天变（菜单、字段、配置表），需要按天补卡；还要能回答「资料中没有提到」并附来源链接；成本和维护门槛更适合 RAG——所以「知识放外部、模型只做阅读理解」。

### 4.2 Embedding（向量化）

把一段文本变成一串数字（如 1024 个浮点数）。语义相近的句子，向量方向也相近。比较方式用**余弦相似度**（0~1，越大越相关）。本项目用本地 `bge-m3`（Ollama），备选远程智谱 `embedding-3`。
- 面试高频追问：**为什么换了 embedding 模型必须重建索引？** 因为不同模型的向量维度、语义空间都不一样，旧向量不能直接拿来和新的查询向量比。
- **为什么查询可以加 instruction prefix，而文档通常不加？** bge 系列模型建议给 query 加短前缀提升指令式检索效果；本项目 `EmbeddingService(add_query_prefix=True)` 只对 local bge-m3 生效，GLM 的 embedding-3 不加。

### 4.3 向量库与 HNSW

- **ChromaDB** 是嵌入式向量数据库，数据落盘（`data/chroma_db`），支持 metadata 过滤。底层近似最近邻索引常见是 **HNSW**（多层图，查询复杂度近似对数）。
- 本项目把「向量集合」当版本化资源：每次构建写一个新集合，指针文件决定当前用哪个（见第 7 章蓝绿索引）。

### 4.4 BM25（稀疏/字面检索）

- **为什么不能只靠向量？** 用户会直接粘贴报错原文、型号、字段名（如「IN59」「蓝牙打印机」），这类**精确字符串**用字面匹配更稳；向量擅长「换一种说法」。两者互补就是**混合检索（Hybrid Search）**。
- **BM25 公式直觉**：一个词越少见（IDF 高）越值钱；一个词在一篇文档出现次数越多越相关但有饱和上限（k1）；文档越长要归一（b）。本项目自研内存版（`src/rag/bm25.py`）：以「卡」作为一篇文档，按字段权重（title/one_liner ×3，anchors/问法/报错 ×2，body/detail ×1）构建倒排表。

### 4.5 RRF（Reciprocal Rank Fusion，倒数排名融合）

把两路（向量、BM25）各自的排名合成一个分数：`score = Σ 1/(k + rank)`，k 常用 60。优点：不需要两路分数同量纲，只看名次；缺点：丢失「分数差」信息（所以本项目又在统一排序里把 dense 分作为独立特征使用）。

### 4.6 Rerank（重排 / cross-encoder）

- **双塔（bi-encoder）**：query 和 doc 分别编码再算点积，快，可离线建索引。
- **Cross-encoder**：把「问题+文档」拼在一起过 Transformer 输出相关性分，准但慢，只能对少量候选做。常用模型 `bge-reranker-v2-m3`。本项目用 **ONNX Runtime** 在 CPU 上跑量化版，省掉 PyTorch 大依赖。
- **A/B 对比要看的指标**：Top-1 命中率、MRR、延迟 p50/p95、误确认率。

### 4.7 Chunk（切块）

长文档要切块才能向量化；常见做法固定长度滑窗 + overlap。本项目不同：主知识是人工卡片（一卡一事），**detail 长文本按 Markdown 标题切块（500 字、重叠 80）**，并且同时维护 qa/summary/detail 三视角。

### 4.8 幻觉与防幻觉三板斧

1. **提示词约束**：只用资料里的按钮/路径/数字，资料没写就说「未提到」，不要拒答整题。
2. **结构化拒答标记**：让模型答不上时输出 `[[NOKB]]`，程序识别后按未命中处理。
3. **接地校验（Grounding）**：程序抽取答案中的关键实体（字段名/数字/菜单路径）回查有没有出现在喂给模型的资料里，找不到就追加警示标注并记 trace。

### 4.9 常用评测指标 & 术语

- **Top-1 命中率**：正确的卡排第一的比例；**Recall@k**：正确的卡在前 k 里；**MRR**：首名倒数的平均（第 1 名 1，第 2 名 0.5…）。
- **误确认**：本来就无法回答的问题被系统当作「已确认相关」硬答——对问答系统比漏答更危险。
- **静态评测集** vs **真实用户集**：前者可能「自证循环」，后者才是真实体验。本项目同时维护两套。

---

## 5. 架构与业务链路题（面试开场高频）

### Q1：请介绍下你这个项目的整体架构？用了哪些技术？为什么这样选？

**答（分层讲）**：
- **接入层**：`dingtalk-stream` 订阅钉钉群 @ 消息与互动卡片回调，SDK 传输线程里收到消息立即 ack 并入队列；业务处理在 FastAPI（uvicorn）同一进程的 asyncio 事件循环里完成；HTTP 侧提供 `/api/chat` 调试接口、`/health`、`/metrics` 以及内置运营面板 `/ops`。
- **应用层**：`src/services/qa_service.py` 编排问答（会话→分类→缓存→澄清→检索→生成→判定→落库）；`src/bot/` 负责钉钉消息/卡片/session；`src/rag/` 是检索管道；`src/llm/` 封装两个模型供应商；`src/api/` 是路由。
- **存储与依赖**：ChromaDB（向量）+ YAML 文件即知识真相源；SQLite 存问答日志（运维分析，写入用 `asyncio.to_thread` 避免阻塞事件循环）；MySQL `qa_bot_record` 作为多服务共享复核数据（异步写 + 本地 outbox 兜底）；Redis 可选承载会话/去重/限流/截图缓存（失败自动降级内存）；Prometheus 指标自研注册表导出 `/metrics`。
- **模型**：对话可切 GLM 免费模型（`glm-4-flash-250414`）或本地 Ollama（`qwen3.5:9b`）；embedding 可切本地 `bge-m3` 或 GLM `embedding-3`，两者解耦；视觉 `glm-4v-flash` 或本地多模态；精排本地 ONNX `bge-reranker-v2-m3`。
- **为什么这样选**：全链路 Python 方便快速迭代；FastAPI 异步+同进程跑队列，避免运维多组件；Chroma 本地嵌入式零外部依赖；不引入 torch/sentence-transformers，用 onnxruntime 减少镜像和内存；GLM 免费模型降本，本地 Ollama 作无外网兜底；配置（阈值/权重/规则词表）外置 YAML + `.env`，业务可调。

### Q2：从用户 @ 机器人到收到答案，中间发生了什么？（背这条链路）
1. 钉钉 Stream 回调 → `callback.process` 只做轻量解析并入 `asyncio.Queue`，立刻返回 ack（防钉钉超时重投）。
2. 4 个后台 worker 消费队列，对同一个「群+人」加锁串行，保证同一用户追问答不并发乱序。
3. `BotHandler.on_message`：取文本、去重（messageId）、限流（同人 3 秒）、若有截图下载并走视觉模型转文字（图片 sha1 缓存）。
4. `QAService.ask`：
   - 取会话历史（key=群+人，默认 Redis 不可用则内存，存 10 轮 / 取 4 轮进 Prompt）；
   - 规则分类器分类（操作指南/流程咨询/异常排查/通用）——影响检索阈值、top_k、温度；
   - 查答案缓存（规范化问题+provider+当前集合版本+分类）；
   - 问候/致谢短路；指代不明且无截图 → 澄清；
   - 有历史时用 LLM 生成追问改写（失败回退原问题）；有截图把截图文字并入查询；
   - 调 `RAGPipeline.query` → `HybridRetriever.retrieve`（详见 Q3）；
   - 组装 Prompt（主依据/补充/关联，带预算截断）→ 流式或非流式调用 LLM；
   - 后处理（清 思考标签/编号）、拒答判定、接地校验、低相关判定，写入 `status`、`no_match_reason`、`confidence`、`retrieval_trace`；
   - 异步落库；回复到群（互动卡片流式刷新，附来源链接；未命中 @ 当日值班人，并推荐相似卡标题）。
5. 回答完成后才把本轮用户+助手消息写进 session，避免改写器读历史时把当前问题重复带进去。

### Q3：检索这块具体怎么做的？一条查询怎么从 251 张卡里找到答案？
- **查询改写**：多轮追问（「它怎么配」）先用 LLM 改写成独立问题；目前只在 GLM 下启用，带安全校验（超长压缩、bigram 相似度、数字/标识符保留检查），失败回退原文。
- **Dense 通道**：query 向量化 → Chroma 查 `max(top_k*8, 80)` 个**视图**（不是卡，因为一卡有 qa/summary/detail 多个视图向量）→ 用余弦阈值过滤 → 按 `card_id` 聚合取该卡所有视图最高分，并记录命中的 detail 块。
- **Sparse 通道**：进程内 BM25 倒排索引（语料变了自动重建），取 `top_k*2`，返回的卡也作为候选；Dense 全被阈值刷掉但有「精确关键词命中」（报错串、型号、英文）时允许只靠 Sparse 进入排序，否则直接返回空（无知识）。
- **RRF 融合** → 取候选池 `max(top_k*6, 30)` 张卡。
- **统一排序**（重点）：对每个候选构造特征向量并归一化到 0~1：
  - 规则分 `raw/(raw+10)`（权重 0.10）
  - dense `min(1, sim/(2*确认阈值))`（权重 0.05）
  - CE 精排分 0~1（权重 **0.60**）：先取前 `RERANKER_TOP_N=18` 张进 cross-encoder；文档文本=title+body+anchors+剩余预算里的 detail 前段（上限 `doc_max_chars=1000`），`max_length=192`
  - RRF 分归一（权重 0.02）
  - 加权平均（缺失特征如 CE 不可用则不占分母，不会把分拉低）；近分（差<0.02）按 CE → 规则分决胜；`ranking.mode=legacy` 可回退成只按规则分排。
- **回填与后处理**：向量库返回的是视图块文本，所以一律用 card_id 回查磁盘全库原始卡重建正文；剔除 `expires_at` 已过期的卡；`related` 一跳扩展最多 2 张；写 trace（dense/sparse/rrf/rerank/prompt_cards）。
- **阈值与参数按类别不同**：异常排查 top_k 更大（8）、阈值更低；且 embedding 不同阈值不同（bge-m3 确认阈值 0.48，GLM 0.59），阈值集中在 `src/rag/thresholds.py` 单点获取。

### Q4：什么是「规则重排」九条规则？为什么还要规则，不是有向量+精排了吗？
规则打分在 `src/rag/card_scoring.py`，配置全在 `config/retrieval.yaml`，新业务接入只改配置。核心思想：**用业务知识修正字面误召回**。
1. 泛化词（"订单/管理/配置/操作"）不给分，避免谁出现都得分；
2. 全是泛化词时兜底降权仍保留召回；
3. 中文 n-gram 碎片过滤（如「么批」「是什」跨词边界碎片）；
4. 同一 token 跨字段只计最高权重，不重复累加；
5. 标题命中按覆盖率加权（最高+60%），标题最精确；
6. 按 IDF 自动降权高频词；
7. **业务域隔离**：识别问题属于哪个业务域（订单/结算/接口/打印…），冲突域卡片 ×0.15 大幅降权，识别不到 ×0.7；
8. **动作意图→卡型对齐**：「区别/含义」→ 优先 glossary；「怎么配」→ rule/task/flow；「怎么接/签名」→ rule；意图不符 ×0.25~0.6；
9. **反向动作排除**：问「导出」时降权讲「导入」的卡（导入/导出、启用/禁用…）；
10. **专属域**：开放接口卡只服务技术对接问题，业务问题命中时额外降权 0.55（否则接口卡里夹带「订单/取消/运费」会抢业务问题）。
11. **显式边界（rule 11）**：卡在 `scope.not_applies` 里声明「不适用于某说法/场景」时，命中该说法规则分直接归零、不参与规则确认（修过「契约价 vs 标准价」被「极速模式 vs 标准模式」靠“标准”二字误确认 → 模型顺着编造）。
- 答「为什么」：向量对口语稳、对「精确术语/业务边界」弱；规则可解释、可配置、零成本；但规则只看字面，换说法同义词就给 0 分——所以规则是特征，靠 CE/dense 补语义。**规则分还会被拿去判定是否「相关确认」（relevance>0 → 规则确认）**。

### Q5：一个常见追问：你这里排序这么多信号、权重 0.1/0.05/0.6/0.02 怎么定的？会不会过拟合？
诚实回答：权重不是拍脑袋是「在已知基线上做约束下的选择」：
- 先看旧链路（规则→统计式重排→ONNX 精排→确认卡保底）本质上以 CE 为主，所以 CE 给 0.6 作为主信号，规则只做保守补正 0.1（字面强命中应该加分，但不能盖过 CE 对「问题-正文」语义的判断），dense 0.05 弱先验，RRF 0.02 只用于轻微打破平局。
- 归一化刻意用饱和函数（rule `x/(x+k)`、dense 按确认阈值缩放）而非 min-max，好处是分数可解释、不随候选集合变化、阈值语义稳定。
- 容易过拟合的是**评测集小**：真实集仅 29 条。所以每次改动必须同一集合做前后对比 + 全量 753 条口语问法回归 + 单测；小样本只是「不劣于旧链路」的约束，不宣称绝对最优。一次真实的教训：曾经测出「精排 on 16/19 优于规则」，后来发现是某条保护逻辑有 bug 导致规则基线虚低，修完后 onnx 与 rule 持平——详见旧对比记录；所以现在解释权重时不说「onnx 一定比 rule 准」，而是说「统一排序把决策权交给语义信号为主、规则做保守补正，并把 5 段手写分支收敛为 1 个可测试的函数」。
- 可回退：`ranking.mode=legacy` 一键回退规则排序。

### Q6：检索没命中怎么处理？怎么区分「真没知识」「检索故障」「找到了但模型拒答」「找到了但排错了」？
这是本项目做得比较细的点。**未命中四分型**（`no_match_reason`）：
- `refusal`：检索命中了相关卡，但模型说「没资料」→ 多为提示词误伤，可改提示词/标记。
- `low_relevance`：有候选卡但首卡未被规则/语义/精排确认相关 → 排序或阈值问题。
- `gap`：检索为空 → 真缺知识（补卡）。
- `clarify`：问题缺上下文（如「这是什么报错」没截图没报错原文）→ 主动澄清。
另外：**基础设施故障**（embedding 超时、Chroma 异常、语料目录缺失）绝不标成未命中，而是抛 `RetrievalStageError`，状态判 ERROR、打 `sdt_retrieval_stage_errors_total{stage}` 指标，避免误导运营去补卡。经验：区分「故障 vs 缺知识」是线上排障最容易做错的地方。

---

## 6. RAG 核心设计题（深挖）

### Q7：为什么用「知识卡」而不是直接切文档 chunk？两者怎么取舍？
- **原始方案踩的坑**：初版用 tree-sitter 解析前端 Vue 代码提按钮/菜单 + 后端文档按 3000 字硬切。结果语义稀释——一个 chunk 里同时讲下单/取消/审核，问具体规则时只召回碎片；问「怎么下单」只召回按钮清单，没有规则和边界。
- **业务知识的特点**：最值钱的是结论、前置条件、报错原因、操作路径；这些散落在手册/FAQ/代码/配置表里，需要被提炼成一句可执行的结论，而不是原文堆砌。
- **卡片是什么**：`data/cards/{sdt,order,settle,cost,perf,adi,hr,组织,订单}/*.yaml` 是唯一真相源。一张卡=一个「用户意图 + 适用边界」。关键字段（校验上限见 `card_validation.py`）：
  - `card_id/title/one_liner(≤80)/body(≤800)`：title 写成用户问法，one_liner 一句话结论；
  - `detail`（≤8000）：长流程、字段表、表格；`anchors`：同义词/别称/报错变体（技术词只放这里，不进正文，避免把「IN59」这类词写进标题）；
  - `question_patterns`（用户原话问法）、`error_signatures`（报错原文）；
  - `scope.applies/not_applies`（划边界，防相邻卡串味）、`preconditions`、`fields`；
  - `source_ref/owner/verified_at/expires_at`（可溯源、可过期失效）、`related`（关联一跳）、`type`（task/rule/trouble/glossary/flow/faq）。
- **并不是抛弃 chunk 思想**：索引不是一卡一向量，而是 `build_views()` 把每卡拆三视图：
  - `qa` 视图 = title + anchors + question_patterns + error_signatures；
  - `summary` 视图 = `[模块/类型] + title + one_liner + detail[:200]`；
  - `detail` 视图 = detail（无则 body）按 Markdown 标题切 500 字块、重叠 80，带标题路径。
  - 251 张卡 → 897 个向量（qa 251 / summary 251 / detail 395）。检索按视图，**判定和 Prompt 以整卡为单位**（按 card_id 聚合 + 回查整卡）。
- 一句话：**「检索单元按意图设计」，文档 chunk 只作为卡片未覆盖时的兜底（独立集合，默认关）**。
- 加分：拆卡粒度按「用户会怎么问」而非按页面/章节；流程型知识要整卡，超长就下沉 detail，而不是拆成多张卡；新卡加完必须在真实问法上测，不能和相邻卡「串味」。

### Q8：卡片怎么进索引？为什么 qa 视图不放 body？
- `build_views` 刻意让 qa 视图不含 body：body 是「答案」的语气，混进问法视图会稀释「用户会怎么问」的语义；summary/detail 分别承载结论和长细节。
- 每条视图带 metadata：`card_id/type/module/title/tags(anchors 串)/error_signatures/expires_at/view/chunk_title`，用于过滤与回填。
- 建索引：`make build-index`（`scripts/build_index.py`）：`load_cards` → `build_views` → `embed_documents` 批量向量化 → 写**新版本集合** → 写 manifest（卡数+内容指纹）→ 切指针。没有第二条建库路径（旧的代码解析建库已整体删除）。

### Q9：讲一下多视角索引和「按卡聚合」？为什么必须聚合？
- 一张卡有多个视图（长 detail 可能有 3~5 块），同一次查询会同时命中同一张卡的多个视图。如果不聚合，Top-5 可能全是同一张卡的碎片，一张长卡把候选窗口占满，别的卡进不来。
- `fusion.aggregate_dense_by_card`：**以该卡所有视图里最高的相似度为主**，命中多个视图只作同分时的微弱 tiebreaker；不能按视图名次 RRF 累加（会让块多的长卡天然占优）。同时记录命中的 detail 块，后面只用命中的块进 Prompt。
- 收益：既保留「问法/结论/细节」三种召回面，又不让长卡霸屏。

### Q10：Dense、BM25、RRF 怎么配合？各自缺点？
- **Dense**：语义泛化强（「货到了没签字咋证明」能召回 POD 卡），但精确串/型号/数字不稳定，依赖阈值和 embedding 质量。缺：不可解释、换模型要重建索引。
- **BM25**：精确词/报错串稳、零模型成本、能解释是哪个词命中；但同义词差（用户说「单据」，卡里写「订单」就丢）。
- **RRF**：只看名次融合 `score = Σ 1/(k+rank)`，k=60，不需要两路同量纲，简单稳健；缺点丢掉分数差信息，所以又在统一排序里把 dense 相似度单独作为特征。
- **双路兜底**：Dense 全被阈值刷掉但 Sparse 有「高区分度精确命中」（报错串/英文/型号/数字）允许进入排序；只有泛词命中（"订单/问题"）则直接判空，避免噪声卡进入。

### Q11：为什么自己写内存 BM25，不用 ES 或 rank_bm25？
- 旧的 Sparse 用 Chroma `where_document $contains` 做全库子串扫描再本地计数：卡少时没感觉，卡量/视图上万后单查询线性变慢，还把大量命中文档整批读回内存。
- 自研 188 行 `src/rag/bm25.py`：以「卡」为文档，用字段权重（title/one_liner 重复×3、anchors/question_patterns/error_signatures ×2、body/detail ×1）表达字段重要性；标准 Okapi BM25（k1=1.5，b=0.75）；倒排表只遍历命中 token 的 posting；250 卡构建 <10ms；语料变化由 `_load_corpus` 的签名自动触发重建；零新依赖。
- 不选 ES：项目是单进程内嵌、希望零外部运维；不选 rank_bm25：需要自定义字段权重和中文 tokenizer 共享。
- 顺手优化：全库签名扫描加 `RAG_CORPUS_SIG_TTL=2s` 缓存、`os.scandir` 一次遍历替代 rglob+逐个 stat。

### Q12：为什么要 rerank？ONNX 怎么选型？窗口/候选池怎么配？（重点，踩过大坑）
- **rerank 是排序器不是召回器**：候选池里没有的卡它救不回来——所以「缺卡→补卡，有卡但排错→rerank」。
- 用 `bge-reranker-v2-m3` cross-encoder 直接看「问题-文档」对，对「问法与标题不完全重合但语义同一件事」判断更准。
- 选 ONNX 而非 torch/sentence-transformers：Python 新版本上 torch 体积大（>1GB）、版本敏感；onnxruntime + tokenizers 只需前向推理，量化模型压到百 MB 级、CPU 可跑。懒加载、按后端名缓存实例（每次重建会重读 561MB，实测 p50 0.8s→1.7s）、`_load_failed` 永久失败只告警一次、线程默认 intra_op=2 不抢主循环、超时 3000ms 自动回退规则。
- **当前配置**（踩坑后的最终值）：`RERANKER_MODE=on`、`RERANKER_BACKEND=onnx`、`MAX_LENGTH=192`（原 128）、`DOC_MAX_CHARS=1000`（原 400）、`RERANKER_TOP_N=18`（原 15）。
- **踩坑记录**（面试官最爱听）：
  1. `_doc_text` 最初只拼 title+body 且 `[:400]`——190/248 张卡 title+body 超 400 字，关键细节（「蓝牙」「空白」）在窗口外。修法：文档=title+body+anchors+剩余预算拼 detail；192 token 时查询占 ~15 token，文档可见 ~170 token 左右。
  2. 曾用 `KnowledgeItem.content`（含 one_liner）喂 CE，正文失真掉分（16→13）；改为用 `corpus_provider` 回查全库原始卡。
  3. 精排只覆盖前 TOP_N，池外候选如果 `ce=None`（缺特征不参与分母）反而占便宜——改为池外记 0 分同量纲比较。
  4. 窗口不是越大越好：256 token 时 p50 2.67s 超门限且 Top-1 反降到 15/19；取 192 时 p50≈2.36s、不劣于旧基线。
- **效果**：同一份口语问法全量测试 518/744（69.6%）→ 585/753（77.7%）（顺手补了 3 张缺口卡，问法总数由 744 增至 753，口径见注）；旧 19 条可答真实集 16/19→17/19，后真实集扩为 23 条可答（原 4 条"部分相关"补卡后转为可答）达 20/23≈87%。代价是真实集检索 p50 从约 1.38s 升到 2.36s、p95 2.42s——这个「精度换延迟」的取舍要主动讲。注意补卡前后不是严格同集合对比，讲的时候把这一点说清。

### Q13：怎么定位「正确的卡在哪一步被丢的」？
- 分阶段 **RetrievalTrace** 落库（每阶段最多留 20 个 card_id 与分数）：dense / sparse / rrf / rerank / prompt_cards / relevance_source / status / no_match_reason / prompt_truncated / chunk_fallback / grounding_unsupported / cross_card。可用 `trace.rank_of(card_id)` 查「某卡在 dense 第 3、sparse 第 2、rrf 第 2、最终没进前 5」。
- `scripts/eval_layers.py` 可逐层输出召回/RRF/最终名次；真实集 `eval_real.py --verbose` 逐条核对 gold 卡名次。
- 方法论：随机抽失败样本分层复测发现 28/32 是「已召回但被排序挤出」、只有 4/32 是「真召回缺失」——所以优先修排序窗口/候选池，而不是盲目补卡。

### Q14：上下文怎么组装给模型？为什么分层？预算怎么控？
- `ContextAssembler._build_knowledge_context`：给文档打角色标签：`【主要依据】`（首卡）、`【补充资料】`（第 2 张）、`【关联信息】`（其余）；每条带 所属模块、入口（中文菜单路径，过滤 `/xxx` 前端路由）、内容、前置条件、字段说明（≤20 对）、适用于/不适用于、标签。
- `detail` 只塞**命中的详情块**（没命中但有 detail 则兜底前 1000 字），不是整篇塞；角色分层让小模型（5~8 张并列容易写泛泛总结）收敛到主卡。
- 字符预算：本地模型单卡≤1500/总≤6000；GLM 单卡≤3000/总≤12000。截断事实由组装器按实际动作写回 `trace.prompt_truncated`（不再按 Prompt 总长度猜）。
- 对话历史：存 10 轮、送 4 轮；多轮先做追问改写（LLM，仅 GLM 开启），改写有安全校验（超长压缩、bigram 相似度、数字保留），失败退回原问题；改写器读历史在写入本轮消息之前，避免重复。

### Q15：Prompt 怎么设计防幻觉？生成之后怎么校验？
- 提示词 `src/llm/prompts/qa.py` 的规则：
  - 先判问题类型（是什么/怎么做/在哪/为什么/能不能/报错）决定组织顺序，不一律套步骤；
  - 清单类问题（「有哪些/区别」）必须逐项列出，禁止只回「去页面看」；
  - 关键值（时限/上限/数量/必填）加粗、如实输出；篇幅 3-8 行；
  - 菜单路径必须**逐字取自知识库**，不得补「看起来合理」的路径；不输出路由、表名、驼峰方法名、枚举常量；不写套话；
  - 安全边界：资料与问题同主题但措辞不同**必须回答**（例：资料「pdf 打开空白」vs 问「pdf 打不开」）；只覆盖部分时先答已覆盖，再写「资料中未提到：…」；不能拿别主题卡拼凑；整条答不上来才在内末尾输出 `[[NOKB]]`，正常作答不加；
  - 有截图时追加一段覆盖规则（截图内容可直接引用，不套知识库边界，不打标记）。
- 真实踩坑：
  - 模型照抄提示词里加粗小节名（「结论先行/分条给依据/关键数字加粗」）当答案标题 → 提示词改为自然语句并要求「不要把这段用词当标题」；
  - 旧提示词把「同主题不同措辞」误判为无关，导致已命中卡的「蓝牙打印机」「云打印 pdf 空白」被拒答 → 安全边界第 8/9 条改写并补正例后修复。
- 后处理：清 `思考` 标签；本地流式也下发 `think:false`（之前流式漏传导致思考吃掉输出配额、答案为空）；拒答判定 `verdict_refusal` 优先看 `[[NOKB]]` 但只对 ≤80 字短答案认作拒答（防长正常答案误标），话术兜底（首句拒答话术且首句≤60 字）；接地校验；无命中时附「你是不是想问」相似卡标题（带所属模块+一句话结论）。

### Q16：接地校验（Grounding）怎么做的？能防什么，防不住什么？
- 实现：`src/services/answer_grounding.py` + `qa_service._check_grounding`，开关 `RAG_GROUNDING_ENABLED`。
- 抽取答案中的「具体项」：驼峰/蛇形/全大写常量、反引号内容、引号内 UI 名（「」『』【】"…"）、带单位数字（分钟/小时/元/件/%…）、强锚定菜单路径（引号内或「入口：/路径：」后 `A → B → C`）。**不抽**自由文本箭头叙述、自然语言概括、纯数字无单位——避免误报（历史放开后误报 4→44）。
- 归一化（全角→半角、去空白/markdown/引号、小写）后回链到 **knowledge_context**（不含系统提示词；之前拿整段 Prompt 校验，模型照抄提示词里的示例路径也能命中，硬校验失效）。
- **主卡回链**：能回链但只在非主卡出现的项记 `cross_card`（跨卡拼凑信号），写 trace 不删答案；完全找不到的进 `unsupported`。
- 命中时**不删答案**，在末尾追加「⚠️ 以下内容资料中未提到，请以系统实际配置为准：…」，trace 记 `grounding_unsupported` 并打 `sdt_grounding_flagged_total`。
- 边界（主动承认）：只能抓「凭空造字段/数字/路径」；抓不住同领域拼凑（逐字都真）、同义改写、换算求和；只标注不拦截是权衡（宁可提示也不毁答案）。
- 效果：golden 实测误报 0、抓到编造时限；离线复盘能标出旧失败回答里的「勾选保价复选框」。

### Q17：知识库怎么做到不重启更新，还能回滚？——蓝绿索引
- 传统 `delete + create` 重建有「删到写完」空窗，而且在线进程持有的旧集合句柄不会自动切。
- 方案（`src/rag/kb_pointer.py` + `scripts/build_index.py`）：
  1. 每次构建写**新版本化集合** `knowledge_base__v<YYYYMMDD_HHMMSS>`，旧集合不删；
  2. 数量校验通过后**原子替换**指针文件 `data/active_kb.json`（写临时文件 → `os.replace`），如 `{"local":"knowledge_base__v20261216_204418"}`；
  3. 切换动作由 `/ops` 面板或管理接口调用 `retriever.switch_collection()` 完成热切换（**不是**自动轮询磁盘指针；重建完成后任务也会主动切一次），并同步写指针、刷新索引状态；
  4. 回滚 = 指针指回旧集合，秒级生效、不用重建。
- 踩坑：新集合由另一进程写盘，在线进程的 Chroma `PersistentClient` 内存里没有新 segment，查询报 `Error creating hnsw segment reader: Nothing found on disk`。解决：`VectorStoreProvider.refresh()` 丢弃 client 并清 `SharedSystemClient` 全局缓存，切换前刷新一次，使下次访问从磁盘加载。
- 每路 embedding 独立；某路长期不可用（如 GLM embedding 429 欠费）可用 `REBUILD_SKIP_PROVIDERS` 永久跳过，避免每次重建白等；启动/健康检查按当前集合做「卡数 vs 视图数/指纹」一致性校验。

### Q18：双模型/多 provider 如何切换、解耦、降级？
- `LLMProviderManager` 管理当前对话 provider（local/glm）与 embedding provider（默认跟随，可分开）。`EmbeddingService.for_provider` 处理 query 前缀差异（本地 bge-m3 加，GLM 不加）。
- 不同 embedding 必须各用各的集合（`CHROMA_COLLECTION` vs `CHROMA_COLLECTION_GLM`）：向量维度、语义空间不同，混用轻则误召回、重则维度报错；阈值也各自标定（bge-m3 确认阈值 0.48，GLM 0.59）。
- **场景预设**（避免两个正交开关被误解）：
  - 省心 = 本地 Ollama + 本地 bge-m3（零成本、无外网）
  - 高质（默认）= GLM 对话 + 本地 bge-m3（更强且不用另建索引）
  - 兜底 = GLM 对话 + GLM embedding-3（本机 Ollama 整体挂时）
  - `/api/llm/switch` 支持 `preset`；`GET /api/llm/presets` 看可用性；目标集合为空返回 409（`force=true` 可强制）；**运行时切换仅当前进程生效，重启以 `.env` 为准**；`/health/detailed.retrieval_config` 显示生效值/是否被 `.env` 覆盖。
- **429 自动降级链**：GLM 主模型（`glm-4-flash-250414`）限流时按 `GLM_FALLBACK_MODELS`（`glm-4.7-flash,glm-4.5-flash`）顺序切换，任一成功即返回（实测 0.9s 内）；思考模式默认关。
- **LLM 整体失败降级**：`_build_degrade_answer` 把检索到的卡片原文+来源直接返回给用户；有截图时按截图作答。

### Q19：答案缓存？为什么之前没有？
- 线上日志统计重复率 ~95%（同一句「库存查询怎么看」连续 5 次），每次完整检索+生成 p50≈14s。
- 现在 `QAService` 检索前查 LRU+TTL 内存缓存（默认开，TTL 1800s，512 条）：键 = 规范化问题（去空白/标点、小写）+ 当前对话 provider + 当前 active 集合 + 分类。
- 缓存内容是完整 Answer 快照（text/sources/reference_links/status/no_match_reason/category/trace/prompt_text）；命中时仍落一条新记录，trace 标 `cache_hit=true`；仅缓存 SUCCESS/NO_MATCH，ERROR 不缓存。
- **不缓存**：带截图、有历史追问（答案依赖上下文）。切集合/切模型键变化自动失效，TTL 到期淘汰。
- 其他缓存：视觉识别结果按「图片 sha1 + 用户文字」缓存（`VISION_CACHE_*`）；全库语料签名 2s TTL。

---

## 7. 工程化、并发与运维题（后端岗必问）

### Q20：消息并发模型怎么设计？为什么要 ack 即回 + 后台队列？
- 钉钉 Stream SDK 回调里如果等 LLM（2-14s）跑完再 ack，会超时、钉钉重投消息 → 重复回答、刷屏。
- 方案：回调线程解析后立即 `_enqueue` 入 `asyncio.Queue(maxsize=500)` 并 ack；4 个后台 worker 并发消费；**同一「群+发送人」用 `asyncio.Lock` 串行**（避免同一人连发两句并行处理导致上下文错乱），单会话锁用完在超过 2000 时清理防泄漏。
- 投递必须从 SDK 线程走 `loop.call_soon_threadsafe`，否则跨线程操作 asyncio.Queue 不安全；Stream 连接本身放独立守护线程（SDK 内部 `requests.post` 无超时，不能阻塞主循环）。
- 整条问答用 `asyncio.timeout(QA_TOTAL_TIMEOUT=90)` 兜总超时：超时若已有检索结果降级回原文，否则回超时提示并记 `sdt_qa_timeout_total`。
- 队列满时主动回复「处理中/忙碌」提示（`_notify_queue_full`），不只默默丢掉。

### Q21：为什么状态要外置 Redis？Redis 挂了怎么办？
- 会话历史、消息去重、用户限流、图片上下文缓存原先全在进程内存——重启/滚动发布即丢上下文，多副本互相看不到。
- 现状：这几类走 Redis（可配集群节点、连接池、前缀隔离）；**任何 Redis 读写异常都降级回进程内存并打 `sdt_redis_fallback_total{component}` 指标**，保证单机/断连仍可用（生产建议开启）。
- 会话按「群+发送人」隔离 key（群聊里 A 的上下文不会污染 B）；TTL 30 分钟；存 10 轮/送 4 轮。

### Q22：知识更新与审核闭环是怎么走的？
- 一线反馈/未命中 → 面板 `/ops` 的补卡待审队列（独立 SQLite `review_queue.db`，带草稿状态、老卡现状对比、问法差集、查重候选+可改并入目标、通过/拒绝回写）→ 审核通过写进 `data/cards/*.yaml`（新建或 patch 并入老卡）→ 后台重建新集合 → 切指针；
- 文档导入：`/ops` 可上传 docx/pdf/md/txt（自研 `doc_ingest.py`：清洗、伪标题提升、按节拆分，**表格块不拦腰切**、单节上限 2000、overlap=0），预览勾选生成待审草稿（`one_liner` 占位【待补】，业务结论必须人工写）；
- 反馈回流评测集：用户👍「已解决」→ 命中卡直接标 gold；👎「没解决」→ 进队列 `needs_gold`；草稿通过自动回填 gold；`eval_real.py` 自动并入样本；
- 过期：卡带 `expires_at`，过期不参与检索（`_drop_expired`），避免答旧规则。
- 待办（诚实说已知缺口）：`/api/admin/kb/*`、`/api/llm/switch`、`/ops` 写接口鉴权仍未做（原假设仅内网/反代后加网关鉴权），`roles/permissions` 权限过滤未做。

### Q23：数据存储怎么选？SQLite、MySQL 各自的角色？
- **知识**：YAML 文件（git 版本管理，code review 可审知识变更）→ 向量在 ChromaDB；
- **问答日志/分析**：SQLite `analytics.db`（本地、零运维、读多写一）；写用 `asyncio.to_thread` 避免阻塞事件循环；新增连接改用 `threading.local()` 每线程一条连接（修过单连接被多线程共用丢写的 bug，实测 6 线程×300 次旧实现丢 421 次）；
- **共享复核记录**：MySQL `qa_bot_record`（多服务写、后端审核页读），后台线程异步写 + 失败进本地 SQLite outbox 补推，不阻塞主链路；读源 `QUESTION_SOURCE=sqlite|mysql` 可切，MySQL 不可用自动回退 sqlite；
- 指标：自研零依赖 Prometheus 文本格式注册表（inc/observe/gauge/Histogram），`/metrics` 暴露，11 条告警规则（BotDown、索引不一致/空、LLM 错误率、NoMatch 偏高、慢问答、精排回退、Redis 回退、队列丢弃、检索慢等）+ promtool 单测。

### Q24：可观测性你做了哪些？
- **指标**：`sdt_retrieval_total{outcome}`、`sdt_retrieval_seconds`、`sdt_retrieval_stage_errors_total{stage}`、`sdt_rerank_seconds{mode}/sdt_rerank_total{outcome}`、`sdt_qa_seconds`、`sdt_qa_answers_total{status}`、`sdt_qa_no_match_total{reason}`、`sdt_llm_errors_total`、`sdt_llm_degraded_total`、`sdt_grounding_flagged_total`、`sdt_vision_cache_total`、`sdt_redis_fallback_total{component}`、队列丢弃计数等；
- **Trace**：每条问答落库分阶段检索 trace + prompt_text（Prompt 单独列不再重复进 trace）+ 判定结果；
- **日志**：loguru 结构化带字段（`| key={}`）；
- **健康检查**：`/health`、`/health/detailed`（LLM/Redis/集合存在性、索引一致性——向量数 vs 卡数+指纹、`code.stale` 代码指纹）。
- 面板 `/ops` 内置在应用里（深色控制台，原生 HTML/CSS/JS）：总览/问答明细（可按状态/分型筛，点开看完整 trace+Prompt+接地校验）/知识运营（补卡审核、文档导入、集合切换、重建索引）/运行指标（p50/p95 中文释义）。

### Q25：测试和评测怎么做的？怎么防回归？
- 单测 `pytest tests/` 当前 **1043 passed**（含快速修复回归、ranking、BM25、rerank onnx 窗口、grounding、缓存键、并发写、配置版本校验等）。
- 评测集（均 CLI + 门禁）：
  - `validate_cards.py`：251 卡字段/上限/占位/泄漏校验（body>800 拒、title/one_liner 含 `IN59`/驼峰被拦）；
  - `eval_cards.py`：178 条构造同域集；
  - `eval_real.py`：真实问法 29 条（可答 23 + 不可答 6），输出 Top-1/Recall@k/MRR/误确认/延迟，`make eval-gate` 门禁（Top-1 ≥60%、误确认 ≤20%）；真实集不能靠改词表自证；
  - `test_all_cards.py`：251 卡×3 条口语问法=753（固定缓存问法）全量召回回归，当前 585/753=77.7%；
  - `eval_generation.py` + `golden_cases.py` 145 条要点覆盖（全量基线约 83-88%，不能拿全量绝对数归因单次改动，要看同子集对比）；
  - `eval_layers.py` 逐层输出召回/RRF/最终名次；
  - `ab_rerank.py` 同候选池对比 rule vs onnx。
- 改动纪律：**一次只改一个变量**，固定同一问法缓存、同一集合做改前/改后 A/B；补卡后做单卡删除 A/B 确认不抢别人 Top-1；参数全可配置可回滚（`.env` 回滚不用重建索引，卡变更回滚需 git revert + 重建 + 指针切回）。
- 开发环境热重启：进程每 3s 比对源码指纹，变化且语法检查通过就 `os.execv` 自动重启，避免后台旧进程与新代码错位；`/health/detailed.code.stale` 可见。

### Q26：这个项目你踩过哪些印象最深的坑？（准备 4-5 个，带着「现象→根因→解决→效果」讲）
1. **蓝绿切换后查不到集合**：报 `Error creating hnsw segment reader: Nothing found on disk`。根因是 Chroma PersistentClient 内存缓存了旧 System，不认识另一进程写的新集合；解决：切换前 `store_provider.refresh()` 清 client + `SharedSystemClient.clear_system_cache()`；效果：重建+热切换无重启秒生效。
2. **精排窗口截断导致「命中却拒答」**：CE 文档只拼 title+body 截 400 字、128 token（query 占 15 剩下 ~110 token），190/248 张卡超标，「蓝牙」「空白」在窗口外，CE 只打 0.235 低分；解决：文档拼 title+body+anchors+剩余预算 detail，放宽 1000 字/192 token，并从原始卡构建文本（而非含 one_liner 的 KnowledgeItem）；效果：口语召回 +8pp，真实集 16→20/23（约 87%），代价 p50 增加约 1s；吸取教训「精排输入不能失真，参数要在延迟门限内标定」。
3. **检索故障被吞成「没知识」**：Dense/Chroma/embedding 异常被 `except return []`，上层记成 `gap` 去补卡，方向全错；解决：定义 `RetrievalStageError`，故障抛错判 ERROR + stage 指标，Dense 故障时允许 Sparse 精确命中兜底；效果：故障与知识缺口在监控上彻底分开。
4. **事件循环里同步写 SQLite 阻塞 & 多线程共用单连接丢写**：`_save_record` 同步写库最坏阻塞事件循环 5s（busy_timeout），改 `asyncio.to_thread` 后暴露 `DatabaseManager` 单连接被线程池多线程共用丢写（实测 421/1800 失败），改 `threading.local()` 每线程独立连接；效果：并发写零丢失、慢落库不冻主循环。
5. **提示词泄漏格式 / 拒答标记被正常答案误带**：模型把提示词的加粗小节名当答案标题；并曾在长答案末尾也加 `[[NOKB]]`；解决：提示词改写自然句+声明不要当标题；拒答标记只对 ≤80 字短答案生效 + 话术兜底；效果：格式泄漏 0，长答案不沉底。
6. **GLM 限流 429 让服务抖动**：主模型限流整条失败；解决：429 自动按顺序降级备选模型，0.9s 内完成；思考模式一律关闭避免输出配额吃光；效果：高峰可用性明显提升。
7. **Sparse 全库 `$contains` 扫描**：卡量/视图上量后线性变慢；解决：自研内存 BM25 倒排；效果：查询只遍历命中文档，构建 <10ms。
8. **「单连接 SQLite 并发/时区/卡片与代码不符」等**：补卡时逐条回查前后端代码修正 7 处事实错误（如把检索编辑写成和新增一样、占比分母写错、凭空虚构字段），原则是「业务真相以后端代码为准、拿不到就不写」。

---

## 8. 方案扩散：行业通用方案对照（面试官会问「你了解其他方案吗」）

把本项目放到供给侧，和通用 RAG 工程实践逐项对比，回答时先给「本项目怎么做」，再给「业界常见做法/为什么没选」。**不要贬低通用方案，说清取舍场景。**

### 8.1 分块策略
| 方案 | 做法 | 本项目 | 何时更适合 |
|---|---|---|---|
| 固定长度滑窗 | 500~1000 字+overlap | detail 内按 Markdown 标题切 500、overlap 80 | 非结构化长文快速入库 |
| 语义分块 | 按 embedding 相似度骤降切分 | 未用（标题切分更可控） | 无标题纯文本 |
| 父子块（Parent-Child） | 子块检索、父块给模型 | 思路一致：视图检索、整卡给模型 | 长文档细节问答 |
| 结构化卡片 | 人工/半自动提炼结论+边界+元数据 | ✅ 主路径 | 业务规则类、需要边界与治理的知识 |
| 文档 chunk 兜底 | 未入卡原文 chunk 独立集合 | ✅ 已实现但默认关闭（`RAG_DOC_CHUNK_FALLBACK=false`） | 覆盖率不足时 |

### 8.2 检索/召回增强
- **查询改写/扩展**：本项目做了「多轮追问改写 + 截图文字并入查询」；其他常见：HyDE（让 LLM 先生成假想答案再检索）、Multi-Query（一问生成 3 个改写并行检索 RRF）、Step-back Prompting（先问抽象背景问题）。取舍：每次多花 LLM 调用增加延迟，免费 API 下不划算；本地小模型改写质量不稳，目前只对 GLM 开。
- **混合检索**：Dense + Sparse(BM25/SPLADE/稀疏向量) + RRF；本项目 BM25 自研内存版，规模再大（万级卡）可换 Qdrant/ES/OpenSearch 或 SPLADE 稀疏向量。
- **路由/多索引**：业务域分索引、按问题先路由；本项目用规则域隔离代替物理隔离（省一套多租户过滤），有需要可用 metadata `where` 过滤（Chroma 已支持，`roles/permissions` 字段预留未启用）。
- **知识图谱/GraphRAG**：适合多跳关系（实体-关系-社区摘要）；本项目用 `related` 一跳扩展替代，未上图库——卡片规模几百张、问题多为单跳，图数据库运维成本不划算。
- **ColBERT / 后期交互**：token 级多向量检索，精度高但存储放大、工程复杂，未采用。

### 8.3 重排
- 常见方案：Cross-encoder（`bge-reranker-v2-m3`、`bce-reranker`）、LLM-as-reranker（贵且慢）、RRF 融合后重排、LLM Rerank API（Cohere/BGE on TEI 服务）。
- 本项目：本地 ONNX bge-reranker-v2-m3 + 超时回退规则 + 可切 `http`（TEI）后端（工厂预留）。生产 GPU 可用 TEI 服务把延迟压到几十 ms。

### 8.4 生成约束与防幻觉
- 业界常见：结构化输出（JSON schema/function calling）、引用回标（citation）、Self-Refine、LLM 裁判（LLM-as-judge）、RAGAS 等自动评测框架、Guardrails。
- 本项目：提示词边界 + 结构化拒答标记 + 程序化接地校验 + 离线评测集。没用 LLM 裁判是因为成本/稳定性；如果有并发压力可考虑异步抽检。

### 8.5 评测与可观测
- 业界：RAGAS（faithfulness/answer relevancy/context precision/recall）、TruLens、LangSmith、Langfuse、Phoenix；或者按「检索层/生成层」分层指标。
- 本项目：自建轻量指标（Top-1/Recall@k/MRR/误确认）+ 逐层 eval + 真实用户集 + 反馈回流；观测做 Prometheus 指标 + 分阶段 trace 落库，没用开源链路平台（内网、零外部依赖成本低）。

### 8.6 缓存与成本
- 精确缓存（规范化问题哈希）+ 语义缓存（embedding 相似度阈值，如 GPTCache、Redis Vector）——本项目做了精确+模型+集合版本的 LRU 缓存，语义缓存因误命中风险暂未做。
- Prompt 压缩、上下文预算、结果分页截断、模型降级链（429 降级、主备切换）、免费模型选型（实测 GLM 各免费模型稳定性如 README 表）。

### 8.7 部署与权限
- 业界常见：多租户/权限过滤（metadata filter）、文档级 ACL、审计日志、网关鉴权（API Key/JWT/BasicAuth，或 mTLS）、Docker/K8s 编排、只读副本、蓝绿/灰度发布。
- 本项目：蓝绿索引已做；权限过滤与接口鉴权待补（诚实列在遗留清单，说明优先级原因：内网假设+人工审核通路）；鉴权建议最小方案是网关 BasicAuth + 写接口 token/HMAC，读 `/ops` 至少基础认证且校验反代来源。

### 8.8 模型层对比（如果被问「为什么不用 Qwen/DeepSeek/本地大模型」）
- 本地 9B 模型优势：无外网、零费用、数据不出内网；缺点：生成质量/速度弱于远程、上下文 8k、思考模式吃配额。
- 选 GLM 免费模型作为默认：实测稳定性、便宜、中文好；Ollama 作为「省心」预设和兜底；双路都建索引 + 场景预设切换。
- 模型进化建议：业务评测集里加「生成质量评测」（要点覆盖/幻觉率/拒答率），换模型先跑这套再切。

---

## 9. 压力题 / 反向追问（练手）

**Q：你项目数据量这么小（251 张卡、几百条测试），真实线上一共才几十条记录，指标能说明问题吗？**
> 诚实答：样本小是事实，所以我把结论分成「机制性缺陷」和「统计性结论」两类。机制性缺陷（如 CE 窗口 400 字截断、SQLite 并发丢写、Chroma 缓存没刷新）有确定性代码/复现证据，不依赖大样本；统计性指标（阈值/权重）只当「不劣于旧基线」的约束，不宣称绝对最优。评测上做三件事弥补：全量 753 条合成口语问法测稳定性、真实用户集人工标 gold、线上反馈回流成评测集；后续补线上抽检校准。

**Q：你这 14 秒的延迟，怎么优化到能接受？**
> 拆解：检索 1-2.4s（embedding + dense + BM25 + ONNX 精排）+ 生成 ~10s（GLM 流式逐字）。方向：1）高频重复问题答案缓存（已上线，命中直接返回）；2）首次 token 渲染用流式卡片改善等待感；3）精排用 ONNX 量化/限制候选、或生产换 GPU TEI；4）免思考模式降低生成耗时；5）异步预热模型（启动 `_warmup_reranker`）；6）若要做语义缓存需设相似阈值并处理负反馈失效。

**Q：规则引擎会有词表维护负担吧？新业务怎么接入？**
> 配置化：域名/关键词/专属域/intents/权重全在 `config/retrieval.yaml`，新业务只追加配置不改代码；规则版本号加载时强校验，防止规则 10 静默失效；改词表后跑全量评测看有没有把别人问题抢走（曾因新增词把同分并列卡翻序导致 eval 从 100%→99%，靠补 anchors 修）；并做 `validate_cards` 字段填充率告警（哪些字段填了但检索不读）。

**Q：你如何证明改了这些东西真有效？**
> 固定同一份问法缓存与同一 active 集合，单变量改前/改后对比：脚本 `test_all_cards.py`（753 条）、`eval_real.py`（29 条）、`eval_layers.py`（分层）、`ab_rerank.py`（同池排序对比）、`pytest`；单卡 A/B 用临时副本删卡确认新卡没抢走旧 Top-1；改前基线与明细都落 `data/backup/*.json` 留档。

**Q：如果要扩到多租户、多群权限，你怎么改？**
> Chroma metadata 支持 `where` 过滤；卡片已有 `roles/permissions` 字段（目前预留未读）。改法：进检索时按发送人/群角色生成 `filters`（经 `_build_where_filter`）；同时在 BM25/规则层按同一 filters 过滤候选；答案缓存键要加角色维度；评测加越权样本。要权衡加过滤会不会让 Recall 掉。

**Q：如果流量涨 10 倍？**
> 瓶颈会先到：① 消息队列（4 workers，LLM 单次 2-14s，队列 500 会满）；② 本地 ONNX 精排 CPU（每题 ~1s，需要并发控制/GPU TEI 或加重试）；③ 钉钉 API 频率限制（卡片流式已做 0.6s 节流）；④ SQLite 写。改法：worker 数可配 + 限流排队提示 + 多实例（Redis 状态已可外置）+ 精排扩池/TEI + 答案缓存命中率拉升 + MySQL 写异步化已有；读 `/ops` 面板查询走聚合 SQL 避免全量拉取。

**Q：为什么置信度不能当正确率？**
> `confidence` 由「检索确认来源/相似度/精排分/多卡佐证」算出，是检索自证，不代表生成正确；`/api/chat` 字段已改名 `retrieval_confidence` 注明是检索侧确认强度；真正质量信号靠用户反馈与抽检。

**Q：如果让你重做，会改哪些？**
> 1) 一开始就建真实评测集和分层 trace（先量度再改）；2) 早做鉴权/时区/持久化这类「上线必须」；3) 精排输入直接原始卡、参数标定时就同时盯 p95；4) 卡片 schema 早定「填了有没有用」的分级（生效/治理/预留），避免字段空转；5) 语义缓存+文档 chunk 兜底更早试验；6) 知识录入不用纯手写 YAML，用「导入→草稿→审核」UI（现在已有）。

### 反问面试官（显示主动性）
- 团队目前 RAG 用的是什么框架/向量库？线上规模多大？
- 大模型是自部署还是外部 API？怎么解决评测和幻觉？
- 你们更看重哪块：效果、延迟还是成本？
- 后端岗位对基础架构（并发、存储）和 AI 应用的比重如何？

---

## 10. 临考 5 分钟速记卡

1. 251 卡 → 897 视图（qa/summary/detail）；当前集合 `knowledge_base__v20261216_204418`。
2. 链路：ack即入队(500) → 4worker按群+人串行 → 分类 → 缓存 → 澄清/问候 → 改写 → dense(取80视图聚合) + BM25(RRF融合, 池30) → 统一排序(rule .10 / dense .05 / CE .60 / rrf .02, 近分按CE决胜) → 回填真实卡 → 分层上下文(GLM 3000/12000字) → 流式生成 → 拒答/接地 → 落库。
3. 精排：`bge-reranker-v2-m3` ONNX，`TOP_N=18`、`max_length=192`、`doc_max_chars=1000`、超时3s回退；文本=title+body+anchors+detail剩余。
4. 阈值：bge-m3 dense 确认 0.48（分类阈值 0.52/0.48/0.45/0.45）；GLM 0.59；规则 `keyword_score=5.0`（两套量纲）。
5. 指标：753 口语召回 585/753=77.7%；真实集 Top-1 20/23=87%、Recall@5 22/23=96%、MRR 0.902、误确认 0/6、p50 2.36s；单测 1043 passed。
6. 四类未命中：refusal / low_relevance / gap / clarify；故障≠未命中，抛 `RetrievalStageError` 判 ERROR。
7. 蓝绿：新版本集合 + `data/active_kb.json` 原子指针 + `store_provider.refresh()` 清缓存；切换/删除/重建在 `/ops`，后台任务，活跃集合保护。
8. 降级链：GLM 429 → 备选模型；LLM 挂 → 返回卡原文；embedding 挂 → Dense 故障时 Sparse 精确命中兜底否则 ERROR；Redis 挂 → 内存；整体超时 `QA_TOTAL_TIMEOUT=90`。
9. 预设：省心（本地+本地）/ 高质（GLM+本地bge）/ 兜底（GLM+GLM emb）；运行时切换仅进程，重启以 .env 为准。
10. 待补短板（主动说）：接口鉴权、roles/permissions 权限过滤、时区统一（部分定时任务未显式传 timezone）、语义缓存、文档 chunk 兜底默认关。

---

## 11. 事实口径与易错点（附带「不要说错」清单）

- **不要再说「用 tree-sitter 解析 Vue 代码直接用」**：那条建库路径已于 2026-12-07 整体下线，现在是「人工 YAML 知识卡唯一真相源 + 卡片提取工具/文档导入草稿」。
- 卡片数/视图数/测试数会变，回答用「约 250 张 / 近 900 视图 / 一千多条单测」，或说明查当前值的方法，**不要背死数字当论文**。
- 精排不是「越大窗口越好」：实测 256 token 时延迟、Top-1 都变差；当前 192 是在 p50≤2.5s 门限内的取值。被追问时讲这个取舍。
- 阈值有两套量纲：`config/retrieval.yaml` 的 `keyword_score` 是规则字面分；`.env` 的 `RAG_THRESHOLD_*` 是向量余弦；语义确认阈值 `RAG_DENSE_CONFIRM_THRESHOLD`（0.48/GLM 0.59）又是一套判定相关性的量。别说混。
- 本 README 里有些旧数字（如 8000 端口、旧功能描述）已滞后于代码：实际默认端口 8010，`/ops` 面板与 `make run` 同端口。
- 默认对话模型 `glm-4-flash-250414`（免费），本地默认 `qwen3.5:9b`；embedding 默认本地 `bge-m3`。
- 评测脚本的默认 gate：`eval_real.py` Top-1≥60%、误确认≤20%；反馈集默认只观察不计闸门（`--gate-feedback` 才计入）。
- 改参数回滚不用重建索引（纯环境变量），改卡回滚需 `git revert` + 重建索引 + 指针指回旧集合（旧集合保留）。
- 回答里不要主动提「记忆」、内部文档路径或工号等内部信息；讲数字时加「口径」。


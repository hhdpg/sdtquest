from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """全局配置类,使用 Pydantic Settings 从环境变量和 .env 文件加载配置"""

    # ── 应用 ──
    APP_NAME: str = "dingtalk-qa-bot"
    APP_ENV: str = "development"            # development / production
    # 开发环境代码热重启：检测到 src/config/.env 变更后自动重启进程，
    # 避免后台跑的旧进程与新前端/新接口定义错位。生产环境始终不生效。
    APP_AUTO_RESTART: bool = True
    APP_AUTO_RESTART_INTERVAL: float = 3.0  # 轮询间隔（秒）
    LOG_LEVEL: str = "INFO"

    # ── 钉钉 ──
    DINGTALK_APP_KEY: str = ""
    DINGTALK_APP_SECRET: str = ""
    DINGTALK_BOT_CODE: str = ""

    # ── LLM 供应商选择 ──
    # local = 本地 Ollama；glm = 智谱开放平台（远程 API）
    # 启动时读取此值；运行时可经 /api/llm/switch 临时切换，重启后以此为准。
    LLM_PROVIDER: str = "local"
    # Embedding 独立选型：留空则跟随 LLM_PROVIDER。
    # 典型用法：对话走 GLM glm-4-flash（免费），embedding 走本地 bge-m3（零成本）。
    # embedding 决定向量集合与相似度阈值，与对话模型解耦。
    EMBEDDING_PROVIDER: str = ""

    # ── Ollama ──
    # 注: Ollama 仅支持 GGUF 格式，不支持 Apple MLX。
    # 选用 9B(4-bit, 约 6GB) 以适配 24GB 内存，原 35B(23GB) 会触发换页导致推理极慢。
    OLLAMA_BASE_URL: str = "http://localhost:11434"
    OLLAMA_MODEL: str = "qwen3.5:9b"
    OLLAMA_EMBEDDING_MODEL: str = "bge-m3"
    OLLAMA_TIMEOUT: int = 120               # 秒
    OLLAMA_MAX_CONCURRENT: int = 2          # 最大并发推理
    # 思考模式开关: qwen3.5 等思考模型会先输出推理过程，
    # 占用 num_predict 配额。问答场景通常无需思考，默认关闭以保证正式回答完整。
    OLLAMA_THINK: bool = False

    # ── 智谱 GLM（远程 API）──
    # 与 Ollama 并存，通过 LLM_PROVIDER 选择使用哪一个。
    GLM_API_KEY: str = ""
    GLM_BASE_URL: str = "https://open.bigmodel.cn/api/paas/v4"
    # 免费模型清单（均为免费）：glm-4.7-flash(30B SOTA，能力最强但高峰期限流严重)、
    # glm-4-flash-250414(稳定)、glm-4.5-flash、glm-z1-flash(推理型)。
    # 实测 glm-4-flash-250414 最稳定，作为默认。
    GLM_MODEL: str = "glm-4-flash-250414"
    # 备用模型：主模型返回 429（免费模型访问量过大）时按顺序自动降级。
    # 逗号分隔；留空表示不降级。
    GLM_FALLBACK_MODELS: str = "glm-4.7-flash,glm-4.5-flash"
    # 思考模式：glm-4.7-flash 等默认带推理过程会占满输出配额，
    # 问答场景关闭（emitted 为 thinking.type=disabled）。
    GLM_THINKING: bool = False
    # embedding-3 支持 256-2048 维自定义。与本地 bge-m3(1024) 语义空间不同，
    # 必须使用独立向量库（见 CHROMA_COLLECTION_GLM），不能与本地索引混用。
    GLM_EMBEDDING_MODEL: str = "embedding-3"
    GLM_EMBEDDING_DIMENSIONS: int = 1024
    GLM_TIMEOUT: int = 120
    GLM_MAX_CONCURRENT: int = 4

    # ── 视觉（截图识别）──
    # 截图先用视觉模型转成文字描述，再合并进同一 RAG 链路作答。
    # 视觉模型独立于 LLM_PROVIDER：即使切到本地文本模型，看图仍走 GLM。
    VISION_ENABLED: bool = True
    # 视觉后端：glm（默认，远程 glm-4v-flash）| local（本地 Ollama 多模态模型）。
    # 选 local 时不再强制要求 GLM_API_KEY：GLM 挂掉/无 key 也能继续识图。
    VISION_BACKEND: str = "glm"
    # 本地视觉模型（VISION_BACKEND=local 时生效，需 Ollama 已 pull 该模型）
    OLLAMA_VISION_MODEL: str = "qwen2.5vl:7b"
    GLM_VISION_MODEL: str = "glm-4v-flash"
    VISION_TIMEOUT: int = 60
    # 单张图片超过该大小先压缩，避免 base64 过大撑爆请求
    VISION_MAX_IMAGE_MB: float = 5.0
    # 一次最多处理几张图（多图只取前几张，控制 token）
    VISION_MAX_IMAGES: int = 2
    # 识别结果缓存条数与有效期：同一张图重复发送（如连发两次报错截图）
    # 直接命中缓存，省一次视觉调用。按图片内容的 sha1 做 key。
    VISION_CACHE_SIZE: int = 128
    VISION_CACHE_TTL_SECONDS: int = 1800

    # ── RAG ──
    CHROMA_PERSIST_DIR: str = "./data/chroma_db"
    CHROMA_COLLECTION: str = "knowledge_base"
    # 不同 embedding 模型向量维度/语义空间不同，必须各用各的集合：
    # 本地 bge-m3 用 CHROMA_COLLECTION，GLM embedding-3 用以下集合。
    CHROMA_COLLECTION_GLM: str = "knowledge_base_glm"
    # 面板「重建索引」时**永久跳过**的 embedding provider（逗号分隔）。
    # 用途：某个 provider 的 embedding 不可用（如 GLM embedding-3 余额不足
    # 返回 429），但另一路仍在正常服务时，避免每次重建都为它白等一遍。
    # 与运行时自动跳过（429 在进程内记住）不同，本配置重启后仍生效——
    # 直到该 provider 恢复可用，再从这里删掉。
    # 留空 = 两路都建（默认，行为与旧版一致）。
    REBUILD_SKIP_PROVIDERS: str = ""
    RAG_TOP_K: int = 5
    # ── 向量相似度阈值（余弦相似度，0-1）──
    # ⚠️ 本组与 config/retrieval.yaml 的 keyword_score 是**两套量纲**：
    #    这里过滤「语义是否相关」，yaml 里过滤「字面规则分是否命中」。
    #    调参前先确认改的是哪一层；标定过程与数据见
    #    docs/project-design-knowledge-retrieval.md §3.10，此处只留结论。
    #    bge-m3 与 GLM embedding-3 分布不同，必须分别标定（按 embedding provider 取）。
    RAG_THRESHOLD_STANDARD: float = 0.52
    RAG_THRESHOLD_PROCESS: float = 0.48
    RAG_THRESHOLD_FLEXIBLE: float = 0.45
    RAG_THRESHOLD_GENERAL: float = 0.45
    RAG_THRESHOLD_GLM_STANDARD: float = 0.58
    RAG_THRESHOLD_GLM_PROCESS: float = 0.56
    RAG_THRESHOLD_GLM_FLEXIBLE: float = 0.54
    RAG_THRESHOLD_GLM_GENERAL: float = 0.54
    RAG_SPARSE_MAX_KEYWORDS: int = 8         # 关键词检索最多使用的 n-gram 数
    # 全库语料「变更签名」的重扫间隔（秒）。一次检索会多次取全库（规则打分、
    # 正文回填、过期过滤、关联扩展、精排），每次都 rglob+stat 245 个 yaml 属于
    # 纯浪费；缓存内容本身由签名决定，这里只限制「多久才重新计算签名」。
    # 2 秒足够覆盖单次问答内的重复调用，且改卡后最多晚 2 秒生效（改卡本就
    # 要走「重建索引 + 热切换」，此延迟不影响正确性）。
    RAG_CORPUS_SIG_TTL: float = 2.0
    # 语义确认阈值：规则重排未给分时，Dense 相似度达到此值即认为「召回相关卡」。
    # 标定依据（本地 bge-m3，178 条人工同域集 + 10 条域外负样本）：
    #   gold 卡相似度 min 0.429 / p1 0.477；域外问题 top1 最高 0.467。
    # 取 0.48 落在两者之间：能救回「语义召回对了但规则判 0」的口语问法，
    # 又不会把「股票行情」这类域外问题当成命中。
    RAG_DENSE_CONFIRM_THRESHOLD: float = 0.48
    # GLM embedding-3 分布整体偏高。2026-12-01 在 knowledge_base_glm（239 条）上实测：
    #   正样本 178 集 gold 相似度 min 0.531 / p1 0.559 / p5 0.598；
    #   负样本（域外问题）top1 最大 0.583（打印机卡纸），完全无关的最高 0.512。
    # 两者有交集，取 0.59 压住全部负样本；口语问法若 gold sim 仅 0.565 会被判
    # low_relevance，但其 Dense top1 本就不是 gold，不损失答案质量。
    # 完整标定记录见 docs/project-design-knowledge-retrieval.md §3.10。
    RAG_GLM_DENSE_CONFIRM_THRESHOLD: float = 0.59
    # 重排压制保护：规则重排把「向量首位」压到后面时，只有其 Dense 相似度
    # 比当前首卡高出这个幅度，才把向量首位提回第 1（避免规则字面偏好误伤）。
    # 0.03 约为 GLM 上相邻两名相似度差的常见量级，能触发明显误压、放过噪声抖动。
    RAG_DENSE_PROTECT_MARGIN: float = 0.03
    # 精排确认阈值：RERANKER_MODE=on 时，首卡精排分达到此值即视为「相关」，
    # 即使规则分与 Dense 都没过线（cross-encoder 直接看「问题-正文」对）。
    # 标定（bge-reranker-v2-m3 量化，本地，19 条真实可答）：
    #   gold 被精排排第一时 CE 分 min 0.355 / p10 0.929 / 中位 0.988；
    #   不可答样本首卡 CE 分 0.000~0.361（仅「这是什么报错」模糊样本 0.361）。
    # 取 0.5：明确区分真正相关（多数 >0.9）与泛词相似噪声；放宽会误把
    # 不可答样本确认成相关。低于阈值仍由 dense/rule 兜底，不会漏答。
    RAG_RERANK_CONFIRM_THRESHOLD: float = 0.5
    # ── 生成层接地校验（句子级回链）──
    # 开启后：答案里出现「具体项」（字段名/常量、引号内 UI 名与菜单路径、
    # 带单位数字）但该具体项在喂给模型的资料里找不到时，判定为可能编造，
    # 在答案末尾追加「资料中未提到：…」，并把明细写入 trace.grounding_unsupported。
    # 2026-12-08 golden 实测：误报 0，抓到「编造 24 小时」这类真幻觉；
    # 抓不住同义改写与同领域拼凑（字面回链的天花板）。默认开，置 false 可回退。
    RAG_GROUNDING_ENABLED: bool = True

    # ── 检索精排（rerank）──
    # 后端：rule（九条规则）/ onnx（本地 cross-encoder）/ http（远程 TEI）
    # 模式：off（只规则）/ shadow（规则生效，reranker 只算分记录）/ on（reranker 生效）
    # 2026-12-08 切到 on/onnx：精排直接对「问题-正文」打分，能纠正规则的
    # 字面偏好，把规则丢掉但语义+精排认为相关的卡提回来；真实集 Top-1
    # 16→17/19，代价是 p50 约 +1.2s（CPU）。模型缺失时自动回退规则。
    RERANKER_BACKEND: str = "onnx"
    RERANKER_MODE: str = "on"
    # 送 cross-encoder 的候选上限（on 用完整候选池，池宽由 pool_size 控制）。
    # 2026-12-16 P0-2 实测（max_length=192 / doc_max_chars=1000）：
    #   15 → p50 2.00s MRR 0.879；18 → p50 2.36s MRR 0.882；
    #   20 → p50 2.52s 超 p50≤2.5s 门限；25 → p50 2.90s。
    # 取 18，兼顾覆盖与延迟门限。
    RERANKER_TOP_N: int = 18
    # ── 候选池宽度（P0-2，2026-12-16）──
    # 多视角索引下先按视图取 view_fetch 再按卡聚合，融合后取 pool_size 进
    # 统一排序（规则+CE）。旧值 5/40 与 3/10 在 248 卡/875 视图下只覆盖
    # 约 14~19 张卡，长尾卡容易被挤掉；放宽到 8/80 与 6/30。均可配置回滚。
    RAG_VIEW_FETCH_MULT: int = 8
    RAG_VIEW_FETCH_MIN: int = 80
    RAG_POOL_SIZE_MULT: int = 6
    RAG_POOL_SIZE_MIN: int = 30
    # ── P2-1 原始文档 chunk 兜底集合（默认关）──
    # 独立蓝绿集合 sdt_doc_chunks（不与 knowledge_base 混写）；仅在卡片检索
    # 首卡低相关/未命中时二次检索，作为辅助上下文标注章节，不抢卡片 Top-1。
    RAG_DOC_CHUNK_FALLBACK: bool = False
    RAG_DOC_CHUNK_COLLECTION: str = "sdt_doc_chunks"
    RAG_DOC_CHUNK_TOP_K: int = 3
    RAG_DOC_CHUNK_THRESHOLD: float = 0.5
    # 超时回退规则。本地 ONNX（CPU）实测单题精排 p50≈0.83s、p95≈0.85s，
    # 但整条 on 链路（含全库多次加载）p95≈1.46s；留足 CPU 抖动余量取 3000ms。
    # 超时即回退规则，不会让请求失败。生产走 TEI（GPU）时可按实测下调。
    RERANKER_TIMEOUT_MS: int = 3000
    RERANKER_URL: str = ""          # http 后端：TEI /rerank 地址
    # onnx 后端：本地模型目录。shadow/on 且 backend=onnx 时生效；
    # 留空则精排静默跳过、保留规则排序（不影响问答）。
    ONNX_RERANKER_MODEL: str = "data/models/bge-reranker-v2-m3"
    # cross-encoder 文档可见窗口：旧值 400 字 / 128 token 时 query 占 13~15
    # token，文档只剩约 110 token，title+body 超 400 字的 190/248 张卡尾部
    # 细节（蓝牙/空白等）根本进不了模型。放宽到 1000 字 / 192 token。
    # 实测（2026-12-16，本地真实集 19 条可答）：256 token 时 p50=2.67s 超过
    # 2.2s 门限且 Top-1 降到 15/19；192 token 时 p50=2.00s、Top-1 16/19 /
    # MRR 0.879（与旧基线一致），故默认 192。
    RERANKER_DOC_MAX_CHARS: int = 1000
    RERANKER_MAX_LENGTH: int = 192

    # 上下文长度控制（字符数）：默认值面向本地 9B 的 8k 窗口。
    # GLM 窗口远大于此，用 *_GLM 放宽，避免长卡片被截断丢要点。
    RAG_MAX_DOC_CHARS: int = 1500            # 单篇知识文档最大字符数
    RAG_MAX_CONTEXT_CHARS: int = 6000        # 所有知识文档的合计上限
    RAG_MAX_DOC_CHARS_GLM: int = 3000
    RAG_MAX_CONTEXT_CHARS_GLM: int = 12000

    # ── 生成参数 ──
    # 业务问答以事实为主，不需要创造性；统一低温，避免小模型把
    # 知识库里的规则「自由发挥」成大致方向。
    LLM_TEMPERATURE_STANDARD: float = 0.3
    LLM_TEMPERATURE_FLEXIBLE: float = 0.3
    LLM_MAX_TOKENS: int = 2048
    LLM_CONTEXT_WINDOW: int = 8192

    # ── Redis（运行时状态外置：会话/去重/限流/截图缓存）──
    # 生产建议开启，使重启/多副本不丢上下文、不重复作答。
    # 未启用或连接失败时自动回退到进程内存（单机可用，多副本不安全）。
    REDIS_ENABLED: bool = False
    # 逗号分隔的集群节点，host:port
    REDIS_NODES: str = ""
    REDIS_PASSWORD: str = ""
    # 连接/读写超时（毫秒）
    REDIS_TIMEOUT_MS: int = 5000
    # 连接池上限
    REDIS_POOL_SIZE: int = 64
    # key 统一前缀，便于多环境共用集群时隔离
    REDIS_KEY_PREFIX: str = "sdtqa"

    # ── 数据库 ──
    ANALYTICS_DB_PATH: str = "./data/analytics.db"
    # 补卡草稿审核队列（独立库：与只读分析库隔离，避免抢写锁/污染指标）
    REVIEW_QUEUE_DB_PATH: str = "./data/review_queue.db"

    # ── 文档导入（#24）──
    # 上传会话目录：<dir>/<upload_id>/{source, sections.json}，7 天后清理。
    # 手册可能含内部信息，该目录已进 .gitignore，不入库。
    DOC_INGEST_DIR: str = "./data/ingest"
    DOC_INGEST_MAX_MB: int = 20

    # ── 运营面板（内置 /ops 控制台）──
    # 面板随应用一起启动（GET /ops），运行指标直接读进程内指标注册表，
    # 不需要单独抓 /metrics，也不需要独立进程。
    #
    # 写操作（补卡通过/拒绝、重建索引、集合切换/删除）默认只接受本机访问，
    # 避免误暴露到公网。经反向代理/内网访问时，显式开启并在网关侧鉴权。
    OPS_ALLOW_REMOTE_WRITE: bool = False
    # 运营面板身份名（写进草稿审核人、操作日志），留空取操作系统用户名。
    OPS_OPERATOR: str = ""

    # ── 会话 ──
    # 统一用「轮」(一问一答) 计量，避免以前「配置写轮数、内部当消息条数」
    # 导致的三处口径不一（存储 5 轮、Prompt 3 轮、配置说 10 轮）。
    SESSION_MAX_TURNS: int = 10             # 会话存储上限（轮）
    # 送进 Prompt / 追问改写器的轮数。本地 9B 只有 8k 窗口，
    # 历史太长会挤掉知识卡与当前问题，故比存储上限小。
    SESSION_CONTEXT_TURNS: int = 4
    # 会话超时。追问往往是「看一眼前面的回答」再接着问，
    # 5 分钟太短会在正常节奏下丢上下文，取 30 分钟。
    SESSION_TTL_SECONDS: int = 1800
    # 兼容旧配置：SESSION_MAX_HISTORY 曾是「消息条数」，语义混乱。
    # 读到旧键时按「每 2 条 = 1 轮」折算进 SESSION_MAX_TURNS，避免老 .env
    # 直接报错，也保证行为一致。新部署请用 SESSION_MAX_TURNS。
    SESSION_MAX_HISTORY: int | None = None

    # ── 机器人消息处理（后台队列）──
    # 钉钉回调收到即 ack，业务处理进有界队列，避免 LLM 慢导致平台重投。
    BOT_WORKERS: int = 4                    # 并发处理的消息数（按会话串行）
    BOT_QUEUE_SIZE: int = 500               # 队列上限，超出记录告警
    # 单条问答的端到端总超时（秒）。改写→分类→embedding→检索→精排→生成
    # 串成一条链，各环节虽各有超时，但没有总 deadline 时最坏可占用 worker
    # 数分钟，4 个 worker 被占满后队列开始丢消息。超时后：已检索到知识则
    # 降级返回原文，检索前超时则返回「处理超时」。
    QA_TOTAL_TIMEOUT: int = 90
    # ── 答案缓存（重复问题直接复用上次结果）──
    # 线上同一问题常被连续重复问（如「库存查询怎么看」连续 5 次），每次完整
    # 检索+生成 p50 约 14s。命中条件：规范化问题 + provider + active 集合版本
    # + 分类；带截图、带历史追问的问题不缓存。开关可即时关闭。
    QA_ANSWER_CACHE_ENABLED: bool = True
    QA_ANSWER_CACHE_TTL: int = 1800
    QA_ANSWER_CACHE_SIZE: int = 512

    # ── 互动卡片（AI Markdown 卡片：流式 + 👍/👎 一键反馈）──
    # 关闭时回退到原有的整段 markdown 回复，行为与旧版一致。
    CARD_ENABLED: bool = True
    # AI Markdown 卡片模板 ID（钉钉卡片平台「AI 卡片」模板）。
    # 默认使用 dingtalk-stream SDK 自带的通用 AI Markdown 模板。
    CARD_TEMPLATE_ID: str = "382e4302-551d-4880-bf29-a30acfab2e71.schema"
    # 卡片顶部标题（品牌名，而非把问题当标题，观感更接近原生助理）
    CARD_TITLE: str = "顺店通智能问答"
    # 流式刷新最小间隔（秒）：模型吐字很快时按此节流，避免刷爆钉钉限流。
    CARD_STREAM_INTERVAL: float = 0.6
    # 卡片按钮回调 topic（钉钉固定值，SDK 的 Card_Callback_Router_Topic）
    CARD_CALLBACK_TOPIC: str = "/v1.0/card/instances/callback"

    # ── 限流 ──
    # 同一用户两次提问的最小间隔。仅用于防止误触/刷屏，取值应远小于
    # 一次问答的耗时（9B 模型通常 2-10 秒），否则会误伤正常的连续追问。
    RATE_LIMIT_PER_USER: int = 3            # 同一用户提问最小间隔 (秒)

    # ── 问答审核库（MySQL，供后端审核页读）──
    # 审核数据是「多服务写、后端页面读」的共享数据，必须存中心库而非 SQLite。
    # 写入失败不阻断问答：失败的记录进本地补推队列（outbox），后台补推。
    MYSQL_ENABLED: bool = False
    MYSQL_HOST: str = ""
    MYSQL_PORT: int = 3306
    MYSQL_USER: str = ""
    MYSQL_PASSWORD: str = ""
    MYSQL_DATABASE: str = ""
    # 审核表名（新建，与后端既有 chat_history/feedback 无关）
    MYSQL_RECORD_TABLE: str = "qa_bot_record"
    MYSQL_CONNECT_TIMEOUT: int = 5
    # 本地补推队列（未成功写入 MySQL 的暂存，仅作缓冲，不是第二真相源）
    MYSQL_OUTBOX_PATH: str = "./data/mysql_outbox.db"
    MYSQL_RETRY_INTERVAL: int = 30          # 补推间隔（秒）
    # 问答读源连接池大小 / 取连接最长等待（秒）。远程库单次建连可达数秒，
    # 并发高时靠复用而非新建；池大小应 ≥ 常见并发查询数。
    MYSQL_POOL_SIZE: int = 8
    MYSQL_POOL_TIMEOUT: int = 10
    # 问答记录**读源**：sqlite（默认，本地单机）| mysql（多副本/共享，读 qa_bot_record）。
    # 写路径始终双写（SQLite + MySQL 异步），读源切换不影响写入；MySQL 不可用时
    # 自动回退 sqlite，保证统计不断。
    QUESTION_SOURCE: str = "sqlite"

    # ── 值班排班 ──
    DUTY_ENABLED: bool = True
    # 逗号分隔的群 openConversationId，每天定时通知逐个群发送
    DUTY_NOTIFY_GROUPS: str = ""
    DUTY_NOTIFY_HOUR: int = 8
    DUTY_NOTIFY_MINUTE: int = 0
    # 容器内可能是 UTC，cron 必须显式指定时区，否则 8 点会变成 16 点
    DUTY_TIMEZONE: str = "Asia/Shanghai"
    # 可选：只允许这些 staffId 登记排班；留空 = 群内任何人可登记
    DUTY_ADMIN_STAFF_IDS: str = ""

    # ── 日报推送 ──
    # 每日凌晨定时生成日报并推送到这些群（逗号分隔 openConversationId）。
    # 留空则只生成不入群（日报仍写入日志）。
    REPORT_NOTIFY_GROUPS: str = ""

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "case_sensitive": True
    }

    def effective_max_turns(self) -> int:
        """
        会话存储轮数（兼容旧键）。

        历史事实：SESSION_MAX_HISTORY 的旧注释写的是「最大保留对话轮数」，
        默认值 10 也是按「轮」设的；只是内部实现把它当成了「消息条数」
        （所以旧行为实际只有 5 轮）。因此这里把旧值按「轮」理解、原值沿用，
        既符合旧注释/默认值的本意，也不会让老 .env 的 10 变成 5。

        新部署请直接用 SESSION_MAX_TURNS，不再依赖本兼容分支。

        Returns:
            实际使用的会话存储轮数
        """
        if self.SESSION_MAX_HISTORY:
            return max(int(self.SESSION_MAX_HISTORY), 1)
        return self.SESSION_MAX_TURNS


# 创建全局配置实例
settings = Settings()

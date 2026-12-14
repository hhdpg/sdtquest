"""钉钉智能问答机器人 — 应用启动入口。

本模块是整个应用的启动入口，负责:
1. 加载配置
2. 初始化基础设施（SQLite、ChromaDB）
3. 创建服务实例（QAService、AnalyticsService）
4. 启动 FastAPI（uvicorn）
5. 启动 DingTalk Stream（异步任务）
6. 注册定时任务（每日汇总）

典型用法:
    >>> uv run uvicorn src.main:create_app --host 0.0.0.0 --port 8000
    >>> # 或
    >>> uv run python -m src.main
"""

import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from loguru import logger

from src.config import settings
from src.shared.metrics import set_gauge


# ============================================================================
# 日志配置
# ============================================================================

def setup_logging() -> None:
    """
    配置日志系统。

    使用 loguru 配置控制台和文件输出，设置日志轮转和保留策略。
    """
    # 移除默认 handler
    logger.remove()

    # 控制台输出（带彩色格式）
    logger.add(
        sys.stderr,
        level=settings.LOG_LEVEL,
        format=(
            "<green>{time:YYYY-MM-DD HH:mm:ss}</green> | "
            "<level>{level:<8}</level> | "
            "<cyan>{module}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> | "
            "<level>{message}</level>"
        ),
        colorize=True,
    )

    # 文件输出（按天轮转）
    log_dir = Path("data/logs")
    log_dir.mkdir(parents=True, exist_ok=True)

    logger.add(
        str(log_dir / "bot_{time:YYYY-MM-DD}.log"),
        rotation="1 day",
        retention="30 days",
        compression="gz",
        level="INFO",
        format="{time:YYYY-MM-DD HH:mm:ss} | {level:<8} | {module}:{function}:{line} | {message}",
        encoding="utf-8",
    )

    logger.info("日志系统初始化完成 | level={}", settings.LOG_LEVEL)


# ============================================================================
# 基础设施初始化
# ============================================================================

def init_infrastructure() -> dict:
    """
    初始化基础设施组件。

    包括:
    - SQLite 数据库（创建表）
    - ChromaDB 向量库
    - 创建各 Repository 实例

    Returns:
        包含各基础设施实例的字典
    """
    logger.info("初始化基础设施...")

    # ── SQLite 数据库 ──
    from src.infrastructure.database import DatabaseManager

    db_manager = DatabaseManager()
    db_manager.initialize_tables()
    logger.info("SQLite 数据库初始化完成 | path={}", settings.ANALYTICS_DB_PATH)

    # ── Repository 实例 ──
    question_repo = _create_question_repo(db_manager)

    # ── Redis 集群（运行时状态外置；未启用/失败时为 None，回退内存）──
    from src.infrastructure.redis_client import create_redis_cluster

    redis_client = create_redis_cluster()

    return {
        "db_manager": db_manager,
        "question_repo": question_repo,
        "redis_client": redis_client,
    }


# ============================================================================
# 服务实例创建
# ============================================================================

async def _check_index_consistency() -> dict:
    """
    启动时校验索引与卡片是否一致。

    两重判断：
    1. 数量：向量数少于卡数 = 缺索引（旧的粗判）；
    2. 指纹：卡片内容指纹与建库时 manifest 记录不一致 = 内容改了但未重建
       （数量不变也会命中，旧逻辑发现不了）。

    只告警不阻断启动；当前 provider 不一致记为 error，非当前记 warning。
    返回各 provider 的一致性结果，供 health 接口读取。

    Returns:
        {provider: {"consistent": bool, "reason": str, "indexed": int, "cards": int}}
    """
    from pathlib import Path

    result: dict[str, dict] = {}
    try:
        from src.rag.card_loader import compute_fingerprint, load_cards, read_manifest

        cards = load_cards(Path("data/cards"))
        card_count = len(cards)
        current_fp = compute_fingerprint(cards)
    except Exception as e:
        logger.warning("索引一致性检查跳过：读取卡片失败 | error={}", str(e))
        return {}

    from src.llm.factory import collection_for
    from src.rag.store_provider import get_store_provider

    # 检索真正使用的是 **embedding provider** 的集合（对话 provider 可与之解耦），
    # 因此「当前」以 embedding provider 为准，不一致才算 error。
    current = (settings.EMBEDDING_PROVIDER or settings.LLM_PROVIDER).lower().strip()
    for provider in ("glm", "local"):
        # 按指针解析出各 provider 的当前集合名（blue-green 版本化）。
        coll = collection_for(provider)
        try:
            n = await get_store_provider().store(coll).count()
        except Exception:
            logger.warning("索引检查：{} 集合不存在或读取失败", provider)
            result[provider] = {"consistent": False, "reason": "集合不存在", "indexed": 0, "cards": card_count}
            continue

        # 清单按集合名记录（与 build_index 写入口径一致）
        manifest = read_manifest(
            Path(settings.CHROMA_PERSIST_DIR) / f"manifest_{coll}.json"
        )
        is_current = provider == current

        if n < card_count:
            # 向量数 < 卡数：必然缺索引（每卡至少 3 视图）
            reason = f"索引条数不足（{n} < 卡数 {card_count}）"
            consistent = False
        elif manifest is None:
            # 老库没有 manifest：无法按内容校验，提示重建
            reason = "缺少索引清单（无法确认是否与当前卡片一致）"
            consistent = False
        elif manifest.get("fingerprint") != current_fp:
            reason = (
                f"卡片内容已变更但索引未重建"
                f"（manifest={manifest.get('fingerprint')} 当前={current_fp}）"
            )
            consistent = False
        else:
            reason = ""
            consistent = True

        result[provider] = {
            "consistent": consistent,
            "in_use": is_current,
            "reason": reason,
            "indexed": n,
            "cards": card_count,
            "fingerprint": current_fp,
            "collection": coll,
        }

        # 指标：索引条数与卡数（按 provider），供看板发现「索引空/过期」
        set_gauge("sdt_index_vectors", n, {"provider": provider})
        set_gauge("sdt_index_cards", card_count, {"provider": provider})
        set_gauge("sdt_index_consistent", 1 if consistent else 0, {"provider": provider})

        if is_current and not consistent:
            # 当前生效 provider 不一致 → error，需立即修复
            logger.error(
                "索引与卡片不一致（当前 provider）| provider={} | reason={} | "
                "修复: make build-index provider={}",
                provider, reason, provider,
            )
        elif not is_current and not consistent:
            # 非当前 provider 未构建/不一致：只是信息提示，不影响问答
            # （当前检索配置不依赖它，如 embedding=local 时 glm 未建库属正常）
            logger.info(
                "非当前 provider 索引未就绪（不影响问答）| provider={} | "
                "如需启用: make build-index provider={}",
                provider, provider,
            )
        elif consistent:
            logger.info(
                "索引一致 | provider={} | {} 向量 / {} 卡 | fp={}",
                provider, n, card_count, current_fp,
            )

    return result


def _prime_metrics() -> None:
    """
    启动时预置核心计数器为 0，避免冷启动期间指标缺失。

    Prometheus 对「从未出现」的计数器算不出 rate/increase，告警与看板会
    在重启后到第一次流量之间出现空窗。这里按受控标签基数提前登记 0 值。
    仅登记「有限且固定的标签组合」，不引入高基数。
    """
    from src.shared.metrics import inc, register_histogram

    # 检索结果分布
    for outcome in ("confirmed", "unconfirmed", "empty", "error"):
        inc("sdt_retrieval_total", {"outcome": outcome}, 0)
    # 检索阶段故障（dense/sparse/retrieve/rank/related）：与「未命中」分开，
    # 避免误判为缺知识
    for stage in ("dense", "sparse", "retrieve", "rank", "related"):
        inc("sdt_retrieval_stage_errors_total", {"stage": stage}, 0)
    # 问答状态
    for status in ("success", "no_match", "error"):
        inc("sdt_qa_answers_total", {"status": status}, 0)
    # 问答总超时（端到端 deadline 触发）
    inc("sdt_qa_timeout_total", None, 0)
    # 未命中分型
    for reason in ("refusal", "gap", "low_relevance", "clarify"):
        inc("sdt_qa_no_match_total", {"reason": reason}, 0)
    # LLM 错误/降级
    inc("sdt_llm_errors_total", {"stage": "generate"}, 0)
    inc("sdt_llm_errors_total", {"stage": "service"}, 0)
    inc("sdt_llm_degraded_total", None, 0)
    # 精排
    for outcome in ("ok", "fallback", "error"):
        inc("sdt_rerank_total", {"outcome": outcome}, 0)
    # 生成层接地校验（命中即答案里有不可回溯的具体项）
    inc("sdt_grounding_flagged_total", None, 0)
    # 运行时状态
    for component in ("dedup", "rate_touch", "rate_read", "image"):
        inc("sdt_redis_fallback_total", {"component": component}, 0)
    for reason in ("not_ready", "full"):
        inc("sdt_bot_queue_dropped_total", {"reason": reason}, 0)
    # 耗时直方图：登记空桶（不 observe 0，避免污染分位数）
    register_histogram("sdt_qa_seconds")
    register_histogram("sdt_retrieval_seconds")
    register_histogram("sdt_rerank_seconds", {"mode": settings.RERANKER_MODE or "off"})


def _create_question_repo(db_manager):
    """
    按 QUESTION_SOURCE 组装问答仓储。

    - sqlite（默认）：本地单机，行为与改造前一致。
    - mysql：读 qa_bot_record（多副本共享）。MySQL 未启用或连通性探测
      失败时**自动回退 sqlite**，保证日报/看板/洞察不因读源故障而空白。

    Args:
        db_manager: SQLite 管理器（sqlite 源与回退都依赖它）

    Returns:
        实现了 QuestionRepository 接口的实例
    """
    from src.infrastructure.repositories.question_repo import SQLiteQuestionRepository

    source = (settings.QUESTION_SOURCE or "sqlite").strip().lower()
    if source == "mysql":
        if not settings.MYSQL_ENABLED:
            logger.warning("QUESTION_SOURCE=mysql 但 MYSQL_ENABLED=false，回退 sqlite")
            return SQLiteQuestionRepository(db_manager=db_manager)
        try:
            from src.infrastructure.repositories.mysql_question_repo import (
                MySQLQuestionRepository,
                warmup,
            )

            repo = MySQLQuestionRepository()
            # 预热连接池：首次 TCP 握手到远程库可达数秒。启动阶段同步预热，
            # 保证服务 ready 时池里已有连接，首个请求不必付建连代价。
            # 预热满池（池大小），并发请求都能复用而非竞相建连。
            warmup(settings.MYSQL_POOL_SIZE)
            logger.info("问答仓储：MySQL（读 qa_bot_record，连接池已预热）")
            return repo
        except Exception as e:
            logger.warning(
                "MySQL 问答读源不可用，回退 sqlite | error={}", str(e)
            )
            return SQLiteQuestionRepository(db_manager=db_manager)

    logger.info("问答仓储：SQLite（读 question_records）")
    return SQLiteQuestionRepository(db_manager=db_manager)


def _warmup_reranker(retriever) -> None:
    """
    启动阶段预热精排器（仅 shadow/on）。

    on/shadow 下首问若现加载 ONNX 会多 1s+；这里提前建实例并跑一次打分，
    把模型加载移到启动。任何异常只告警不阻断——on 失败会自动回退规则，
    绝不能因为精排不可用让服务起不来。

    Args:
        retriever: HybridRetriever 实例（复用其缓存的精排器与全库加载）
    """
    mode = (settings.RERANKER_MODE or "off").strip().lower()
    if mode not in ("shadow", "on"):
        logger.info("精排未启用 | mode={}", mode)
        return
    try:
        # 同步建实例并触发模型加载（OnnxReranker._ensure_loaded 是阻塞读盘，
        # 放在启动阶段正合适；此处已处事件循环中，不能用 run_until_complete）。
        reranker = retriever._get_reranker()
        ensure = getattr(reranker, "_ensure_loaded", None)
        if callable(ensure):
            ensure()
        logger.info(
            "精排预热完成 | mode={} | backend={}",
            mode, settings.RERANKER_BACKEND,
        )
    except Exception as e:
        logger.warning(
            "精排预热失败，on 模式下将回退规则 | mode={} | backend={} | error={}",
            mode, settings.RERANKER_BACKEND, str(e) or e.__class__.__name__,
        )


def create_services(infra: dict) -> dict:
    """
    创建业务服务实例。

    包括:
    - LLM 客户端
    - RAG 管道
    - QAService
    - AnalyticsService

    Args:
        infra: 基础设施实例字典

    Returns:
        包含各服务实例的字典
    """
    logger.info("创建业务服务...")

    # ── LLM 供应商管理器（本地 Ollama / 远程 GLM 可切换）──
    from src.llm.factory import LLMProviderManager

    provider_manager = LLMProviderManager()
    llm_client = provider_manager.llm
    logger.info(
        "LLM 供应商初始化完成 | provider={} | model={}",
        provider_manager.current, provider_manager.bundle.model,
    )

    # ── Embedding 服务（与当前 provider 配套）──
    embedding_service = provider_manager.embedding
    logger.info("Embedding 服务初始化完成 | collection={}", provider_manager.collection)

    # ── RAG 管道（注入 manager，使检索随 provider 切换）──
    from src.rag.pipeline import RAGPipeline
    from src.rag.retriever import HybridRetriever

    retriever = HybridRetriever(provider_manager=provider_manager)
    # 精排预热：RERANKER_MODE=on/shadow 时首问若现加载 ONNX（561MB）会多 1s 以上。
    # 启动即建实例并触发一次打分，把模型加载挪到启动阶段；模型缺失也不阻断启动
    # （on 会自动回退规则），但显式告警，避免线上长期「以为开了精排其实没开」。
    _warmup_reranker(retriever)
    # ContextAssembler 也需要 manager：GLM 窗口大，上下文长度预算不同
    from src.rag.context import ContextAssembler

    rag_pipeline = RAGPipeline(
        retriever=retriever,
        context_assembler=ContextAssembler(provider_manager=provider_manager),
    )
    logger.info("RAG 管道初始化完成")

    # ── 问题分类器 ──
    from src.analyzer.classifier import QuestionClassifier

    classifier = QuestionClassifier()
    logger.info("问题分类器初始化完成")

    # ── QAService ──
    from src.services.qa_service import QAService

    qa_service = QAService(
        llm=llm_client,
        rag_pipeline=rag_pipeline,
        question_repo=infra["question_repo"],
        classifier=classifier,  # 注入问题分类器
        session_manager=None,  # 会话管理器待 Bot 模块完成后注入
        provider_manager=provider_manager,
    )
    logger.info("QAService 初始化完成")

    # ── AnalyticsService ──
    from src.services.analytics_service import AnalyticsService

    analytics_service = AnalyticsService(
        question_repo=infra["question_repo"],
    )
    logger.info("AnalyticsService 初始化完成")
    # ── DutyService（值班排班，表在 init_infrastructure 中已建好）──
    from src.services.duty_service import DutyService

    duty_service = DutyService(db_manager=infra["db_manager"])
    logger.info("DutyService 初始化完成")

    # ── VisionService（截图识别；内部固定走 GLM 视觉模型）──
    from src.services.vision_service import VisionService

    vision_service = VisionService()
    logger.info("VisionService 初始化完成 | enabled={}", vision_service.enabled)

    # ── EvolutionService（自我进化洞察）──
    from src.services.evolution_service import EvolutionService

    # 注入 embedding（语义聚类）与卡目录（疑似已有卡旁证）。
    # 两者都只用于「出报告时的归类与提示」，失败会自动回退，不影响定时任务。
    evolution_service = EvolutionService(
        question_repo=infra["question_repo"],
        embedding_service=embedding_service,
        cards_dir=Path("data/cards"),
    )
    logger.info("EvolutionService 初始化完成")

    # ── DraftService（补卡骨架草稿 → 审核队列）──
    from src.infrastructure.review_queue import ReviewQueue
    from src.services.draft_service import DraftService

    review_queue = ReviewQueue(settings.REVIEW_QUEUE_DB_PATH)
    draft_service = DraftService(
        review_queue=review_queue,
        cards_dir="data/cards",
        embedding_service=embedding_service,
        # 与 QAService 一致：注入 manager，每次取当前 provider 的客户端。
        # 若传启动时的固定实例，/api/llm/switch 后补卡链路仍打旧模型，
        # 且失败会被静默兜底，运营很难发现。
        provider_manager=provider_manager,
    )
    logger.info("DraftService 初始化完成 | queue={}", settings.REVIEW_QUEUE_DB_PATH)

    return {
        "llm_client": llm_client,
        "provider_manager": provider_manager,
        "embedding_service": embedding_service,
        "rag_pipeline": rag_pipeline,
        "qa_service": qa_service,
        "analytics_service": analytics_service,
        "duty_service": duty_service,
        "vision_service": vision_service,
        "evolution_service": evolution_service,
        "review_queue": review_queue,
        "draft_service": draft_service,
        "retriever": retriever,
    }


# ============================================================================
# DingTalk Bot 启动
# ============================================================================

async def start_dingtalk_bot(services: dict, infra: dict) -> tuple[object | None, asyncio.Task | None]:
    """
    启动钉钉机器人（如果配置了凭证）。

    在后台异步任务中运行 Stream 连接。

    Args:
        services: 服务实例字典
        infra: 基础设施实例字典

    Returns:
        (BotRouter 实例, 后台任务) 元组；启动失败时对应位置为 None
    """
    # 检查是否配置了钉钉凭证
    if not settings.DINGTALK_APP_KEY or not settings.DINGTALK_APP_SECRET:
        logger.warning("钉钉凭证未配置，跳过机器人启动")
        return None, None

    try:
        from src.bot.handler import BotHandler
        from src.bot.router import BotRouter
        from src.bot.sender import DingTalkMessageSender
        from src.bot.session import SessionManager
        from src.infrastructure.external.dingtalk_client import DingTalkClient

        # ── 创建 Bot 组件 ──
        dingtalk_client = DingTalkClient()
        sender = DingTalkMessageSender(client=dingtalk_client)

        # 会话与运行时状态：有 Redis 走集群（多副本共享），否则内存
        redis_client = infra.get("redis_client")
        session_manager = SessionManager(redis_client=redis_client)

        # 注入 SessionManager 到 QAService
        services["qa_service"].session_manager = session_manager

        # ── 创建 BotHandler ──
        from src.services.duty_service import split_ids
        from src.bot.runtime_state import ImageContextCache, MessageDeduper, RateLimiter
        from src.bot.card_client import CardClient

        # 互动卡片：流式 + 👍/👎 按钮；未启用/初始化失败时为 None，回退 markdown
        card_client = None
        if settings.CARD_ENABLED:
            try:
                card_client = CardClient(dingtalk=dingtalk_client)
                # 跨副本/重启时进程内缓存为空：按 record_id 回库取正文，
                # 避免「已提交」态把卡片正文刷没。仓储为同步查询，包一层即可。
                repo = services["qa_service"].question_repo

                def _load_answer_body(record_id: str) -> str:
                    found = repo.find_by_id(record_id)
                    if not found:
                        return ""
                    _q, ans = found
                    return ans.text or ""

                card_client.answer_loader = _load_answer_body
            except Exception as e:
                logger.warning("卡片客户端初始化失败，回退 markdown 回复 | error={}", str(e))

        rate_limit_seconds = settings.RATE_LIMIT_PER_USER
        handler = BotHandler(
            qa_service=services["qa_service"],
            sender=sender,
            session_manager=session_manager,
            rate_limit_seconds=rate_limit_seconds,
            duty_service=services.get("duty_service"),
            duty_admin_ids=split_ids(settings.DUTY_ADMIN_STAFF_IDS),
            vision_service=services.get("vision_service"),
            deduper=MessageDeduper(redis_client=redis_client),
            rate_limiter=RateLimiter(redis_client=redis_client, interval_seconds=rate_limit_seconds),
            image_cache=ImageContextCache(redis_client=redis_client),
            card_client=card_client,
            draft_service=services.get("draft_service"),
        )

        # 定时值班通知需要发送器，写回 services 供 setup_scheduler 使用
        services["sender"] = sender

        # 日报推送：征用同一发送器与目标群，注入 AnalyticsService
        from src.services.duty_service import split_ids as _split

        analytics_service = services.get("analytics_service")
        if analytics_service is not None:
            report_groups = _split(settings.REPORT_NOTIFY_GROUPS)
            analytics_service.sender = sender
            analytics_service.report_groups = report_groups
            if report_groups:
                logger.info("日报推送已启用 | groups={}", len(report_groups))

        # ── 创建 BotRouter ──
        bot_router = BotRouter(
            handler=handler,
            client=dingtalk_client,
        )

        # 启动 Stream：start() 内部起守护线程跑 SDK 连接，随即返回。
        # 真正的连接生命周期在守护线程里（SDK start_forever 自带重连）。
        bot_task = asyncio.create_task(bot_router.start())

        def _on_bot_task_done(task: asyncio.Task) -> None:
            """Bot 启动任务完成回调，捕获并记录异常，避免静默吞掉错误"""
            if task.cancelled():
                logger.info("钉钉机器人启动任务已取消")
            elif task.exception() is not None:
                logger.error(
                    "钉钉机器人启动失败 | error={}",
                    task.exception(),
                )
            else:
                logger.info("钉钉机器人连接已在守护线程运行")

        bot_task.add_done_callback(_on_bot_task_done)
        logger.info("钉钉机器人已在后台启动")

        return bot_router, bot_task

    except ImportError as e:
        logger.warning("钉钉相关依赖未安装，跳过机器人启动: {}", e)
        return None, None
    except Exception as e:
        logger.error("钉钉机器人启动失败: {}", e)
        return None, None


# ============================================================================
# 定时任务
# ============================================================================

def setup_scheduler(services: dict) -> object | None:
    """
    设置定时任务（每日汇总）。

    使用 APScheduler 在每日凌晨 2:00 执行日报生成和保存。

    Args:
        services: 服务实例字典

    Returns:
        Scheduler 实例（如果设置成功），否则返回 None
    """
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler

        scheduler = AsyncIOScheduler()

        # 每日凌晨 2:00 生成日报；配置了推送群时同时推送到群
        scheduler.add_job(
            services["analytics_service"].generate_daily_report,
            "cron",
            hour=2,
            minute=0,
            kwargs={
                "days": 1,
                "push_to_dingtalk": bool(
                    getattr(services.get("analytics_service"), "report_groups", None)
                ),
            },
            id="daily_report",
            name="每日日报生成",
            replace_existing=True,
        )

        # 每日凌晨 2:30 保存汇总数据
        scheduler.add_job(
            services["analytics_service"].save_daily_summary,
            "cron",
            hour=2,
            minute=30,
            kwargs={"days": 1},
            id="daily_summary",
            name="每日汇总保存",
            replace_existing=True,
        )

        # 每日定时推送值班通知（默认 8:00，含周末）
        if settings.DUTY_ENABLED and services.get("sender") and services.get("duty_service"):
            from src.services.duty_service import notify_duty_roster, split_ids

            scheduler.add_job(
                notify_duty_roster,
                "cron",
                hour=settings.DUTY_NOTIFY_HOUR,
                minute=settings.DUTY_NOTIFY_MINUTE,
                timezone=settings.DUTY_TIMEZONE,
                kwargs={
                    "duty_service": services["duty_service"],
                    "sender": services["sender"],
                    "group_ids": split_ids(settings.DUTY_NOTIFY_GROUPS),
                },
                id="duty_notify",
                name="每日值班通知",
                replace_existing=True,
            )
            logger.info(
                "值班通知任务已注册 | time={:02d}:{:02d} | tz={}",
                settings.DUTY_NOTIFY_HOUR,
                settings.DUTY_NOTIFY_MINUTE,
                settings.DUTY_TIMEZONE,
            )
        else:
            logger.warning("值班通知未启用：DUTY_ENABLED 关闭或发送器/值班服务缺失")

        # ── 每日凌晨 3:00 自我进化洞察（未命中分型 + 洞察报告）──
        if services.get("evolution_service"):
            from src.services.duty_service import split_ids

            scheduler.add_job(
                _run_evolution_insight,
                "cron",
                hour=3,
                minute=0,
                timezone=settings.DUTY_TIMEZONE,
                kwargs={
                    "evolution_service": services["evolution_service"],
                    "sender": services.get("sender"),
                    "group_ids": split_ids(settings.DUTY_NOTIFY_GROUPS),
                    "draft_service": services.get("draft_service"),
                },
                id="evolution_insight",
                name="每日自我进化洞察",
                replace_existing=True,
            )
            logger.info("自我进化洞察任务已注册 | time=03:00")

        # 审核库补推：MySQL 写入失败的记录在 outbox，定时补推到 MySQL
        if settings.MYSQL_ENABLED:
            from src.infrastructure.qa_audit_store import get_record_store

            scheduler.add_job(
                get_record_store().flush_outbox,
                "interval",
                seconds=settings.MYSQL_RETRY_INTERVAL,
                id="mysql_outbox_flush",
                name="审核库补推",
                replace_existing=True,
            )
            logger.info(
                "审核库补推任务已注册 | interval={}s", settings.MYSQL_RETRY_INTERVAL
            )

        scheduler.start()
        logger.info("定时任务调度器启动完成")

        return scheduler

    except ImportError:
        logger.warning("APScheduler 未安装，定时任务未启用")
        return None
    except Exception as e:
        logger.error("定时任务设置失败: {}", e)
        return None


async def _run_evolution_insight(
    evolution_service,
    sender,
    group_ids: list[str],
    draft_service=None,
) -> None:
    """
    生成并推送夜间洞察报告（定时任务入口）。

    只推送到配置了的值班通知群；未配置时仅写日志，不打扰。

    Args:
        evolution_service: 洞察服务
        sender: DingTalkMessageSender（可为空）
        group_ids: 目标群 ID 列表
        draft_service: 可选，洞察后据未命中生成补卡草稿
    """
    try:
        # 放到线程里跑：build_insight_report 内部的语义聚类用 asyncio.run
        # 获取 embedding 向量，若直接在 AsyncIOScheduler 的事件循环里调用
        # 会报「cannot be called from a running event loop」而退回粗聚类。
        # 线程内没有运行中的循环，asyncio.run 可正常工作，也不阻塞事件循环。
        report = await asyncio.to_thread(
            evolution_service.build_insight_report, 1,
        )
    except Exception as e:
        logger.error("洞察报告生成失败 | error={}", str(e))
        return

    logger.info("洞察报告已生成 | chars={}", len(report))

    if not sender or not group_ids:
        logger.info("洞察报告未推送：未配置群或发送器（报告已写入日志）")
        logger.debug("洞察报告内容:\n{}", report)
        return

    for group_id in group_ids:
        try:
            await sender.send_markdown(
                conversation_id=group_id,
                title="知识库洞察",
                text=report,
            )
        except Exception as e:
            logger.error("洞察报告推送失败 | group={} | error={}", group_id[:20], str(e))

    # 洞察之后接：把高频未命中问题转成骨架草稿进审核队列，并推「待审」提醒。
    # 放下一步而不是耦合进报告，是为了让「只出报告」也能单独失败不影响草稿。
    if draft_service is not None:
        await _generate_drafts(draft_service, evolution_service, sender, group_ids)


async def _generate_drafts(
    draft_service,
    evolution_service,
    sender,
    group_ids: list[str],
) -> None:
    """
    从近 1 天未命中问题生成骨架草稿，并推送「待审提醒」。

    只把问题清单交给 DraftService；草稿正文由人工在看板补全。
    推送只报数量与高频问题，**不推 YAML 正文**——群消息不适合承载编辑。

    Args:
        draft_service: DraftService 实例
        evolution_service: 取未命中问题清单
        sender: 钉钉发送器（可为空）
        group_ids: 目标群 ID 列表
    """
    try:
        repo = evolution_service.question_repo
        items: list[dict] = []
        # 来源①：未命中（gap / low_relevance 是需要补/改知识的；refusal 是调提示词）
        for reason in ("gap", "low_relevance"):
            items.extend(repo.list_no_match(days=1, limit=30, reason=reason))
        # 来源②：用户点「没解决」的反馈。这类 status 可能是 success（答了但没用），
        # 不会被 list_no_match 取到，必须单独并入——是「答得不好」最主要的信号。
        try:
            items.extend(repo.list_useless_feedback(days=1, limit=30))
        except Exception as e:
            logger.warning("读取无用反馈失败（不影响未命中来源） | error={}", str(e))

        # 按问题聚合频次（同一问题多条记录合并），高频优先
        counter: dict[str, int] = {}
        for it in items:
            q = (it.get("question") or "").strip()
            if q:
                counter[q] = counter.get(q, 0) + 1
        ranked = [
            {"question": q, "count": n, "no_match_reason": "gap"}
            for q, n in sorted(counter.items(), key=lambda x: x[1], reverse=True)
        ]
        # DraftService.generate 内部会：与待审草稿相似则合并、与老卡相似则预判 amend
        created = await draft_service.generate(ranked)
    except Exception as e:
        logger.error("补卡草稿生成失败 | error={}", str(e))
        return

    logger.info("补卡草稿任务完成 | 新增={}", created)
    if created == 0 and not sender:
        return

    stats = draft_service.review_queue.stats()
    top = ranked[:5]
    lines = [
        "### 补卡待审提醒",
        f"- 今日新增草稿：**{created}** 条",
        f"- 队列待审合计：**{stats.get('pending', 0)}** 条"
        f"（已通过 {stats.get('approved', 0)} / 已拒绝 {stats.get('rejected', 0)}）",
    ]
    if top:
        lines.append("- 高频未命中：")
        lines.extend(f"  - {it['question'][:40]}（{it['count']} 次）" for it in top)
    lines.append("\n请打开运营看板 →「补卡待审」页补全并审核。")
    text = "\n".join(lines)

    if not sender or not group_ids:
        logger.info("补卡待审提醒未推送：未配置群或发送器（内容写入日志）")
        logger.debug("{}", text)
        return
    for group_id in group_ids:
        try:
            await sender.send_markdown(
                conversation_id=group_id, title="补卡待审提醒", text=text,
            )
        except Exception as e:
            logger.error("补卡待审提醒推送失败 | group={} | error={}", group_id[:20], str(e))


# ============================================================================
# 应用生命周期
# ============================================================================

@asynccontextmanager
async def lifespan(app):
    """
    应用生命周期管理。

    启动时:
    - 配置日志
    - 初始化基础设施
    - 创建服务实例
    - 启动钉钉机器人
    - 设置定时任务

    关闭时:
    - 关闭钉钉机器人
    - 关闭数据库连接
    """
    # ── 启动阶段 ──
    logger.info("🚀 启动钉钉智能问答机器人...")
    logger.info("环境: {}", settings.APP_ENV)
    logger.info("日志级别: {}", settings.LOG_LEVEL)

    # 初始化基础设施
    infra = init_infrastructure()

    # 记录启动时代码版本，并（仅开发环境）启动代码变更看门狗
    from src.shared import code_version

    started = code_version.mark_started(".")
    logger.info("代码版本 | version={} | auto_restart={}",
                started.get("version"), started.get("auto_restart"))

    # 有效检索配置：把 config.py（向量阈值）与 retrieval.yaml（规则阈值）
    # 的生效值与来源一次性打出来。阈值常被 .env 覆盖，不显式提示时
    # 「以为改的是 0.48、线上其实是 0.52」这类问题只能靠猜。
    from src.shared.effective_config import describe_overrides, effective_retrieval_config

    eff = effective_retrieval_config()
    logger.info(
        "检索配置 | file={} | version={} | supported={} | keyword_score={}",
        eff["file"]["path"], eff["file"]["version"],
        eff["file"]["supported_versions"], eff["keyword_layer"].get("threshold", "?"),
    )
    if not eff["file"]["ok"]:
        logger.warning(
            "检索配置版本不受支持或读取失败 | version={} | error={}",
            eff["file"]["version"], eff["file"]["error"] or "版本不在支持列表",
        )
    for line in describe_overrides(eff):
        logger.warning("阈值被环境覆盖 | {}", line)
    restart_task = None
    if code_version.should_auto_restart():
        restart_task = asyncio.create_task(
            code_version.watch_and_restart(
                ".", interval=settings.APP_AUTO_RESTART_INTERVAL,
            ),
            name="code-auto-restart",
        )

    # 索引一致性检查（卡片与向量集合是否同步，不同步仅告警不阻断）
    index_status = await _check_index_consistency()

    # 预置核心指标为 0：Prometheus 的 rate()/increase() 对「尚未出现」的
    # 指标算不出值，若等第一次流量才产生，冷启动期间告警会漏报。这里把
    # 计数器提前登记为 0，让 /metrics 从一开始就有完整结构（看板/告警可见）。
    _prime_metrics()

    # 创建服务
    services = create_services(infra)

    # 启动钉钉机器人
    bot_router, bot_task = await start_dingtalk_bot(services, infra)

    # 设置定时任务
    scheduler = setup_scheduler(services)

    # 将服务和组件注入到 app.state
    app.state.qa_service = services["qa_service"]
    app.state.analytics_service = services["analytics_service"]
    app.state.provider_manager = services["provider_manager"]
    app.state.bot_router = bot_router
    app.state.bot_task = bot_task
    app.state.session_manager = getattr(services["qa_service"], "session_manager", None)
    app.state.infra = infra
    app.state.services = services
    app.state.index_status = index_status
    app.state.scheduler = scheduler

    logger.info("✅ 应用启动完成")

    yield

    # ── 关闭阶段 ──
    logger.info("🛑 正在关闭应用...")

    if restart_task is not None:
        restart_task.cancel()

    # 关闭钉钉机器人：stop() 会先停后台 worker，再通知连接线程收尾
    if bot_router is not None:
        await bot_router.stop()

    # 启动任务（bot_task）只负责起守护线程，通常早已完成；这里只兜底等待。
    if bot_task is not None and not bot_task.done():
        try:
            await asyncio.wait_for(bot_task, timeout=5.0)
        except asyncio.CancelledError:
            logger.info("钉钉机器人启动任务已取消")
        except asyncio.TimeoutError:
            logger.warning("钉钉机器人启动任务未在 5s 内结束")
        except Exception as e:
            logger.debug("等待 bot 任务结束 | result={}", type(e).__name__)

    # 关闭调度器
    if scheduler is not None:
        scheduler.shutdown(wait=False)

    # 关闭数据库连接
    db_manager = infra.get("db_manager")
    if db_manager is not None:
        db_manager.close()

    # 关闭 Redis
    from src.infrastructure.redis_client import close_redis_cluster

    await close_redis_cluster(infra.get("redis_client"))

    logger.info("应用已关闭")


# ============================================================================
# FastAPI 应用工厂
# ============================================================================

def create_app():
    """
    创建 FastAPI 应用实例（工厂函数）。

    用于 uvicorn 启动:
        uv run uvicorn src.main:create_app --factory

    Returns:
        配置完成的 FastAPI 应用实例
    """
    # 配置日志
    setup_logging()

    # 创建 FastAPI 应用
    from src.api.app import create_fastapi_app

    app = create_fastapi_app()

    # 设置生命周期钩子
    app.router.lifespan_context = lifespan

    return app


# ============================================================================
# 直接运行入口
# ============================================================================

def main() -> None:
    """
    主函数，直接运行应用。

    使用 uvicorn 启动应用:
        uv run python -m src.main
    """
    # 配置日志
    setup_logging()

    # 确保数据目录存在
    Path("data").mkdir(exist_ok=True)
    Path("data/logs").mkdir(parents=True, exist_ok=True)

    logger.info("🚀 启动钉钉智能问答机器人...")
    logger.info("环境: {}", settings.APP_ENV)
    logger.info("日志级别: {}", settings.LOG_LEVEL)

    # 启动 uvicorn
    uvicorn.run(
        "src.main:create_app",
        host="0.0.0.0",
        port=8000,
        reload=settings.APP_ENV == "development",
        factory=True,
    )


if __name__ == "__main__":
    main()

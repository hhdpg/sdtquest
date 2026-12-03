"""钉钉智能问答机器人 — 应用启动入口。

本模块是整个应用的启动入口，负责:
1. 加载配置
2. 初始化基础设施（SQLite、ChromaDB）
3. 创建服务实例（QAService、KnowledgeService、AnalyticsService）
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
    from src.infrastructure.repositories.knowledge_repo import SQLiteKnowledgeRepository
    from src.infrastructure.repositories.question_repo import SQLiteQuestionRepository

    question_repo = SQLiteQuestionRepository(db_manager=db_manager)
    knowledge_repo = SQLiteKnowledgeRepository(db_manager=db_manager)

    # ── ChromaDB 向量库 ──
    from src.rag.vectorstore import ChromaVectorStore

    vectorstore = ChromaVectorStore()
    logger.info("ChromaDB 初始化完成 | persist_dir={}", settings.CHROMA_PERSIST_DIR)

    # ── Redis 集群（运行时状态外置；未启用/失败时为 None，回退内存）──
    from src.infrastructure.redis_client import create_redis_cluster

    redis_client = create_redis_cluster()

    return {
        "db_manager": db_manager,
        "question_repo": question_repo,
        "knowledge_repo": knowledge_repo,
        "vectorstore": vectorstore,
        "redis_client": redis_client,
    }


# ============================================================================
# 服务实例创建
# ============================================================================

async def _check_index_consistency() -> None:
    """
    启动时检查卡片文件数与各 provider 向量集合数是否一致。

    卡片变更后若忘记重建索引，会出现「库里没资料」的假未命中。
    这里只告警不阻断启动：当前 provider 缺卡才严重，非当前 provider
    缺卡仅提示（切换 provider 前需补建）。
    """
    from pathlib import Path

    try:
        card_count = len(list(Path("data/cards").rglob("*.yaml")))
    except Exception as e:
        logger.warning("索引一致性检查跳过：读取卡片失败 | error={}", str(e))
        return

    from src.llm.factory import collection_for
    from src.rag.vectorstore import ChromaVectorStore

    current = settings.LLM_PROVIDER
    for provider in ("glm", "local"):
        try:
            vs = ChromaVectorStore(
                collection_name=collection_for(provider),
                persist_dir=settings.CHROMA_PERSIST_DIR,
            )
            n = await vs.count()
        except Exception:
            logger.warning("索引检查：{} 集合不存在或读取失败", provider)
            continue
        # 多视角索引下一卡多向量（qa/summary/detail…），向量数必然 ≥ 卡数。
        # 旧单向量时代是「卡数 == 向量数」，这里不能再按相等判断，否则每次
        # 启动都会误报「索引未同步」。只有向量数少于卡数才是真正的缺索引。
        if n < card_count:
            msg = "卡片 {} 张 > {} 集合 {} 条，索引可能缺失（差 {} 条）"
            args = (card_count, provider, n, card_count - n)
            if provider == current:
                logger.error("索引缺失（当前 provider）| " + msg, *args)
            else:
                logger.warning("索引缺失（非当前 provider）| " + msg, *args)
        else:
            logger.info("索引正常 | provider={} | {} 向量 / {} 卡", provider, n, card_count)


def create_services(infra: dict) -> dict:
    """
    创建业务服务实例。

    包括:
    - LLM 客户端
    - RAG 管道
    - QAService
    - KnowledgeService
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

    # ── KnowledgeService ──
    from src.services.knowledge_service import KnowledgeService

    knowledge_service = KnowledgeService(
        vectorstore=infra["vectorstore"],
        llm=llm_client,
        knowledge_repo=infra["knowledge_repo"],
        embedding=embedding_service,
    )
    logger.info("KnowledgeService 初始化完成")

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

    evolution_service = EvolutionService(question_repo=infra["question_repo"])
    logger.info("EvolutionService 初始化完成")

    return {
        "llm_client": llm_client,
        "provider_manager": provider_manager,
        "embedding_service": embedding_service,
        "rag_pipeline": rag_pipeline,
        "qa_service": qa_service,
        "knowledge_service": knowledge_service,
        "analytics_service": analytics_service,
        "duty_service": duty_service,
        "vision_service": vision_service,
        "evolution_service": evolution_service,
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

        # 在后台任务中启动 Stream 连接
        bot_task = asyncio.create_task(bot_router.start())

        def _on_bot_task_done(task: asyncio.Task) -> None:
            """Bot 后台任务完成回调，捕获并记录异常，避免静默吞掉错误"""
            if task.cancelled():
                logger.info("钉钉机器人任务已取消")
            elif task.exception() is not None:
                logger.error(
                    "钉钉机器人后台任务异常 | error={}",
                    task.exception(),
                )
            else:
                logger.warning("钉钉机器人 Stream 任务已结束（非预期）")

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
                },
                id="evolution_insight",
                name="每日自我进化洞察",
                replace_existing=True,
            )
            logger.info("自我进化洞察任务已注册 | time=03:00")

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
) -> None:
    """
    生成并推送夜间洞察报告（定时任务入口）。

    只推送到配置了的值班通知群；未配置时仅写日志，不打扰。

    Args:
        evolution_service: 洞察服务
        sender: DingTalkMessageSender（可为空）
        group_ids: 目标群 ID 列表
    """
    try:
        report = evolution_service.build_insight_report(days=1)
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

    # 索引一致性检查（卡片与向量集合是否同步，不同步仅告警不阻断）
    await _check_index_consistency()

    # 创建服务
    services = create_services(infra)

    # 启动钉钉机器人
    bot_router, bot_task = await start_dingtalk_bot(services, infra)

    # 设置定时任务
    scheduler = setup_scheduler(services)

    # 将服务和组件注入到 app.state
    app.state.qa_service = services["qa_service"]
    app.state.knowledge_service = services["knowledge_service"]
    app.state.analytics_service = services["analytics_service"]
    app.state.provider_manager = services["provider_manager"]
    app.state.bot_router = bot_router
    app.state.bot_task = bot_task
    app.state.session_manager = getattr(services["qa_service"], "session_manager", None)
    app.state.infra = infra
    app.state.services = services
    app.state.scheduler = scheduler

    logger.info("✅ 应用启动完成")

    yield

    # ── 关闭阶段 ──
    logger.info("🛑 正在关闭应用...")

    # 关闭钉钉机器人
    if bot_router is not None:
        await bot_router.stop()

    # 等待 bot 后台任务结束。SDK 的 start() 内部是 while True 重连循环，
    # 仅置 _running=False 不会让它退出，需取消任务（取消会被 _reconnect_loop 捕获）。
    if bot_task is not None:
        await asyncio.sleep(0)  # 给 _running=False 一次生效机会
        if not bot_task.done():
            bot_task.cancel()
        try:
            await asyncio.wait_for(bot_task, timeout=5.0)
        except asyncio.CancelledError:
            logger.info("钉钉机器人任务已取消")
        except asyncio.TimeoutError:
            logger.warning("钉钉机器人任务未在 5s 内结束")
        except Exception as e:
            # 异常已由 done_callback 记录，此处忽略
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


# 创建应用实例（兼容旧的启动方式）
app = create_app()


if __name__ == "__main__":
    main()

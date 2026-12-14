"""健康检查路由模块。

提供系统健康检查接口，用于监控和负载均衡器探测服务状态。
"""

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse
from loguru import logger

from src.config import settings
from src.shared.metrics import render_prometheus

router = APIRouter(tags=["health"])


@router.get("/metrics", summary="Prometheus 指标", response_class=PlainTextResponse)
async def metrics() -> PlainTextResponse:
    """
    Prometheus 文本格式指标端点。

    暴露检索/问答/LLM/索引/Redis 回退等运行时指标，供 Prometheus 抓取。
    指标为进程内聚合，重启清零（需要跨重启保留时由 Prometheus 侧持久化）。

    Returns:
        Prometheus 文本格式响应
    """
    return PlainTextResponse(
        render_prometheus(),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )



@router.get("/health", summary="健康检查")
async def health_check() -> dict[str, str]:
    """
    健康检查接口。

    返回系统状态，用于负载均衡器或监控系统探测服务是否存活。

    Returns:
        包含状态信息的字典:
        - status: 服务状态（"ok" 表示正常）
        - environment: 运行环境
        - version: 服务版本
    """
    logger.debug("健康检查请求")
    return {
        "status": "ok",
        "environment": settings.APP_ENV,
        "version": "0.1.0",
    }


@router.get("/health/detailed", summary="详细健康检查")
async def detailed_health_check(request: Request) -> dict:
    """
    详细健康检查接口。

    返回更详细的系统状态信息，包括各组件状态。

    Returns:
        详细状态信息字典
    """
    # 以运行时当前 provider 为准（可能已被 /api/llm/switch 切换），
    # 避免把未启用的服务（如本地 Ollama）判为故障。
    manager = getattr(request.app.state, "provider_manager", None)
    provider = manager.current if manager is not None else settings.LLM_PROVIDER

    checks = {
        "app": _check_app(),
        "database": _check_database(),
        "chromadb": _check_chromadb(),
        "llm": await _check_llm(provider),
    }

    # Redis 为可选组件：仅在启用时纳入健康判定
    infra = getattr(request.app.state, "infra", None) or {}
    redis_client = infra.get("redis_client") if hasattr(infra, "get") else None
    if settings.REDIS_ENABLED:
        checks["redis"] = await _check_redis(redis_client)

    # 索引一致性：当前 embedding 索引与卡片内容不一致时标记为 degraded
    # 「当前」按 embedding provider（检索实际用的集合），与对话 provider 解耦。
    index_status = getattr(request.app.state, "index_status", None) or {}
    if index_status:
        cur_provider = (
            getattr(manager, "embedding_provider", None)
            or settings.EMBEDDING_PROVIDER or settings.LLM_PROVIDER
        ).lower().strip()
        cur = index_status.get(cur_provider)
        if cur is not None:
            checks["index"] = {
                "status": "ok" if cur.get("consistent") else "degraded",
                "provider": cur_provider,
                "indexed": cur.get("indexed", 0),
                "cards": cur.get("cards", 0),
                "reason": cur.get("reason", ""),
            }

    # 总体状态：所有组件都正常时为 "ok"，否则为 "degraded"
    all_ok = all(c["status"] == "ok" for c in checks.values())

    return {
        "status": "ok" if all_ok else "degraded",
        "environment": settings.APP_ENV,
        "version": "0.1.0",
        "components": checks,
        "code": _code_version_info(),
        "retrieval_config": _retrieval_config_info(),
    }


def _retrieval_config_info() -> dict:
    """
    当前生效的检索配置（向量阈值 + 规则阈值 + 配置文件版本）。

    阈值可能被 .env 覆盖，这里如实展示生效值与默认值，便于排查
    「改了配置没生效 / 生效的不是我以为的值」。

    Returns:
        与 src.shared.effective_config.effective_retrieval_config 同构；
        计算失败时返回 {"error": ...}，不影响健康检查主体
    """
    try:
        from src.shared.effective_config import effective_retrieval_config

        return effective_retrieval_config()
    except Exception as e:  # 展示层绝不拖垮健康检查
        return {"error": str(e)}


def _code_version_info() -> dict[str, object]:
    """
    启动时代码版本与当前源码版本（用于发现「进程比代码旧」）。

    两者不一致说明改了代码但没重启：接口可能缺少新字段，页面行为会与
    代码不符。开发环境由看门狗自动重启，这里作为可见的兜底信号。

    Returns:
        {started, current, started_at, stale, auto_restart}
    """
    from src.shared import code_version

    started = code_version.get_started()
    started_ver = str(started.get("version") or "")
    current_ver = code_version.compute_code_version(".")
    return {
        "started": started_ver,
        "current": current_ver,
        "started_at": started.get("started_at") or "",
        "stale": bool(started_ver) and started_ver != current_ver,
        "auto_restart": bool(started.get("auto_restart")),
    }


def _check_app() -> dict[str, str]:
    """检查应用本身状态"""
    return {"status": "ok"}


def _check_database() -> dict[str, str]:
    """检查 SQLite 数据库状态"""
    try:
        from src.infrastructure.database import get_db_manager

        db_manager = get_db_manager()
        db_path = Path(settings.ANALYTICS_DB_PATH)
        if not db_path.exists():
            return {"status": "ok", "path": str(db_path), "note": "数据库文件不存在，将在首次写入时创建"}

        # 真正探活：执行一次轻量查询，确认连接可用
        db_manager.get_connection().execute("SELECT 1").fetchone()
        return {"status": "ok", "path": str(db_path)}
    except Exception as e:
        return {"status": "error", "error": str(e)}


def _check_chromadb() -> dict[str, str]:
    """检查 ChromaDB 状态"""
    try:
        chroma_path = Path(settings.CHROMA_PERSIST_DIR)
        if chroma_path.exists():
            return {"status": "ok", "path": str(chroma_path)}
        return {"status": "ok", "path": str(chroma_path), "note": "ChromaDB 目录不存在，将在首次使用时创建"}
    except Exception as e:
        return {"status": "error", "error": str(e)}


async def _check_redis(client) -> dict[str, str]:
    """
    检查 Redis 集群连通性。

    Args:
        client: RedisCluster 实例或 None

    Returns:
        组件状态字典
    """
    if client is None:
        # 启用但未建成：说明配置有误，运行时已回退内存
        return {"status": "degraded", "detail": "未建立连接，运行时已回退内存"}
    try:
        ok = await client.ping()
        return {"status": "ok" if ok else "error", "backend": "redis"}
    except Exception as e:
        return {"status": "error", "backend": "redis", "error": str(e)}


async def _check_llm(provider: str) -> dict[str, str]:
    """
    按当前 provider 检查 LLM 服务状态。

    - local: 探测本地 Ollama 的 /api/tags
    - glm: 校验 API Key 是否已配置（不发起计费请求）

    Args:
        provider: 当前使用的 provider

    Returns:
        组件状态字典
    """
    if provider == "glm":
        if not settings.GLM_API_KEY:
            return {"status": "error", "provider": "glm", "error": "GLM_API_KEY 未配置"}
        return {"status": "ok", "provider": "glm", "model": settings.GLM_MODEL}

    try:
        from src.shared.http import create_direct_client

        async with create_direct_client(timeout=5.0) as client:
            response = await client.get(f"{settings.OLLAMA_BASE_URL}/api/tags")
            if response.status_code == 200:
                return {"status": "ok", "provider": "local", "url": settings.OLLAMA_BASE_URL}
            return {
                "status": "error", "provider": "local",
                "url": settings.OLLAMA_BASE_URL, "error": f"HTTP {response.status_code}",
            }
    except Exception as e:
        return {"status": "error", "provider": "local", "error": str(e)}

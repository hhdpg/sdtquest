"""Redis 集群客户端工厂。

生产环境把会话、去重、限流、截图缓存等运行时状态放到 Redis，
使服务重启/多副本时不丢上下文、不重复回答。

集群来自 .env：REDIS_NODES（逗号分隔 host:port）、REDIS_PASSWORD。
连接失败或未启用时返回 None，调用方回退到进程内存实现。
"""

from loguru import logger

from src.config import settings


def _parse_nodes(raw: str) -> list[tuple[str, int]]:
    """
    解析逗号分隔的 host:port 列表。

    Args:
        raw: 形如 "10.0.0.1:8080,10.0.0.2:8080"

    Returns:
        [(host, port)] 列表；无法解析的项被跳过
    """
    nodes: list[tuple[str, int]] = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part or ":" not in part:
            continue
        host, _, port = part.rpartition(":")
        try:
            nodes.append((host.strip(), int(port)))
        except ValueError:
            logger.warning("Redis 节点格式错误，已跳过 | node={}", part)
    return nodes


def create_redis_cluster():
    """
    创建异步 Redis 集群客户端。

    Returns:
        RedisCluster 实例；未启用、无节点或导入失败时返回 None
    """
    if not settings.REDIS_ENABLED:
        logger.info("Redis 未启用，运行时状态使用进程内存")
        return None

    nodes = _parse_nodes(settings.REDIS_NODES)
    if not nodes:
        logger.warning("REDIS_ENABLED=true 但 REDIS_NODES 为空，回退内存")
        return None

    try:
        from redis.asyncio.cluster import ClusterNode, RedisCluster
    except ImportError:
        logger.warning("redis 包未安装，回退内存 | 请 uv add redis")
        return None

    timeout = max(settings.REDIS_TIMEOUT_MS, 1000) / 1000.0
    try:
        client = RedisCluster(
            startup_nodes=[ClusterNode(h, p) for h, p in nodes],
            password=settings.REDIS_PASSWORD or None,
            socket_timeout=timeout,
            socket_connect_timeout=timeout,
            max_connections=settings.REDIS_POOL_SIZE,
            decode_responses=True,
            # 用户代理不支持 RESP3（HELLO），显式用 RESP2 避免回退告警
            protocol=2,
        )
    except Exception as e:
        logger.error("Redis 集群初始化失败，回退内存 | error={}", str(e))
        return None

    logger.info(
        "Redis 集群初始化完成 | nodes={} | pool={} | timeout={}ms",
        len(nodes), settings.REDIS_POOL_SIZE, settings.REDIS_TIMEOUT_MS,
    )
    return client


async def close_redis_cluster(client) -> None:
    """
    关闭 Redis 客户端（忽略关闭异常）。

    Args:
        client: RedisCluster 实例或 None
    """
    if client is None:
        return
    try:
        await client.aclose()
        logger.info("Redis 连接已关闭")
    except Exception as e:
        logger.warning("关闭 Redis 连接异常 | error={}", str(e))

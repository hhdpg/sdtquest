"""Bot 运行时状态（去重 / 限流 / 截图缓存）。

三类状态在进程内存里重启即丢、多副本不共享。生产用 Redis 承载，
连接不可用时回退内存，保证单机仍可用。

key 结构（统一加 REDIS_KEY_PREFIX 前缀）：
- 去重：    {prefix}:dedup:{message_id}     SET NX EX
- 限流：    {prefix}:rate:{sender_id}       value=最后提问时间戳
- 截图缓存：{prefix}:img:{session_key}       value=识别文本
"""

import time

from loguru import logger

from src.config import settings
from src.shared.metrics import inc


class MessageDeduper:
    """消息去重：同一 message_id 只处理一次。"""

    def __init__(self, redis_client=None, ttl_seconds: int = 600, max_memory: int = 1000):
        """
        初始化去重器。

        Args:
            redis_client: 异步 Redis 客户端；None 时用内存
            ttl_seconds: 去重窗口（秒）
            max_memory: 内存后端最多保留的 ID 数
        """
        self._redis = redis_client
        self._ttl = ttl_seconds
        self._max_memory = max_memory
        self._seen: dict[str, float] = {}

    async def is_duplicate(self, message_id: str) -> bool:
        """
        判断消息是否重复；首次出现时登记。

        Args:
            message_id: 钉钉消息 ID

        Returns:
            True 表示重复，应跳过
        """
        if not message_id:
            return False
        if self._redis is not None:
            try:
                key = f"{settings.REDIS_KEY_PREFIX}:dedup:{message_id}"
                # SET NX 原子：首次返回 True，重复返回 None
                acquired = await self._redis.set(key, "1", nx=True, ex=self._ttl)
                return not bool(acquired)
            except Exception as e:
                logger.warning("Redis 去重失败，回退内存 | error={}", str(e))
                inc("sdt_redis_fallback_total", {"component": "dedup"})
        return self._mem_is_duplicate(message_id)

    def _mem_is_duplicate(self, message_id: str) -> bool:
        """内存带去重（带过期清理）。"""
        now = time.time()
        if message_id in self._seen:
            return True
        self._seen[message_id] = now
        if len(self._seen) > self._max_memory:
            cutoff = now - self._ttl
            expired = [mid for mid, ts in self._seen.items() if ts < cutoff]
            for mid in expired:
                self._seen.pop(mid, None)
            # 仍然超限则清掉最旧的一半
            if len(self._seen) > self._max_memory:
                for mid in list(self._seen)[: self._max_memory // 2]:
                    self._seen.pop(mid, None)
        return False


class RateLimiter:
    """同一用户两次提问的最小间隔限流。"""

    def __init__(self, redis_client=None, interval_seconds: int = 3):
        """
        初始化限流器。

        Args:
            redis_client: 异步 Redis 客户端；None 时用内存
            interval_seconds: 最小间隔（秒）
        """
        self._redis = redis_client
        self._interval = interval_seconds
        self._last: dict[str, float] = {}

    async def is_limited(self, sender_id: str) -> bool:
        """
        判断该用户是否处于限流窗口内（不更新时间戳）。

        Args:
            sender_id: 发送人 ID

        Returns:
            True 表示被限流
        """
        if not sender_id:
            return False
        last = await self._get_last(sender_id)
        return (time.time() - last) < self._interval

    async def touch(self, sender_id: str) -> None:
        """
        记录用户本次提问时间（放行后调用）。

        Args:
            sender_id: 发送人 ID
        """
        if not sender_id:
            return
        now = time.time()
        if self._redis is not None:
            try:
                key = f"{settings.REDIS_KEY_PREFIX}:rate:{sender_id}"
                await self._redis.set(key, str(now), ex=max(self._interval * 4, 60))
                return
            except Exception as e:
                logger.warning("Redis 更新限流失效，回退内存 | error={}", str(e))
                inc("sdt_redis_fallback_total", {"component": "rate_touch"})
        self._last[sender_id] = now
        if len(self._last) > 5000:
            cutoff = now - 600
            for uid in [u for u, ts in self._last.items() if ts < cutoff]:
                self._last.pop(uid, None)

    async def _get_last(self, sender_id: str) -> float:
        """读取用户上次提问时间戳（无记录返回 0）。"""
        if self._redis is not None:
            try:
                key = f"{settings.REDIS_KEY_PREFIX}:rate:{sender_id}"
                raw = await self._redis.get(key)
                return float(raw) if raw else 0.0
            except Exception as e:
                logger.warning("Redis 读限流失效，回退内存 | error={}", str(e))
                inc("sdt_redis_fallback_total", {"component": "rate_read"})
        return self._last.get(sender_id, 0.0)


class ImageContextCache:
    """会话最近一次截图识别内容的短期缓存。"""

    def __init__(self, redis_client=None, ttl_seconds: int = 600):
        """
        初始化截图缓存。

        Args:
            redis_client: 异步 Redis 客户端；None 时用内存
            ttl_seconds: 缓存有效期（秒）
        """
        self._redis = redis_client
        self._ttl = ttl_seconds
        self._memory: dict[str, tuple[str, float]] = {}

    async def remember(self, session_key: str, context: str) -> None:
        """缓存会话的截图识别文本。"""
        if self._redis is not None:
            try:
                key = f"{settings.REDIS_KEY_PREFIX}:img:{session_key}"
                await self._redis.set(key, context, ex=self._ttl)
                return
            except Exception as e:
                logger.warning("Redis 写截图缓存失败，回退内存 | error={}", str(e))
                inc("sdt_redis_fallback_total", {"component": "image"})
        self._memory[session_key] = (context, time.time())
        if len(self._memory) > 500:
            cutoff = time.time() - self._ttl
            for k in [k for k, (_, ts) in self._memory.items() if ts < cutoff]:
                self._memory.pop(k, None)

    async def recall(self, session_key: str) -> str:
        """取会话最近截图内容；无或过期返回空串。"""
        if self._redis is not None:
            try:
                key = f"{settings.REDIS_KEY_PREFIX}:img:{session_key}"
                return await self._redis.get(key) or ""
            except Exception as e:
                logger.warning("Redis 读截图缓存失败，回退内存 | error={}", str(e))
        item = self._memory.get(session_key)
        if not item:
            return ""
        context, ts = item
        if time.time() - ts > self._ttl:
            self._memory.pop(session_key, None)
            return ""
        return context

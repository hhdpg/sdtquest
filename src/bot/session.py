"""会话管理模块。

维护每个会话的对话历史，支持多轮问答上下文。

两种后端：
- **Redis**（生产）：会话按 key 存 list，TTL 自动过期，重启/多副本不丢上下文。
- **进程内存**（开发/单机）：LRU + TTL，行为与历史版本一致。

Redis 连接异常时自动回退内存，保证问答主流程不中断。
"""

import json
from datetime import datetime

from loguru import logger

from src.config import settings
from src.domain.models import Conversation, Message


class SessionManager:
    """
    会话管理器（Redis 优先，内存回退）。

    Attributes:
        max_turns: 每个会话最大保留的对话轮数（一问一答算一轮）
        ttl_seconds: 会话超时时间（秒）
        max_sessions: 内存后端最大会话数（Redis 后端由 TTL 控制）
        redis_client: 异步 Redis 客户端；为 None 时使用内存
    """

    def __init__(
        self,
        max_turns: int | None = None,
        ttl_seconds: int | None = None,
        max_sessions: int = 1000,
        redis_client=None,
        key_prefix: str | None = None,
    ):
        """
        初始化会话管理器。

        Args:
            max_turns: 每个会话最大保留的对话轮数，默认从配置读取
            ttl_seconds: 会话超时时间（秒），默认从配置读取
            max_sessions: 内存后端最大会话数，超出时 LRU 淘汰
            redis_client: 异步 Redis 客户端；提供时走 Redis 后端
            key_prefix: Redis key 前缀，默认取配置
        """
        self.max_turns: int = (
            max_turns if max_turns is not None else settings.effective_max_turns()
        )
        self.ttl_seconds: int = (
            ttl_seconds if ttl_seconds is not None else settings.SESSION_TTL_SECONDS
        )
        self.max_sessions: int = max_sessions
        self._redis = redis_client
        self._prefix = key_prefix or settings.REDIS_KEY_PREFIX

        # 内存后端状态
        self._conversations: dict[str, Conversation] = {}

        logger.info(
            "SessionManager 初始化 | backend={} | max_turns={} | ttl={}s | max_sessions={}",
            "redis" if self._redis is not None else "memory",
            self.max_turns,
            self.ttl_seconds,
            self.max_sessions,
        )

    @property
    def max_messages(self) -> int:
        """消息条数上限（一轮 = 用户 + 助手两条）。"""
        return self.max_turns * 2

    # ── 公共接口（异步）──────────────────────────────────
    async def get_history(self, conversation_id: str) -> list[Message]:
        """
        获取指定会话的最近对话历史。

        Args:
            conversation_id: 会话 ID

        Returns:
            消息列表，按时间正序；不存在或过期返回空列表
        """
        if self._redis is not None:
            try:
                return await self._redis_get(conversation_id)
            except Exception as e:
                logger.warning("Redis 读会话失败，回退内存 | error={}", str(e))
        return self._mem_get(conversation_id)

    async def add_message(self, conversation_id: str, message: Message) -> None:
        """
        添加一条消息到会话。

        Args:
            conversation_id: 会话 ID
            message: 消息对象
        """
        if self._redis is not None:
            try:
                await self._redis_add(conversation_id, message)
                return
            except Exception as e:
                logger.warning("Redis 写会话失败，回退内存 | error={}", str(e))
        self._mem_add(conversation_id, message)

    async def clear(self, conversation_id: str) -> None:
        """清空指定会话历史。"""
        if self._redis is not None:
            try:
                await self._redis.delete(self._key(conversation_id))
            except Exception as e:
                logger.warning("Redis 清会话失败 | error={}", str(e))
        self._conversations.pop(conversation_id, None)

    async def remove(self, conversation_id: str) -> None:
        """移除指定会话。"""
        await self.clear(conversation_id)

    async def cleanup_expired(self) -> int:
        """
        清理过期会话（仅内存后端需要；Redis 由 TTL 自动过期）。

        Returns:
            被清理的会话数量
        """
        if self._redis is not None:
            return 0
        now = datetime.now()
        expired = [
            cid for cid, conv in self._conversations.items()
            if (now - conv.last_active).total_seconds() > self.ttl_seconds
        ]
        for cid in expired:
            del self._conversations[cid]
        if expired:
            logger.info(
                "清理过期会话 | count={} | remaining={}",
                len(expired), len(self._conversations),
            )
        return len(expired)

    @property
    def active_count(self) -> int:
        """当前内存后端的活跃会话数（Redis 后端不精确统计，返回 0）。"""
        if self._redis is not None:
            return 0
        return len(self._conversations)

    @property
    def session_ids(self) -> list[str]:
        """当前内存后端的会话 ID 列表（Redis 后端返回空列表）。"""
        if self._redis is not None:
            return []
        return list(self._conversations.keys())

    def get_stats(self) -> dict:
        """获取会话管理器统计信息。"""
        total_messages = sum(
            conv.message_count() for conv in self._conversations.values()
        )
        return {
            "backend": "redis" if self._redis is not None else "memory",
            "active_sessions": len(self._conversations),
            "max_sessions": self.max_sessions,
            "max_turns": self.max_turns,
            "ttl_seconds": self.ttl_seconds,
            "total_messages": total_messages,
        }

    # ── Redis 后端 ──────────────────────────────────────
    def _key(self, conversation_id: str) -> str:
        """会话在 Redis 中的 key（带全局前缀）。"""
        return f"{self._prefix}:sess:{conversation_id}"

    async def _redis_get(self, conversation_id: str) -> list[Message]:
        """从 Redis 读取最近消息并续期 TTL。"""
        key = self._key(conversation_id)
        raw = await self._redis.lrange(key, -self.max_messages, -1)
        if raw:
            await self._redis.expire(key, self.ttl_seconds)
        messages: list[Message] = []
        for item in raw:
            try:
                data = json.loads(item)
                messages.append(Message(
                    role=data["role"],
                    content=data["content"],
                    timestamp=datetime.fromisoformat(data["timestamp"])
                    if data.get("timestamp") else datetime.now(),
                ))
            except (json.JSONDecodeError, KeyError, ValueError) as e:
                logger.warning("会话消息解析失败，跳过 | error={}", str(e))
        return messages

    async def _redis_add(self, conversation_id: str, message: Message) -> None:
        """追加消息到 Redis list，裁剪长度并续期。"""
        key = self._key(conversation_id)
        payload = json.dumps({
            "role": message.role,
            "content": message.content,
            "timestamp": message.timestamp.isoformat(),
        }, ensure_ascii=False)
        await self._redis.rpush(key, payload)
        await self._redis.ltrim(key, -self.max_messages, -1)
        await self._redis.expire(key, self.ttl_seconds)

    # ── 内存后端 ────────────────────────────────────────
    def _mem_get(self, conversation_id: str) -> list[Message]:
        """内存后端读取历史。"""
        conversation = self._conversations.get(conversation_id)
        if conversation is None:
            return []
        if conversation.is_expired(self.ttl_seconds):
            del self._conversations[conversation_id]
            return []
        conversation.last_active = datetime.now()
        return conversation.get_recent_messages(self.max_messages)

    def _mem_add(self, conversation_id: str, message: Message) -> None:
        """内存后端追加消息，含 LRU 淘汰与过期重建。"""
        if conversation_id not in self._conversations:
            self._create_conversation(conversation_id)
        conversation = self._conversations[conversation_id]

        if conversation.is_expired(self.ttl_seconds):
            self._conversations[conversation_id] = Conversation(id=conversation_id)
            conversation = self._conversations[conversation_id]

        conversation.add_message(message)
        if len(conversation.messages) > self.max_messages:
            conversation.messages = conversation.messages[-self.max_messages:]

    def _create_conversation(self, conversation_id: str) -> None:
        """创建新会话，超出上限时 LRU 淘汰。"""
        if len(self._conversations) >= self.max_sessions:
            oldest_id = min(
                self._conversations,
                key=lambda cid: self._conversations[cid].last_active,
            )
            del self._conversations[oldest_id]
            logger.info("LRU 淘汰会话 | conversation_id={}", oldest_id[:20])
        self._conversations[conversation_id] = Conversation(id=conversation_id)

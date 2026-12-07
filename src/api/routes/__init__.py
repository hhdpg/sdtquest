"""API 路由模块"""

from src.api.routes import analytics, chat, health

__all__ = [
    "health",
    "chat",
    "analytics",
]

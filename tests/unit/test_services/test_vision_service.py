"""VisionService 截图识别单测。

覆盖:
- 正常识别（下载→视觉→返回文字）
- 视觉未启用时直接返回失败
- 图片下载全部失败时返回失败
- 视觉调用抛错时降级为失败
- 多图只取前 N 张（VISION_MAX_IMAGES）
"""

import base64
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.domain.exceptions import DingTalkAPIError, LLMServiceError
from src.services.vision_service import VisionService

# 1x1 PNG
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


@pytest.fixture
def mock_dingtalk() -> MagicMock:
    client = MagicMock()
    client.download_robot_image = AsyncMock(return_value=PNG_BYTES)
    return client


@pytest.fixture
def mock_glm() -> MagicMock:
    client = MagicMock()
    client.generate_with_image = AsyncMock(
        return_value="【页面/内容概述】报错页\n【关键信息】错误码 E100"
    )
    return client


@pytest.fixture
def service(mock_dingtalk, mock_glm) -> VisionService:
    return VisionService(dingtalk=mock_dingtalk, glm=mock_glm)


class TestDescribeImages:
    @pytest.mark.asyncio
    async def test_success(self, service, mock_glm) -> None:
        result = await service.describe_images(["code1"], user_text="这个报错怎么办")
        assert result.ok
        assert "报错" in result.text
        mock_glm.generate_with_image.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_disabled_returns_fail(self, service, monkeypatch) -> None:
        from src.config import settings

        monkeypatch.setattr(settings, "VISION_ENABLED", False)
        result = await service.describe_images(["code1"])
        assert not result.ok

    @pytest.mark.asyncio
    async def test_all_download_fail(self, service, mock_dingtalk) -> None:
        mock_dingtalk.download_robot_image = AsyncMock(
            side_effect=DingTalkAPIError("下载失败")
        )
        result = await service.describe_images(["code1"])
        assert not result.ok
        assert "图片下载失败" in result.error

    @pytest.mark.asyncio
    async def test_llm_error_degrades(self, service, mock_glm) -> None:
        mock_glm.generate_with_image = AsyncMock(
            side_effect=LLMServiceError("限流")
        )
        result = await service.describe_images(["code1"])
        assert not result.ok

    @pytest.mark.asyncio
    async def test_caps_image_count(self, service, mock_dingtalk) -> None:
        from src.config import settings

        codes = [f"c{i}" for i in range(settings.VISION_MAX_IMAGES + 3)]
        result = await service.describe_images(codes)
        assert result.ok
        assert mock_dingtalk.download_robot_image.await_count == settings.VISION_MAX_IMAGES

    @pytest.mark.asyncio
    async def test_empty_codes(self, service) -> None:
        result = await service.describe_images([])
        assert not result.ok

    @pytest.mark.asyncio
    async def test_partial_download_ok(self, service, mock_dingtalk) -> None:
        """部分图下载失败，只要有一张成功就继续识别"""
        mock_dingtalk.download_robot_image = AsyncMock(
            side_effect=[DingTalkAPIError("坏图"), PNG_BYTES]
        )
        result = await service.describe_images(["bad", "good"])
        assert result.ok


class TestVisionBackendAndCache:
    """视觉后端可切换 + 识别结果缓存（5.6 解耦）。"""

    def _make(self, monkeypatch, tmp_path, backend, glm, ollama):
        from src.config import settings
        from src.shared.cache import LRUCache

        monkeypatch.setattr(settings, "VISION_ENABLED", True)
        monkeypatch.setattr(settings, "VISION_BACKEND", backend)
        cache = LRUCache(max_size=8, ttl_seconds=300, name="vision-test")
        return VisionService(
            dingtalk=glm.dingtalk,
            glm=glm.client,
            ollama=ollama.client,
            backend=backend,
            cache=cache,
        )

    def _clients(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock

        dingtalk = MagicMock()
        dingtalk.download_robot_image = AsyncMock(return_value=PNG_BYTES)
        glm_client = MagicMock()
        glm_client.generate_with_image = AsyncMock(return_value="GLM 识别结果")
        ollama_client = MagicMock()
        ollama_client.generate_vision = AsyncMock(return_value="本地识别结果")
        return (
            SimpleNamespace(client=glm_client, dingtalk=dingtalk),
            SimpleNamespace(client=ollama_client),
        )

    @pytest.mark.asyncio
    async def test_local_backend_no_glm_key(self, monkeypatch, tmp_path):
        """local 后端即使没有 GLM Key 也启用并走本地模型"""
        from src.config import settings

        glm, ollama = self._clients()
        svc = self._make(monkeypatch, tmp_path, "local", glm, ollama)
        monkeypatch.setattr(settings, "GLM_API_KEY", "")

        assert svc.enabled is True
        result = await svc.describe_images(["c1"])
        assert result.ok
        assert result.text == "本地识别结果"
        ollama.client.generate_vision.assert_awaited_once()
        glm.client.generate_with_image.assert_not_called()

    @pytest.mark.asyncio
    async def test_glm_backend_requires_key(self, monkeypatch, tmp_path):
        """glm 后端缺少 Key 时判定为未启用"""
        from src.config import settings

        glm, ollama = self._clients()
        svc = self._make(monkeypatch, tmp_path, "glm", glm, ollama)
        monkeypatch.setattr(settings, "GLM_API_KEY", "")

        assert svc.enabled is False
        result = await svc.describe_images(["c1"])
        assert not result.ok
        assert "GLM_API_KEY" in result.error

    @pytest.mark.asyncio
    async def test_cache_hit_skips_second_call(self, monkeypatch, tmp_path):
        """同一张图第二次识别命中缓存，不再调用视觉模型"""
        glm, ollama = self._clients()
        svc = self._make(monkeypatch, tmp_path, "glm", glm, ollama)

        first = await svc.describe_images(["c1"], user_text="这是什么")
        assert first.ok and not first.cached
        second = await svc.describe_images(["c1"], user_text="这是什么")
        assert second.ok and second.cached
        assert second.text == first.text
        glm.client.generate_with_image.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cache_key_differs_by_user_text(self, monkeypatch, tmp_path):
        """同一张图但用户说明不同，视为不同请求，不命中缓存"""
        glm, ollama = self._clients()
        svc = self._make(monkeypatch, tmp_path, "glm", glm, ollama)

        await svc.describe_images(["c1"], user_text="这是什么报错")
        await svc.describe_images(["c1"], user_text="怎么处理")
        assert glm.client.generate_with_image.await_count == 2

    @pytest.mark.asyncio
    async def test_error_not_cached(self, monkeypatch, tmp_path):
        """识别失败不写缓存"""
        from src.domain.exceptions import LLMServiceError

        glm, ollama = self._clients()
        glm.client.generate_with_image = AsyncMock(side_effect=LLMServiceError("限流"))
        svc = self._make(monkeypatch, tmp_path, "glm", glm, ollama)

        r1 = await svc.describe_images(["c1"])
        assert not r1.ok
        assert svc.cache.size == 0

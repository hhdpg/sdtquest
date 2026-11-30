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

"""卡片客户端单元测试。

不触网：mock 掉 httpx 客户端，验证请求体结构与降级行为。
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.bot.card_client import CardClient, build_feedback_buttons


class _Resp:
    def __init__(self, status: int = 200, text: str = "{}"):
        self.status_code = status
        self.text = text


def _mock_http(post_status=200, put_status=200):
    client = MagicMock()
    client.post = AsyncMock(return_value=_Resp(post_status))
    client.put = AsyncMock(return_value=_Resp(put_status))
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    return client


class TestCardClient:
    @pytest.fixture
    def dingtalk(self):
        d = MagicMock()
        d.get_access_token = AsyncMock(return_value="tok")
        d.robot_code = "robot"
        return d

    def _client(self, dingtalk):
        c = CardClient(dingtalk=dingtalk)
        return c

    @pytest.mark.asyncio
    async def test_create_and_deliver_group(self, dingtalk):
        c = self._client(dingtalk)
        http = _mock_http()
        with patch("src.bot.card_client.create_direct_client", return_value=http):
            track = await c.create_and_deliver(
                conversation_id="conv1", conversation_type="2",
                sender_staff_id="s1", card_data={"msgTitle": "t"},
                out_track_id="track-1",
            )
        assert track == "track-1"
        body = http.post.await_args.kwargs["json"]
        assert body["outTrackId"] == "track-1"
        assert body["callbackType"] == "STREAM"
        assert body["openSpaceId"] == "dtv1.card//IM_GROUP.conv1"
        assert body["imGroupOpenDeliverModel"]["robotCode"] == "robot"

    @pytest.mark.asyncio
    async def test_create_single_chat(self, dingtalk):
        c = self._client(dingtalk)
        http = _mock_http()
        with patch("src.bot.card_client.create_direct_client", return_value=http):
            await c.create_and_deliver(
                conversation_id="", conversation_type="1",
                sender_staff_id="s1", card_data={}, out_track_id="t",
            )
        body = http.post.await_args.kwargs["json"]
        assert body["openSpaceId"] == "dtv1.card//IM_ROBOT.s1"

    @pytest.mark.asyncio
    async def test_create_http_error_returns_empty(self, dingtalk):
        c = self._client(dingtalk)
        http = _mock_http(post_status=400)
        with patch("src.bot.card_client.create_direct_client", return_value=http):
            track = await c.create_and_deliver(
                conversation_id="c", conversation_type="2",
                sender_staff_id="", card_data={}, out_track_id="t",
            )
        assert track == ""

    @pytest.mark.asyncio
    async def test_stream_text_payload(self, dingtalk):
        c = self._client(dingtalk)
        http = _mock_http()
        with patch("src.bot.card_client.create_direct_client", return_value=http):
            await c.stream_text("track-1", "内容", finished=False)
        body = http.put.await_args.kwargs["json"]
        assert body["key"] == "msgContent"
        assert body["content"] == "内容"
        assert body["isFull"] is True
        assert body["isFinalize"] is False

    @pytest.mark.asyncio
    async def test_finish_includes_buttons(self, dingtalk):
        c = self._client(dingtalk)
        http = _mock_http()
        buttons = build_feedback_buttons("rec-1")
        with patch("src.bot.card_client.create_direct_client", return_value=http):
            await c.finish("track-1", "最终答案", buttons=buttons)
        body = http.put.await_args.kwargs["json"]
        assert body["cardData"]["cardParamMap"]["flowStatus"] == "3"
        assert "msgButtons" in body["cardData"]["cardParamMap"]["sys_full_json_obj"]

    @pytest.mark.asyncio
    async def test_http_exception_swallowed(self, dingtalk):
        """网络异常不向上抛，避免打断问答链路"""
        c = self._client(dingtalk)
        http = MagicMock()
        http.put = AsyncMock(side_effect=RuntimeError("网络错"))
        http.__aenter__ = AsyncMock(return_value=http)
        http.__aexit__ = AsyncMock(return_value=False)
        with patch("src.bot.card_client.create_direct_client", return_value=http):
            await c.stream_text("t", "x")  # 不抛

    def test_enabled_flag(self):
        c = self._client(MagicMock())
        assert isinstance(c.enabled, bool)


class TestFeedbackButtons:
    def test_two_buttons(self):
        buttons = build_feedback_buttons("rec-9")
        assert len(buttons) == 2
        ids = [b["id"] for b in buttons]
        assert "feedback_resolved:rec-9" in ids
        assert "feedback_useless:rec-9" in ids
        assert all(b["request"] is True for b in buttons)

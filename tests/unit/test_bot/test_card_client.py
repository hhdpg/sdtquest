"""AI 卡片（A2UI）客户端单元测试。

不触网：mock 掉 httpx 客户端，验证请求体结构与降级行为。
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.bot.card_client import CardClient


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


@pytest.fixture
def dingtalk():
    d = MagicMock()
    d.get_access_token = AsyncMock(return_value="tok")
    d.robot_code = "robot"
    return d


@pytest.fixture
def client(dingtalk):
    return CardClient(dingtalk=dingtalk)


class TestCreateDeliver:
    @pytest.mark.asyncio
    async def test_group_deliver_payload(self, client):
        http = _mock_http()
        with patch("src.bot.card_client.create_direct_client", return_value=http):
            track = await client.create_and_deliver(
                conversation_id="conv1", conversation_type="2",
                sender_staff_id="s1", question_text="怎么下单",
                at_user_ids=["s1"], at_nick="张三", card_at_user_ids=["s1"],
            )
        assert track
        body = http.post.await_args.kwargs["json"]
        assert body["openSpaceId"] == "dtv1.card//im_group.conv1"
        assert body["callbackType"] == "STREAM"
        assert body["flowStatus"] == "PROCESSING"
        assert body["imGroupOpenDeliverModel"]["atUserIds"] == {"s1": "张三"}
        assert body["cardAtUserIds"] == ["s1"]
        assert body["imGroupOpenSpaceModel"]["supportForward"] is False
        assert len(body["a2uiMessages"]) == 3
        assert "createSurface" in json.loads(body["a2uiMessages"][0])

    @pytest.mark.asyncio
    async def test_single_chat_payload(self, client):
        http = _mock_http()
        with patch("src.bot.card_client.create_direct_client", return_value=http):
            await client.create_and_deliver(
                conversation_id="", conversation_type="1",
                sender_staff_id="s1", question_text="问",
            )
        body = http.post.await_args.kwargs["json"]
        assert body["openSpaceId"] == "dtv1.card//im_robot.s1"
        assert body["imRobotOpenDeliverModel"]["robotCode"] == "robot"

    @pytest.mark.asyncio
    async def test_http_error_returns_empty(self, client):
        http = _mock_http(post_status=400)
        with patch("src.bot.card_client.create_direct_client", return_value=http):
            track = await client.create_and_deliver(
                conversation_id="c", conversation_type="2", sender_staff_id="s1",
            )
        assert track == ""

    @pytest.mark.asyncio
    async def test_token_failure_returns_empty(self, client, dingtalk):
        dingtalk.get_access_token = AsyncMock(side_effect=RuntimeError("挂了"))
        track = await client.create_and_deliver(
            conversation_id="c", conversation_type="2", sender_staff_id="s1",
        )
        assert track == ""


class TestUpdate:
    @pytest.mark.asyncio
    async def test_stream_updates_body(self, client):
        http = _mock_http()
        with patch("src.bot.card_client.create_direct_client", return_value=http):
            await client.create_and_deliver(
                conversation_id="c", conversation_type="2",
                sender_staff_id="s1", out_track_id="t1",
            )
            http.put.reset_mock()
            await client.stream_text("t1", "正文内容", finished=False)
        body = http.put.await_args.kwargs["json"]
        assert body["flowStatus"] == "PROCESSING"
        assert body["outUpdateId"]
        comps = json.loads(body["a2uiMessages"][0])["updateComponents"]["components"]
        assert comps[0]["id"] == "body"
        assert comps[0]["content"] == "正文内容"

    @pytest.mark.asyncio
    async def test_finish_attaches_buttons(self, client):
        http = _mock_http()
        with patch("src.bot.card_client.create_direct_client", return_value=http):
            await client.create_and_deliver(
                conversation_id="c", conversation_type="2",
                sender_staff_id="s1", out_track_id="t1",
            )
            http.put.reset_mock()
            await client.finish("t1", "最终答案", record_id="rec-9")
        body = http.put.await_args.kwargs["json"]
        assert body["flowStatus"] == "FINISH"
        comps = json.loads(body["a2uiMessages"][0])["updateComponents"]["components"]
        by_id = {c["id"]: c for c in comps}
        yes_ctx = by_id["btn-yes"]["action"]["event"]["context"]
        no_ctx = by_id["btn-no"]["action"]["event"]["context"]
        assert yes_ctx == {"kind": "resolved", "record_id": "rec-9"}
        assert no_ctx == {"kind": "useless", "record_id": "rec-9"}

    @pytest.mark.asyncio
    async def test_update_error_swallowed(self, client):
        http = MagicMock()
        http.put = AsyncMock(side_effect=RuntimeError("网络错"))
        http.__aenter__ = AsyncMock(return_value=http)
        http.__aexit__ = AsyncMock(return_value=False)
        with patch("src.bot.card_client.create_direct_client", return_value=http):
            await client.stream_text("t", "x")  # 不抛


class TestEnabled:
    def test_enabled_flag(self, client):
        assert isinstance(client.enabled, bool)

    @pytest.mark.asyncio
    async def test_mark_submitted_persists_state(self, client):
        """点击后：正文加确认行、选中项 ✅、按钮 disabled"""
        http = _mock_http()
        with patch("src.bot.card_client.create_direct_client", return_value=http):
            await client.create_and_deliver(
                conversation_id="c", conversation_type="2",
                sender_staff_id="s1", out_track_id="t1",
            )
            await client.finish("t1", "正文", record_id="rec-9")
            http.put.reset_mock()
            await client.mark_submitted("t1", "", "resolved")
        body = http.put.await_args.kwargs["json"]
        comps = json.loads(body["a2uiMessages"][0])["updateComponents"]["components"]
        by_id = {c["id"]: c for c in comps}
        assert "已提交反馈" in by_id["body"]["content"]
        assert "👍 有帮助" in by_id["body"]["content"]
        # 已提交态不再保留可点击反馈按钮
        assert "btn-yes" not in by_id
        assert "btn-no" not in by_id

    @pytest.mark.asyncio
    async def test_mark_submitted_reloads_body_across_process(self, client):
        """模拟回调落到另一副本：进程内缓存为空时按 record_id 回库重建正文。"""
        client.answer_loader = MagicMock(return_value="【回库正文】签收单在运单详情页")
        http = _mock_http()
        with patch("src.bot.card_client.create_direct_client", return_value=http):
            # 不调用 finish，不写缓存，直接走已提交态
            await client.mark_submitted("t1", "", "useless", "内容不匹配", record_id="rec-9")
        client.answer_loader.assert_called_once_with("rec-9")
        body = http.put.await_args.kwargs["json"]
        comps = json.loads(body["a2uiMessages"][0])["updateComponents"]["components"]
        by_id = {c["id"]: c for c in comps}
        assert "【回库正文】" in by_id["body"]["content"]
        assert "已提交反馈" in by_id["body"]["content"]

    @pytest.mark.asyncio
    async def test_mark_submitted_no_loader_keeps_cache(self, client):
        """无 answer_loader 时退回缓存正文（单副本常规路径）。"""
        http = _mock_http()
        with patch("src.bot.card_client.create_direct_client", return_value=http):
            await client.create_and_deliver(
                conversation_id="c", conversation_type="2",
                sender_staff_id="s1", out_track_id="t2",
            )
            await client.finish("t2", "缓存正文", record_id="rec-10")
            http.put.reset_mock()
            await client.mark_submitted("t2", "", "resolved")
        body = http.put.await_args.kwargs["json"]
        comps = json.loads(body["a2uiMessages"][0])["updateComponents"]["components"]
        by_id = {c["id"]: c for c in comps}
        assert "缓存正文" in by_id["body"]["content"]

    @pytest.mark.asyncio
    async def test_show_reasons_mounts_reasons_in_root(self, client):
        """原因按钮必须挂进 root.children，否则孤立不渲染"""
        http = _mock_http()
        with patch("src.bot.card_client.create_direct_client", return_value=http):
            await client.create_and_deliver(
                conversation_id="c", conversation_type="2",
                sender_staff_id="s1", out_track_id="t1",
            )
            await client.finish("t1", "正文", record_id="rec-9")
            http.put.reset_mock()
            await client.show_reasons("t1", "", record_id="rec-9")
        comps = json.loads(http.put.await_args.kwargs["json"]["a2uiMessages"][0])["updateComponents"]["components"]
        by_id = {c["id"]: c for c in comps}
        # 原因区横向分两行，且提交按钮都在 root.children 树里
        assert "reasons_r1" in by_id["root"]["children"]
        assert "reasons_r2" in by_id["root"]["children"]
        assert "submit_row" in by_id["root"]["children"]
        assert by_id["reasons_r1"]["component"] == "Row"
        assert len(by_id["reasons_r1"]["children"]) == 3
        first_reason_id = by_id["reasons_r1"]["children"][0]
        ctx = by_id[first_reason_id]["action"]["event"]["context"]
        assert ctx["kind"] == "useless"
        assert ctx["record_id"] == "rec-9"
        assert ctx["reason"]
        assert ctx["stage"] == "select"
        # 未选原因时提交按钮置灰
        assert by_id["submit-btn"]["disabled"] is True

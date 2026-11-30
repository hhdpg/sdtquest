"""DutyService 单元测试。

覆盖:
- 名单轮转计算（循环、人数多于/少于 7）
- 覆盖登记后起始日重置
- 从群消息识别登记（过滤机器人、空 staffId、去重、无意图）
"""

from datetime import date, timedelta

import pytest

from src.infrastructure.database import DatabaseManager
from src.services.duty_service import (
    DutyService,
    split_ids,
    build_duty_notification,
    build_registration_reply,
)


@pytest.fixture
def db(tmp_path):
    """每个测试使用独立的临时数据库"""
    DatabaseManager.reset()
    manager = DatabaseManager(db_path=str(tmp_path / "test.db"))
    manager.initialize_tables()
    yield manager
    manager.close()
    DatabaseManager.reset()


@pytest.fixture
def service(db) -> DutyService:
    return DutyService(db_manager=db)


MEMBERS = [
    {"staff_id": "s1", "nick": "张三"},
    {"staff_id": "s2", "nick": "李四"},
    {"staff_id": "s3", "nick": "王五"},
]


class TestRotation:
    """轮转计算"""

    def test_three_members_cycle(self, service: DutyService) -> None:
        service.register(MEMBERS)
        start = date.today()
        expected = ["s1", "s2", "s3", "s1", "s2"]
        for offset, staff_id in enumerate(expected):
            day = start + timedelta(days=offset)
            assert service.get_duty_for(day)["staff_id"] == staff_id

    def test_more_than_seven_members(self, service: DutyService) -> None:
        members = [{"staff_id": f"s{i}", "nick": f"人{i}"} for i in range(10)]
        service.register(members)
        start = date.today()
        # 第 11 天回到第 1 人
        assert service.get_duty_for(start)["staff_id"] == "s0"
        assert service.get_duty_for(start + timedelta(days=10))["staff_id"] == "s0"
        assert service.get_duty_for(start + timedelta(days=11))["staff_id"] == "s1"

    def test_single_member_always_on_duty(self, service: DutyService) -> None:
        service.register([MEMBERS[0]])
        start = date.today()
        for offset in range(5):
            assert service.get_duty_for(start + timedelta(days=offset))["staff_id"] == "s1"

    def test_no_roster_returns_none(self, service: DutyService) -> None:
        assert service.get_duty_for(date.today()) is None
        assert service.describe_rotation() == []


class TestRegister:
    """登记写入"""

    def test_register_resets_start_date(self, service: DutyService) -> None:
        service.register(MEMBERS)
        roster = service.get_roster()
        assert roster is not None
        members, start = roster
        assert [m["staff_id"] for m in members] == ["s1", "s2", "s3"]
        assert start == date.today()

    def test_register_overwrites_previous(self, service: DutyService) -> None:
        service.register(MEMBERS)
        service.register([{"staff_id": "x", "nick": "新人"}])
        roster = service.get_roster()
        assert roster is not None
        assert [m["staff_id"] for m in roster[0]] == ["x"]

    def test_register_empty_raises(self, service: DutyService) -> None:
        with pytest.raises(ValueError):
            service.register([])

    def test_describe_rotation_length(self, service: DutyService) -> None:
        service.register(MEMBERS)
        rotation = service.describe_rotation(days=7)
        assert len(rotation) == 7
        assert rotation[0][1]["staff_id"] == "s1"
        assert rotation[3][1]["staff_id"] == "s1"


class TestRegisterFromMessage:
    """从群消息识别登记"""

    def test_normal_registration(self, service: DutyService) -> None:
        at_users = [
            {"staff_id": "s1", "nick": "张三", "dingtalk_id": "d1"},
            {"staff_id": "s2", "nick": "李四", "dingtalk_id": "d2"},
        ]
        result = service.register_from_message("本周值班", at_users, updated_by="u1")
        assert result.ok
        assert [m["staff_id"] for m in result.members] == ["s1", "s2"]
        assert service.get_roster()[0][0]["nick"] == "张三"

    def test_skips_bot_self(self, service: DutyService) -> None:
        at_users = [
            {"staff_id": "", "nick": "机器人", "dingtalk_id": "bot_1"},
            {"staff_id": "s1", "nick": "张三", "dingtalk_id": "d1"},
        ]
        result = service.register_from_message(
            "值班", at_users, chatbot_user_id="bot_1"
        )
        assert result.ok
        assert [m["staff_id"] for m in result.members] == ["s1"]
        assert result.skipped >= 1

    def test_dedup_same_person(self, service: DutyService) -> None:
        at_users = [
            {"staff_id": "s1", "nick": "张三", "dingtalk_id": "d1"},
            {"staff_id": "s1", "nick": "张三", "dingtalk_id": "d1"},
        ]
        result = service.register_from_message("值班", at_users)
        assert result.ok
        assert len(result.members) == 1

    def test_no_keyword_not_triggered(self, service: DutyService) -> None:
        at_users = [{"staff_id": "s1", "nick": "张三", "dingtalk_id": "d1"}]
        result = service.register_from_message("怎么创建订单", at_users)
        assert not result.ok
        assert service.get_roster() is None

    def test_no_valid_member_fails(self, service: DutyService) -> None:
        at_users = [{"staff_id": "", "nick": "机器人", "dingtalk_id": "bot"}]
        result = service.register_from_message("值班", at_users)
        assert not result.ok
        assert service.get_roster() is None


class TestHelpers:
    """辅助函数"""

    def test_split_ids(self) -> None:
        assert split_ids("a,b, c ,") == ["a", "b", "c"]
        assert split_ids("") == []

    def test_build_notification_contains_nick(self) -> None:
        title, text = build_duty_notification(date(2026, 11, 30), MEMBERS[0])
        assert title == "今日值班提醒"
        assert "张三" in text
        assert "2026-11-30" in text

    def test_build_reply_lists_order(self) -> None:
        rotation = [
            (date(2026, 11, 30), MEMBERS[0]),
            (date(2026, 12, 1), MEMBERS[1]),
        ]
        text = build_registration_reply(None, rotation)
        assert "张三" in text and "李四" in text
        assert "今天" in text


class TestNotify:
    """每日通知"""

    @pytest.mark.asyncio
    async def test_notify_sends_to_each_group(self, service: DutyService) -> None:
        from unittest.mock import AsyncMock, MagicMock

        from src.services.duty_service import notify_duty_roster

        service.register(MEMBERS)
        sender = MagicMock()
        sender.send_markdown = AsyncMock()

        await notify_duty_roster(service, sender, ["g1", "g2"])

        assert sender.send_markdown.await_count == 2
        kwargs = sender.send_markdown.call_args.kwargs
        assert kwargs["at_user_ids"] == ["s1"]

    @pytest.mark.asyncio
    async def test_notify_skips_when_no_roster(self, service: DutyService) -> None:
        from unittest.mock import AsyncMock, MagicMock

        from src.services.duty_service import notify_duty_roster

        sender = MagicMock()
        sender.send_markdown = AsyncMock()

        await notify_duty_roster(service, sender, ["g1"])
        sender.send_markdown.assert_not_called()

    @pytest.mark.asyncio
    async def test_notify_continues_on_group_failure(self, service: DutyService) -> None:
        from unittest.mock import AsyncMock, MagicMock

        from src.services.duty_service import notify_duty_roster

        service.register(MEMBERS)
        sender = MagicMock()
        sender.send_markdown = AsyncMock(side_effect=[Exception("boom"), None])

        await notify_duty_roster(service, sender, ["g1", "g2"])
        assert sender.send_markdown.await_count == 2


class TestNickPairing:
    """@对应人 + 后面写名字，按顺序把工号与名字配对（钉钉回调不给姓名）"""

    def test_pair_by_order(self, service: DutyService) -> None:
        at_users = [
            {"staff_id": "s1", "nick": "", "dingtalk_id": "d1"},
            {"staff_id": "s2", "nick": "", "dingtalk_id": "d2"},
        ]
        result = service.register_from_message("本周值班 张三 李四", at_users)
        assert result.ok
        assert [m["nick"] for m in result.members] == ["张三", "李四"]

    def test_at_retained_in_text(self, service: DutyService) -> None:
        """部分版本会保留「@张三」，去 @ 后仍能正确配对且不重复"""
        at_users = [
            {"staff_id": "s1", "nick": "", "dingtalk_id": "d1"},
            {"staff_id": "s2", "nick": "", "dingtalk_id": "d2"},
        ]
        result = service.register_from_message("值班 @张三 张三 @李四 李四", at_users)
        assert result.ok
        assert [m["nick"] for m in result.members] == ["张三", "李四"]

    def test_punctuation_separated(self, service: DutyService) -> None:
        at_users = [
            {"staff_id": "s1", "nick": "", "dingtalk_id": "d1"},
            {"staff_id": "s2", "nick": "", "dingtalk_id": "d2"},
        ]
        result = service.register_from_message("排班：张三、李四", at_users)
        assert [m["nick"] for m in result.members] == ["张三", "李四"]

    def test_count_mismatch_falls_back(self, service: DutyService) -> None:
        """名字数量与人数不一致时不配对，退回工号，避免张冠李戴"""
        at_users = [
            {"staff_id": "s1", "nick": "", "dingtalk_id": "d1"},
            {"staff_id": "s2", "nick": "", "dingtalk_id": "d2"},
        ]
        result = service.register_from_message("值班 张三", at_users)
        assert result.ok
        assert [m["nick"] for m in result.members] == ["s1", "s2"]

    def test_no_name_falls_back_to_staff_id(self, service: DutyService) -> None:
        at_users = [{"staff_id": "s1", "nick": "", "dingtalk_id": "d1"}]
        result = service.register_from_message("本周值班", at_users)
        assert result.ok
        assert result.members[0]["nick"] == "s1"

    def test_bot_self_ignored(self, service: DutyService) -> None:
        """机器人自身在 atUsers 中时被剔除，配对仍正确"""
        at_users = [
            {"staff_id": "", "nick": "", "dingtalk_id": "bot_1"},
            {"staff_id": "s1", "nick": "", "dingtalk_id": "d1"},
        ]
        result = service.register_from_message(
            "值班 张三", at_users, chatbot_user_id="bot_1"
        )
        assert result.ok
        assert [m["nick"] for m in result.members] == ["张三"]

"""值班排班服务模块。

负责值班名单的登记、轮转计算与每日通知。

设计要点:
- 名单通过群内 @机器人 登记，被 @ 的人自带 staffId，无需通讯录权限。
- 全局只保存一份名单（duty_roster 单行表），多个群共用。
- 轮转按 (今天 - start_date) % 人数 计算，名单变动后自然重排，无需每日写库。
"""

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from zoneinfo import ZoneInfo

from loguru import logger

from src.config import settings
from src.infrastructure.database import DatabaseManager, get_db_manager

# 触发登记的关键词：文本含其一，且确实 @ 了人，才视为登记指令
REGISTRATION_KEYWORDS = ("值班", "排班")

# 星期中文名，用于通知文案
_WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def today_in_tz() -> date:
    """
    取配置时区下的「今天」。

    容器常运行在 UTC，而通知任务按 DUTY_TIMEZONE（默认 Asia/Shanghai）
    触发。若用 date.today()（服务器本地日期），0~8 点之间取值会与 cron
    相差一天，导致 @ 错人。统一以此函数取日期。

    Returns:
        配置时区下的当天日期
    """
    return datetime.now(ZoneInfo(settings.DUTY_TIMEZONE)).date()


def split_ids(raw: str) -> list[str]:
    """
    将逗号分隔的 ID 字符串拆成列表。

    Args:
        raw: 形如 "id1,id2, id3" 的字符串

    Returns:
        去空白、去空项后的 ID 列表
    """
    return [part.strip() for part in (raw or "").split(",") if part.strip()]


@dataclass
class RegisterResult:
    """登记结果，供 handler 拼接回复文案。

    Attributes:
        ok: 是否成功写入
        members: 写入的成员列表（含 staff_id / nick）
        skipped: 因缺少 staffId 或被过滤而跳过的数量
        reason: ok=False 时的原因
    """

    ok: bool
    members: list[dict] = field(default_factory=list)
    skipped: int = 0
    reason: str = ""


class DutyService:
    """值班排班服务。

    Attributes:
        db: 数据库管理器
    """

    def __init__(self, db_manager: DatabaseManager | None = None):
        """
        初始化值班服务。

        Args:
            db_manager: 数据库管理器，默认使用全局实例
        """
        self.db = db_manager or get_db_manager()

    def register(self, members: list[dict], updated_by: str = "") -> None:
        """
        覆盖写入值班名单，轮转起点设为今天。

        Args:
            members: 成员列表，每项至少含 staff_id 与 nick
            updated_by: 登记人标识（昵称或 staffId），便于排查
        """
        if not members:
            raise ValueError("值班名单不能为空")

        payload = json.dumps(members, ensure_ascii=False)
        today = today_in_tz().isoformat()

        self.db.execute(
            """
            INSERT INTO duty_roster (id, members, start_date, updated_by, updated_at)
            VALUES (1, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(id) DO UPDATE SET
                members = excluded.members,
                start_date = excluded.start_date,
                updated_by = excluded.updated_by,
                updated_at = CURRENT_TIMESTAMP
            """,
            (payload, today, updated_by),
        )
        self.db.commit()
        logger.info(
            "值班名单已登记 | count={} | updated_by={}",
            len(members),
            updated_by or "N/A",
        )

    def get_roster(self) -> tuple[list[dict], date] | None:
        """
        读取当前名单与轮转起点。

        Returns:
            (成员列表, 起始日)；未登记时返回 None
        """
        row = self.db.execute(
            "SELECT members, start_date FROM duty_roster WHERE id = 1"
        ).fetchone()
        if not row:
            return None

        try:
            members = json.loads(row["members"])
            start = date.fromisoformat(row["start_date"])
        except (json.JSONDecodeError, ValueError) as e:
            logger.error("值班名单数据损坏 | error={}", str(e))
            return None

        if not members:
            return None
        return members, start

    def get_duty_for(self, day: date) -> dict | None:
        """
        计算指定日期的值班人。

        Args:
            day: 目标日期

        Returns:
            值班人 dict；未登记时返回 None
        """
        roster = self.get_roster()
        if not roster:
            return None

        members, start = roster
        index = (day - start).days % len(members)
        return members[index]

    def describe_rotation(self, days: int = 7) -> list[tuple[date, dict]]:
        """
        列出从今天起连续若干天的值班安排，用于回读确认。

        Args:
            days: 连续天数（默认 7）

        Returns:
            [(日期, 值班人)] 列表；未登记时为空列表
        """
        roster = self.get_roster()
        if not roster:
            return []

        members, start = roster
        today = today_in_tz()
        result: list[tuple[date, dict]] = []
        for offset in range(days):
            current = date.fromordinal(today.toordinal() + offset)
            index = (current - start).days % len(members)
            result.append((current, members[index]))
        return result

    def register_from_message(
        self,
        text: str,
        at_users: list[dict],
        updated_by: str = "",
        chatbot_user_id: str = "",
    ) -> RegisterResult:
        """
        从一条群消息识别并登记值班名单。

        被 @ 的人（排除机器人自己、缺少 staffId 的）按出现顺序作为轮值名单。

        Args:
            text: 消息纯文本（已剥离 @）
            at_users: 消息中 @ 的用户列表，每项含 staff_id / nick / dingtalk_id
            updated_by: 登记人标识
            chatbot_user_id: 机器人自己的 userId，用于剔除自 @

        Returns:
            RegisterResult
        """
        if not any(kw in text for kw in REGISTRATION_KEYWORDS):
            return RegisterResult(ok=False, reason="未识别到登记意图")

        # 钉钉回调只给 staffId，且会把正文里的「@张三」整段剥掉，机器人拿不到姓名。
        # 约定登记时在每个人后面手写名字（如「@张三 张三 @李四 李四」），
        # 解析剩余文本得到按顺序的人名，与 atUsers 顺序一一配对。
        name_tokens = _extract_name_tokens(text or "")

        members: list[dict] = []
        seen: set[str] = set()
        skipped = 0
        for user in at_users or []:
            staff_id = (user.get("staff_id") or "").strip()
            dingtalk_id = (user.get("dingtalk_id") or "").strip()
            nick = (user.get("nick") or "").strip()
            # 剔除机器人自己（按 dingtalkId 或空 staffId）
            if not staff_id or (chatbot_user_id and dingtalk_id == chatbot_user_id):
                skipped += 1
                continue
            # 同一人去重，避免重复 @ 造成空档
            if staff_id in seen:
                skipped += 1
                continue
            seen.add(staff_id)
            members.append({"staff_id": staff_id, "nick": nick})

        # 姓名数量与有效人数恰好相等时才按顺序配对，否则退回工号，避免张冠李戴
        if len(name_tokens) == len(members):
            for member, name in zip(members, name_tokens):
                if not member["nick"]:
                    member["nick"] = name
        for member in members:
            if not member["nick"]:
                member["nick"] = member["staff_id"]

        if not members:
            return RegisterResult(ok=False, skipped=skipped, reason="没有可登记的值班人")

        self.register(members, updated_by=updated_by)
        return RegisterResult(ok=True, members=members, skipped=skipped)


# 登记文本里需要剔除的填词/指令词（按长度倒序处理，先删长词避免残留碎片）
_FILLER_WORDS = (
    "本周值班", "本周排班", "这周值班", "这周排班", "下周值班", "下周排班",
    "值班名单", "排班名单", "值班表", "排班表",
    "值班人", "值班", "排班", "登记", "安排", "如下", "以下", "这些",
    "本周", "这周", "下周", "本期", "名单", "人员",
)


def _extract_name_tokens(text: str) -> list[str]:
    """
    从登记文本中抽取人名，按出现顺序返回。

    钉钉会剥掉正文里的 @提及，只剩下用户手写的名字。先剔除指令/填词，
    再按空白与常见标点切分，过滤掉单字和纯数字等噪声。

    Args:
        text: 已剥离 @ 的消息文本

    Returns:
        人名列表（按出现顺序）；无可识别人名时返回空列表
    """
    cleaned = text or ""
    for word in sorted(_FILLER_WORDS, key=len, reverse=True):
        cleaned = cleaned.replace(word, " ")

    tokens: list[str] = []
    for raw in re.split(r"[\s,，、;；:：/|()（）\[\]【】]+", cleaned):
        # 部分钉钉版本会把 @张三 留在正文，去掉 @ 前缀
        token = raw.strip().lstrip("@").strip()
        # 单字（如「人」）、纯数字/工号、纯标点都视为噪声
        if len(token) < 2 or token.isdigit():
            continue
        # 「@张三 张三」去 @ 后会出现相邻重复，折叠为一个
        if tokens and tokens[-1] == token:
            continue
        tokens.append(token)
    return tokens


def format_weekday_cn(day: date) -> str:
    """返回中文星期名，如「周六」。"""
    return _WEEKDAY_CN[day.weekday()]


def build_registration_reply(result: RegisterResult, rotation: list[tuple[date, dict]]) -> str:
    """
    拼装登记确认文案（回读顺序，便于发现 @ 顺序不对）。

    Args:
        result: 登记结果
        rotation: describe_rotation() 的输出

    Returns:
        Markdown 文本
    """
    lines = ["已登记值班名单（按 @ 顺序一天一人，循环轮转）："]
    for offset, (day, member) in enumerate(rotation):
        tag = "今天" if offset == 0 else day.strftime("%m-%d")
        lines.append(f"{offset + 1}. {member['nick']} —— {tag}（{format_weekday_cn(day)}）")
    lines.append("请核对上面的姓名与顺序；若名字对不上或顺序有误，重新登记即可覆盖。")
    return "\n".join(lines)


def build_duty_notification(day: date, duty: dict) -> tuple[str, str]:
    """
    拼装每日值班通知的 (标题, 正文)。

    Args:
        day: 通知日期
        duty: 当日值班人 dict

    Returns:
        (title, text)
    """
    title = "今日值班提醒"
    text = (
        f"**今日值班提醒**（{day.isoformat()} {format_weekday_cn(day)}）\n\n"
        f"今天值班：@{duty['nick']}\n\n"
        "知识库未命中或业务问题，请 @ 值班人协助处理。"
    )
    return title, text


async def notify_duty_roster(
    duty_service: DutyService,
    sender: object,
    group_ids: list[str],
) -> None:
    """
    向配置的群推送当天值班人（定时任务入口）。

    名单为空时静默跳过；单个群发送失败不阻断其它群。

    Args:
        duty_service: 值班服务
        sender: DingTalkMessageSender 实例
        group_ids: 目标群 openConversationId 列表
    """
    if not group_ids:
        logger.warning("值班通知未发送：未配置 DUTY_NOTIFY_GROUPS")
        return
    if sender is None:
        logger.warning("值班通知未发送：消息发送器不可用")
        return

    today = today_in_tz()
    duty = duty_service.get_duty_for(today)
    if not duty:
        logger.warning("值班通知未发送：尚未登记值班名单")
        return

    title, text = build_duty_notification(today, duty)
    for group_id in group_ids:
        try:
            await sender.send_markdown(
                conversation_id=group_id,
                title=title,
                text=text,
                at_user_ids=[duty["staff_id"]],
                at_names=[duty["nick"]],
            )
            logger.info("值班通知已发送 | group={} | duty={}", group_id[:20], duty["nick"])
        except Exception as e:
            logger.error("值班通知发送失败 | group={} | error={}", group_id[:20], str(e))

"""群内指令识别表。

机器人需要从用户消息里识别几类「指令」（而不是业务提问）：反馈、值班登记、
指代截图、澄清。过去这些判定散落在 `BotHandler` 与 `QAService` 里，用硬编码
的字符串集合 + 关键词逐个判断：加一条指令要改多处代码、发一次版；同一个
「图片」指代词在 handler 与 qa_service 各写一份，容易漂移。

本模块把「指令词表」集中成一张表（`COMMANDS`），并配套统一的归一化与
匹配函数。新增/调整指令只改这里，不碰业务链路。

注意：这里只做「词表与匹配」，不决定指令触发后的业务动作——动作仍由
调用方（handler / qa_service）执行，保持职责清晰。
"""

import re
from dataclasses import dataclass

# 需要剥离的标点/空白：反馈、登记等短指令常带「，谢谢」「!」等修饰，
# 归一化后再做包含匹配，避免为每种写法单独列词。
_PUNCT_RE = re.compile(r"[\s，。,.!！?？~～、；;：:]+")


def normalize(text: str) -> str:
    """
    归一化指令文本：去空白与常见标点，便于包含匹配。

    Args:
        text: 原始文本（通常已剥离 @ 前缀）

    Returns:
        归一化后的文本（仅保留文字/数字/字母等）
    """
    return _PUNCT_RE.sub("", (text or "").strip())


@dataclass(frozen=True)
class CommandSpec:
    """一条群内指令的识别规则。

    Attributes:
        name: 指令标识（日志/指标用）
        keywords: 命中任一即视为该指令（在归一化文本上做包含匹配）
        max_len: 归一化后允许的最大字数；None 表示不限。
            用于把「已解决」这类短反馈与「这个问题解决了吗」这类正常提问分开。
        requires_at: 是否要求消息 @ 了带 staffId 的人（如值班登记，避免
            正文里出现「值班」二字就误触发）。
    """

    name: str
    keywords: tuple[str, ...]
    max_len: int | None = None
    requires_at: bool = False


# ── 指令表 ─────────────────────────────────────────────
# 新增指令：在下方追加一个 CommandSpec，并在业务链路里按 name 分发动作。
COMMANDS: tuple[CommandSpec, ...] = (
    CommandSpec(
        name="feedback",
        keywords=(
            "已解决", "解决了", "解决啦", "有用", "好用",
            "没用", "没有用", "没啥用", "用不了", "不好用", "未解决",
            "没解决", "还是不行", "答非所问", "不对", "不准确",
        ),
        max_len=6,
    ),
    CommandSpec(
        name="duty_registration",
        keywords=("值班", "排班"),
        requires_at=True,
    ),
)

# 负面反馈词：命中即判 useless，否则判 resolved。
# 必须显式列出「没有用 / 没啥用」——它们不含连续子串「没用」，
# 且「没有用」含正向词「有用」，漏列会被误判成已解决。
NEGATIVE_FEEDBACK_WORDS: tuple[str, ...] = (
    "没用", "没有用", "没啥用", "用不了", "不好用", "未解决",
    "没解决", "还是不行", "答非所问", "不对", "不准确",
)

# 「刚才那张图」类指代词：用户后发的文字在指代之前发过的截图。
# handler（复用缓存）与 qa_service（无缓存时需澄清）共用此表。
IMAGE_REF_MARKERS: tuple[str, ...] = (
    "图片", "截图", "图里", "图中", "看图", "这张图", "上面那张",
)

# 指代「这个报错/错误」但没有原文：需要澄清的短语
ERROR_REF_MARKERS: tuple[str, ...] = (
    "这个报错", "这个错误", "这是什么报错", "报的什么错", "报什么错",
)

# 泛化求助：没说现象，无从检索（如「帮忙看下什么情况」）
VAGUE_HELP_MARKERS: tuple[str, ...] = (
    "帮忙看下", "帮忙看看", "看下什么情况", "这是怎么回事",
)

# 纯追问/表态：没有可检索的业务内容（比较时已去尾部标点）
CHIT_CHAT_PHRASES: frozenset[str] = frozenset(
    {"你确定", "真的吗", "是吗", "确定吗"}
)


def match_command(
    text: str,
    *,
    at_users: list[dict] | None = None,
) -> CommandSpec | None:
    """
    在归一化文本上匹配指令表。

    Args:
        text: 消息文本（未归一化，函数内部会归一化）
        at_users: 消息 @ 的用户列表（用于 requires_at 判定）

    Returns:
        命中的 CommandSpec；都不命中返回 None
    """
    normalized = normalize(text)
    if not normalized:
        return None
    has_at = any((u.get("staff_id") or "").strip() for u in (at_users or []))
    for spec in COMMANDS:
        if spec.requires_at and not has_at:
            continue
        if spec.max_len is not None and len(normalized) > spec.max_len:
            continue
        if any(kw in normalized for kw in spec.keywords):
            return spec
    return None


def is_negative_feedback(text: str) -> bool:
    """
    判断已归一的反馈文本是否为负面（未解决/无用）。

    Args:
        text: 反馈文本（函数内部会归一化）

    Returns:
        True 表示负面反馈
    """
    normalized = normalize(text)
    return any(word in normalized for word in NEGATIVE_FEEDBACK_WORDS)


def refers_to_image(text: str) -> bool:
    """判断一句文字提问是否在指代之前发过的图片/截图。"""
    return any(m in (text or "") for m in IMAGE_REF_MARKERS)


def clarify_missing_context(text: str) -> str:
    """
    判断文本是否因缺少上下文而需要澄清，返回缺失描述。

    规则（按顺序，命中即返回）:
        1. 指代图片/截图 → 要截图
        2. 指代「这个报错」等且很短 → 要报错原文
        3. 泛化求助且很短 → 要具体现象
        4. 纯追问/表态 → 要具体业务问题

    注意：调用方需先排除「已有截图内容」的情况（有截图就不澄清）。

    Args:
        text: 用户问题文本

    Returns:
        缺失上下文的描述；无需澄清时返回空字符串
    """
    text = (text or "").strip()
    if not text:
        return ""

    if refers_to_image(text):
        return "请把出问题的截图发出来，或粘贴完整的报错提示原文"
    if any(m in text for m in ERROR_REF_MARKERS) and len(text) <= 20:
        return "请粘贴完整的报错提示原文或截图"
    if any(m in text for m in VAGUE_HELP_MARKERS) and len(text) <= 25:
        return "请补充具体现象：在哪个页面、点了什么操作、看到什么提示"
    if text.rstrip("？?。.") in CHIT_CHAT_PHRASES:
        return "请描述具体的业务问题，我来帮你查"
    return ""

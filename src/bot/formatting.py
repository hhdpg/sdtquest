"""机器人消息的纯文本处理（从 BotHandler 抽出）。

三个无状态函数：
- `extract_question`：剥离 @机器人 前缀，取出正文问题；
- `clean_answer_text`：清掉模型自带的「参考来源/免责声明」套话；
- `beautify_answer_markdown`：轻量排版美化（加粗小标题、条目留空行、箭头空格）。

不依赖 handler 实例、不触网、不读写状态，可单独测试。
BotHandler 保留同名方法委托到此，调用方（含既有单测）不变。
"""

from __future__ import annotations

import re

# 统一追加在 Markdown 回复末尾的免责声明。
DISCLAIMER_MESSAGE = "\n\n> 💡 如有疑问请以实际系统操作为准。"

# 列表项：缩进 + 编号/项目符号 + 内容
_LIST_RE = re.compile(r"^(\s*)(\d+[.、)]|[-*•])\s*(.+)$")
# 独立短加粗行（如「**关键限制**：」）视为小标题段落
_HEADING_RE = re.compile(r"^\s*\*\*([^*]{2,20})\*\*[：:]?\s*$")


def extract_question(raw_text: str) -> str:
    """
    从原始消息文本中提取问题内容（去除 @机器人、多余空白）。

    注意: 钉钉的 @ 后面可能紧跟正文（无空格），如 "@机器人怎么下单"。
    因此不能简单地用 ``@\\S+`` 匹配——那样会把正文一并吃掉。这里改为移除
    开头的 @提及（@ 后到第一个空白为止，或整段）。

    Args:
        raw_text: 原始消息文本

    Returns:
        提取后的问题文本，为空时返回空字符串
    """
    if not raw_text:
        return ""

    text = raw_text.strip()
    # 1. 移除开头的 @提及（仅开头，避免误删正文中的 @某人）
    text = re.sub(r"^@\S+\s*", "", text)
    # 2. 多个连续 @ 时继续剥离
    text = re.sub(r"^(?:@\S+\s*)+", "", text)
    # 3. 去除零宽字符和多余空白
    text = re.sub(r"^[\s\u200b\u200c\u200d\ufeff]+", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def clean_answer_text(raw: str) -> str:
    """
    清理回答正文中的套话（来源 / 免责声明），保留正文。

    Args:
        raw: 回答原文

    Returns:
        清理后的正文
    """
    text = (raw or "").rstrip()
    text = re.sub(
        r"\n*-{3,}\s*\n*\**参考来源\**[:：].*$",
        "",
        text,
        flags=re.DOTALL | re.MULTILINE,
    )
    text = re.sub(r"\n*参考来源[:：].*$", "", text, flags=re.DOTALL | re.MULTILINE)
    text = re.sub(
        r"\n*>\s*[💡\s]*如有疑问请以实际系统(操作)?为准。?\s*$",
        "",
        text,
    )
    return text.rstrip()


def beautify_answer_markdown(text: str) -> str:
    """
    轻量美化回答 Markdown（不改变语义，只调排版/加粗）。

    规则：
    1. 编号/项目条目「1. xxx：yyy」→ 加粗冒号前的小标题
    2. 条目之间补空行，避免挤成一坨
    3. 结构符号「→」两侧统一空格
    4. 连续空行压缩为一个

    Args:
        text: 原始回答正文

    Returns:
        美化后的 Markdown
    """
    if not text:
        return ""
    lines = text.split("\n")
    out: list[str] = []
    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            out.append("")
            continue

        hm = _HEADING_RE.match(line)
        if hm:
            title = hm.group(1).strip()
            if out and out[-1].strip():
                out.append("")
            out.append(f"**{title}**")
            out.append("")
            continue

        m = _LIST_RE.match(line)
        if m:
            indent, bullet, content = m.group(1), m.group(2), m.group(3)
            if "**" not in content:
                for sep in ("：", ":"):
                    idx = content.find(sep)
                    if 0 < idx <= 14:
                        head = content[:idx].strip()
                        tail = content[idx + 1:].strip()
                        if head and not head.startswith(("http", "《")):
                            content = f"**{head}**{'：' if sep == '：' else ':'}{tail}"
                        break
            line = f"{indent}{bullet} {content}"
            if out and out[-1].strip():
                out.append("")
            out.append(line)
            continue

        line = re.sub(r"\s*→\s*", " → ", line)
        out.append(line)

    result: list[str] = []
    blank = 0
    for line in out:
        if line.strip() == "":
            blank += 1
            if blank > 1:
                continue
        else:
            blank = 0
        result.append(line)
    return "\n".join(result).strip()

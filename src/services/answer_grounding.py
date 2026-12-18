"""答案接地校验：句子级「具体项回链」。

定位：
    生成层事后校验。抽取答案里的**具体项**（标识符、UI 名称、带单位数字、
    菜单路径），检查它们是否真的出现在喂给模型的上下文里；没出现
    的判为「可能编造」，供上层决定降级/标注/仅记录。

为什么只查这几类：
    它们几乎不可能由模型「合理推导」出来——字段名、按钮名、额度/时限
    数字、菜单层级都应来自资料。而自然语言概括（「先验证再下单」）无法
    回链，强查会大量误报，故不纳入。

菜单路径的抽取口径（问题清单 #20 的硬校验）：
    只抽「引号内」与「显式入口：/路径：」两种强锚定形式。自由文本里的
    箭头链（含括号内的「供应商→仓库」）是叙述，不抽——历史实测放开后
    误报从 4 条涨到 44 条。

边界（务必如实告知使用者）：
    · 只能抓「凭空造标识符/数字/路径」；抓不住「同领域拼凑」——后者取材于
      真实上下文，逐字都能对上。菜单路径的「硬校验」也止于「路径存在且顺序
      对」，无法证明模型理解的层级语义正确。
    · 数字存在推导/换算（如「300 件」说成「三百件」）与求和，可能误报，
      因此默认只「记录」不「拦截」，由上层按 mode 决定。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

# 带单位的数字：时限/数量/金额/比例等。单位表按本域常见口径。
_UNIT = (
    "分钟|小时|天|个|件|条|元|次|位|%|％|张|份|箱|单|米|厘米|公斤|kg|KG|克"
)
_NUM_RE = re.compile(rf"(?<![\d.])(\d+(?:\.\d+)?)\s*(?:{_UNIT})")

# 引号包裹的 UI 名称：中文书名号/方头括号/直角引号/英文引号
_QUOTED_RE = re.compile(r"[「『【\"“]([^」』】\"”\n]{2,40})[」』】\"”]")

# 菜单路径：「A → B → C」。只在**单行**内、段为纯名称（不含 markdown、
# 冒号、句读）时认定。不能贪心跨行——否则会把「A → B，然后…」这类
# 叙述句当成路径，误报激增（实测 4→44）。
#
# 自由文本里的箭头链默认**不抽**（历史上放开后误报 4→44），只在两种
# 强锚定场景抽：
#   1. 引号内（「订单管理 → 新建订单」）——模型给入口基本都带引号；
#   2. 显式入口说法（入口：A → B / 路径：A → B）。
# 括号内的箭头链（「（供应商→仓库）」）是叙述，不抽。
_PATH_CHAIN = (
    r"[^\s→，。、；：:（）()\[\]【】「」『』\"“”*`\n]{1,18}"
    r"(?:\s*→\s*[^\s→，。、；：:（）()\[\]【】「」『』\"“”*`\n]{1,18})+"
)
# 显式入口：`入口：订单管理 → 新建订单`。菜单/路径/位置同理；
# 「进入」「点开」后面常跟叙述句，不放锚定词里。
_CUE_PATH_RE = re.compile(rf"(?:入口|路径|菜单|导航)\s*[：:]\s*({_PATH_CHAIN})")
_PATH_ARROW = "→"

# 标识符：驼峰、蛇形、全大写常量、反引号内容
_CAMEL_RE = re.compile(r"\b[a-z][a-z0-9]*[A-Z][a-zA-Z0-9]*\b")
_SNAKE_RE = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b")
_CAPS_RE = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b")
_BACKTICK_RE = re.compile(r"`([^`\n]{1,40})`")

# 这些「具体项」太泛，出现在任何系统里都不算编造，不纳入校验
_STOPWORDS = frozenset({
    "订单管理", "运单管理", "系统管理", "基础设置", "业务配置", "结算管理",
    "智能监控", "数据中心", "订单", "运单", "首页", "登录", "保存", "提交",
})


@dataclass
class SpecificItem:
    """抽取出的一个具体项。"""

    kind: str      # identifier / quoted / number / path
    text: str      # 原文
    normalized: str


@dataclass
class GroundingResult:
    """一次接地校验的结果。"""

    total: int = 0
    unsupported: list[SpecificItem] = field(default_factory=list)
    supported: list[SpecificItem] = field(default_factory=list)
    # 主卡回链模式：能在上下文里找到、但不在主卡（主要依据）里的具体项。
    # 这类不是凭空编造，而是跨卡拼凑信号；单独记录，不计入 unsupported。
    cross_card: list[SpecificItem] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        """没有不可回链的具体项即为通过。"""
        return not self.unsupported

    @property
    def unsupported_texts(self) -> list[str]:
        return [it.text for it in self.unsupported]

    @property
    def cross_card_texts(self) -> list[str]:
        return [it.text for it in self.cross_card]


def _normalize(text: str) -> str:
    """归一化：全角转半角（数字/字母）、去空白、去 markdown 强调符、小写。"""
    # NFKC 把全角数字字母转半角，% 等也有映射
    norm = unicodedata.normalize("NFKC", text)
    # 去掉 markdown 强调/代码标记：上下文里常写 **销售报表导入**、
    # `password`，若不去掉，答案里的纯文本会被误判为「上下文没有」。
    norm = norm.replace("*", "").replace("`", "").replace("「", "").replace("」", "")
    norm = norm.replace("『", "").replace("』", "").replace("【", "").replace("】", "")
    norm = re.sub(r"\s+", "", norm)
    return norm.lower()


def extract_specific_items(answer: str) -> list[SpecificItem]:
    """
    从答案文本中抽取可回链校验的具体项。

    抽取顺序：标识符 → 引号 UI 名（含菜单路径）→ 带单位数字。
    引号内含 → 的项按菜单路径做分段顺序校验，其余按原文子串校验。

    Args:
        answer: 模型生成的答案文本

    Returns:
        去重后的具体项列表（按首次出现顺序）
    """
    items: list[SpecificItem] = []
    seen: set[str] = set()

    def _add(kind: str, raw: str) -> None:
        raw = raw.strip()
        if not raw or raw in _STOPWORDS:
            return
        norm = _normalize(raw)
        if not norm or norm in seen:
            return
        seen.add(norm)
        items.append(SpecificItem(kind=kind, text=raw, normalized=norm))

    # 标识符（最硬的证据：字段名/常量，绝不会被自然语言撞车）
    # 反引号内容：若是 JSON/代码片段（含 { } : "），**不整块校验**——
    # 模型常把「value5」和它后面的示例 JSON 拼成一段 `` `"value5":{...}` ``，
    # 这种拼接在资料里当然搜不到，但信息本身没错。块内的标识符/数值已由
    # 下面的 camel/snake/caps 与数字规则单独抽取，足够校验。
    for m in _BACKTICK_RE.finditer(answer):
        inner = m.group(1)
        if any(ch in inner for ch in '{}:"'):
            continue
        _add("identifier", inner)
    for regex in (_CAMEL_RE, _SNAKE_RE, _CAPS_RE):
        for m in regex.finditer(answer):
            _add("identifier", m.group(0))

    # 引号内 UI 名称；含 → 的视为菜单路径，用分段顺序匹配
    # （不在自由文本里单独抽路径：会把「A→B，然后……」这类叙述误当路径，
    #   实测误报 4→44。路径靠引号锚定即可，模型给的入口基本都带引号）。
    for m in _QUOTED_RE.finditer(answer):
        name = m.group(1)
        kind = "path" if _PATH_ARROW in name else "quoted"
        _add(kind, name)

    # 无引号的显式入口（「入口：订单管理 → 新建订单」「路径：A → B」）：
    # 这是问题清单 #20 的硬校验主场景——模型会不会把菜单路径写全、写对。
    # 必须有锚定词，纯自由文本箭头仍是叙述，不抽。
    for m in _CUE_PATH_RE.finditer(answer):
        _add("path", m.group(1))

    # 带单位数字
    for m in _NUM_RE.finditer(answer):
        _add("number", m.group(0))

    return items


def verify_grounding(answer: str, context: str) -> GroundingResult:
    """
    校验答案里的具体项是否都能在上下文中找到出处。

    Args:
        answer: 模型生成的答案
        context: 喂给模型的上下文（Prompt 里的知识库部分或整段 Prompt）

    Returns:
        GroundingResult；unsupported 为在上下文里找不到的具体项
    """
    items = extract_specific_items(answer)
    ctx_norm = _normalize(context)

    result = GroundingResult(total=len(items))
    for it in items:
        if _item_in_context(it, ctx_norm):
            result.supported.append(it)
        else:
            result.unsupported.append(it)

    return result


def verify_grounding_primary(
    answer: str,
    primary_context: str,
    context: str,
) -> GroundingResult:
    """
    主卡回链校验：在整段上下文校验基础上，区分「主卡依据」与「其它卡」。

    为什么需要：现有校验只查「是否出现在整段上下文（哪张卡都行）」，
    抓不住跨卡拼凑——模型把补充卡/关联卡里的片段拼成本题的主答案，
    逐字都能对上。这里对能找到出处的具体项，额外要求在**主要依据
    （documents[0]）**的文本里也能回链；只出现在其它卡里的记为
    cross_card，供 trace 统计与后续降级/标注。

    Args:
        answer: 模型生成的答案
        primary_context: 主卡（主要依据）的文本
        context: 喂给模型的全部知识库上下文

    Returns:
        GroundingResult；unsupported 为任何卡都找不到的项，
        cross_card 为仅出现在非主卡的项
    """
    result = verify_grounding(answer, context)
    if not primary_context or not primary_context.strip():
        # 无主卡文本时不做跨卡区分（全部视为可回链到整段上下文）
        return result
    primary_norm = _normalize(primary_context)
    for it in result.supported:
        if not _item_in_context(it, primary_norm):
            result.cross_card.append(it)
    return result


def _item_in_context(it: SpecificItem, ctx_norm: str) -> bool:
    """
    单个具体项是否能在归一化上下文里找到出处。

    - 普通项：归一化后子串匹配。
    - 数字：额外容忍 300 / 300.00 等价写法。
    - 菜单路径：逐段按顺序找，段间允许上下文用 / 、 等分隔
      （答案「销售报表导入」在「收单中心 → 销售报表导入」里，
      上下文可能写成「收单中心 → **销售报表导入**」或「收单中心/销售报表导入」）。
    """
    if it.kind == "path":
        segs = [_normalize(s) for s in re.split(r"→|/|、|\|", it.text) if _normalize(s)]
        if len(segs) < 2:
            return it.normalized in ctx_norm
        pos = 0
        for seg in segs:
            idx = ctx_norm.find(seg, pos)
            if idx < 0:
                return False
            pos = idx + len(seg)
        return True

    if it.normalized in ctx_norm:
        return True
    if it.kind == "number":
        num = re.match(r"(\d+(?:\.\d+)?)", it.normalized)
        if num:
            return _number_variant_in(num.group(1), ctx_norm)
    return False


def _number_variant_in(num: str, ctx_norm: str) -> bool:
    """数字等价形匹配：去掉小数尾零后是否存在于上下文。"""
    try:
        val = float(num)
    except ValueError:
        return False
    for cand in {num, f"{val:g}", str(int(val)) if val == int(val) else num}:
        if cand and cand in ctx_norm:
            return True
    return False

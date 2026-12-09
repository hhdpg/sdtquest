"""补卡表单模型（非技术人可用的表单 ↔ 卡片 dict 转换与分档校验）。

为什么需要这一层
----------------
让业务/产品/测试直接改 YAML 是不可用的：英文字段、缩进敏感、删一个字符
就解析失败。本模块把卡片拆成「人能看懂的中文表单字段」，由代码负责拼成
合法的卡片 dict——结构永远合法，不会因为手误破坏格式。

两种卡型，门槛不同
------------------
- simple（简单问答 FAQ）：用户日常「一句话能答清」的问题。只需「标题 + 一句话
  答案」，anchors 自动从问题挖，source_ref/owner/expires_at 一律不强制。
  现有厚卡 schema 要求 body≥60/source_ref 非空/anchors≥3，对这类问题根本
  填不出来，故按卡型放宽。
- full（完整业务卡）：操作流程/规则/排障，仍走原有严格校验。

字段分三档
----------
- 必填（表单直接露出）
- 选填（收进「高级」折叠）
- 自动生成（用户不填：card_id、anchors、verified_at、owner 等由后台补）
"""

from __future__ import annotations

import hashlib
import re
from datetime import date

import yaml

SIMPLE = "simple"
FULL = "full"


def _slug(question: str) -> str:
    """由问题生成稳定的 card_id 片段（中文不可转，用指纹兜底）。"""
    norm = (question or "").strip().rstrip("？?。.")
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:10]
    ascii_part = re.sub(r"[^a-z0-9]+", "-", norm.lower()).strip("-")[:20]
    return f"{ascii_part}-{digest}" if ascii_part else digest


# module → card_id 前缀（从现有 244 张卡反推的真实约定）。
_MODULE_PREFIX = {
    "订单": "order",
    "顺店通": "sdt",
    "顺店通-供应链": "sdt",
    "顺店通-同城急送": "sdt",
    "顺店通开放接口": "sdt",
    "履约中心": "perf",
    "阿迪运单": "adi",
    "人力资源": "hr",
    "组织": "org",
}
# 卡型 → id 中间段，与现有卡一致
_TYPE_SEG = {
    "task": "task", "rule": "rule", "trouble": "trouble",
    "glossary": "glossary", "flow": "flow", "faq": "faq", "state": "state",
}
# 业务域关键词 → 前缀（问题里命中时用来定域，module 没填也能归类）
_DOMAIN_HINTS = [
    ("组织", ("组织", "子组织", "一级组织", "部门")),
    ("订单", ("下单", "订单", "运单", "寄件", "收件", "POD", "签收", "发货")),
    ("账号", ("账号", "密码", "登录", "角色", "权限")),
    ("月结", ("月结", "月结卡号", "月结账号", "挂账")),
    ("工单", ("工单", "拦截", "转寄", "退回", "理赔", "破损", "遗失")),
    ("打印", ("面单", "打印", "打印机")),
    ("库存", ("库存", "仓库", "盘点", "WMS")),
]


def _ascii_tokens(text: str) -> str:
    """提取文本里的英文/数字串，拼成 id 片段；中文无法转时返回空。"""
    toks = re.findall(r"[a-zA-Z][a-zA-Z0-9]*|\d+", text or "")
    return "-".join(t.lower() for t in toks)[:24].strip("-")


def guess_card_id(
    question: str,
    module: str = "",
    card_type: str = "faq",
    id_hint: str = "",
) -> str:
    """
    自动生成可读、符合现有命名约定的 card_id。

    形如 ``org-faq-qiwetongbu``：前缀取自业务域（module 或问题关键词），
    中间段是卡型，末尾是英文关键词。现有 245 张卡全部是「可读英文 slug」、
    无序号，本函数照此规范生成。

    问题纯中文（无法转英文）时：
    - 若调用方给了 id_hint（业务在表单里填的可读后缀），用它；
    - 否则用稳定短哈希兜底（可读前缀仍在，避免随机 id）。

    Args:
        question: 用户原问题（语义来源）
        module: 业务域（可空，空则按问题关键词猜）
        card_type: 卡片类型（faq/task/rule/...）
        id_hint: 业务填的可读后缀（英文，可空）

    Returns:
        合法 card_id（^[a-z0-9]+-[a-z0-9-]+$，全小写）
    """
    # 1) 定域前缀：module 优先，其次问题关键词
    domain = ""
    for name, kws in _DOMAIN_HINTS:
        if any(k in (question or "") for k in kws):
            domain = name
            break
    prefix = _MODULE_PREFIX.get(module or "") or _MODULE_PREFIX.get(domain) or "faq"

    typ = _TYPE_SEG.get(card_type, "faq")

    # 2) 语义 slug：id_hint > 问题里的英文/数字 > 稳定短哈希
    slug = _ascii_tokens(id_hint) or _ascii_tokens(question)
    if len(slug) < 3:
        slug = hashlib.sha256((question or "").strip().encode("utf-8")).hexdigest()[:8]

    cid = f"{prefix}-{typ}-{slug}"[:60].strip("-")
    if not re.match(r"^[a-z0-9]+-[a-z0-9-]+$", cid):
        cid = f"faq-{hashlib.sha256((question or '').encode()).hexdigest()[:10]}"
    return cid


def auto_anchors(question: str, extra: str = "") -> list[str]:
    """
    从问题自动生成问法锚点（至少 1 个，通常是原问题本身）。

    Args:
        question: 用户原始问题
        extra: 用户补充的问法（逗号/顿号分隔，可选）

    Returns:
        锚点列表（去重、去空）
    """
    out: list[str] = []
    q = (question or "").strip()
    if q:
        out.append(q[:40])
    for part in re.split(r"[,，、;；\n]", extra or ""):
        p = part.strip()
        if p and p not in out:
            out.append(p[:40])
    return out or ["待补充"]


def card_to_form(card: dict) -> dict:
    """
    卡片 dict → 表单值（供看板预填）。

    Args:
        card: 卡片 dict

    Returns:
        表单字段 dict（中文语义）：
            kind: simple/full
            title/one_liner/body: 文本
            question_patterns: 多行文本
            module/source_ref/owner/expires_at: 高级项
    """
    body = str(card.get("body") or "")
    detail = str(card.get("detail") or "")
    patterns = card.get("question_patterns") or []
    source = card.get("source_ref") or []
    # 判定简单/完整：有 detail、或多来源、或正文明显长 → 视为完整卡
    kind = FULL if (detail or len(source) > 1 or len(body) > 200) else SIMPLE
    return {
        "kind": kind,
        "title": str(card.get("title") or ""),
        "one_liner": str(card.get("one_liner") or ""),
        "body": body or detail,
        "question_patterns": "\n".join(str(p) for p in patterns),
        "module": str(card.get("module") or ""),
        "source_ref": "\n".join(str(s) for s in source),
        "owner": str(card.get("owner") or ""),
        "expires_at": str(card.get("expires_at") or ""),
        "card_id_hint": "",
        "_question": card.get("_question") or "",
    }


def form_to_card(form: dict, *, base_card: dict | None = None) -> dict:
    """
    表单值 → 卡片 dict（构造合法结构，供落库/校验）。

    card_id / type / anchors / verified_at 自动生成或沿用 base_card，用户不填。

    Args:
        form: 表单字段（见 card_to_form）
        base_card: 原卡（amend 时保留 card_id/related 等未在表单暴露的字段）

    Returns:
        卡片 dict
    """
    base = dict(base_card or {})
    question = str(form.get("_question") or form.get("title") or "")
    kind = form.get("kind") or SIMPLE

    body = str(form.get("body") or "").strip()
    one_liner = str(form.get("one_liner") or "").strip()

    # question_patterns：多行 → 列表
    patterns = [
        p.strip() for p in str(form.get("question_patterns") or "").splitlines()
        if p.strip()
    ]
    # source_ref：多行 → 列表
    sources = [
        s.strip() for s in str(form.get("source_ref") or "").splitlines()
        if s.strip()
    ]
    # anchors：自动从问题 + 各问法挖（合并去重）
    anchors = auto_anchors(question, "，".join(patterns))
    if base.get("anchors"):
        # amend 时保留老卡已有锚点，避免丢召回
        for a in base["anchors"]:
            if str(a) not in anchors:
                anchors.append(str(a))

    card: dict = {
        "card_id": base.get("card_id") or guess_card_id(
            question, module=str(form.get("module") or base.get("module") or ""),
            card_type=base.get("type") or ("faq" if kind == SIMPLE else "task"),
            id_hint=str(form.get("card_id_hint") or ""),
        ),
        "type": base.get("type") or ("faq" if kind == SIMPLE else "task"),
        "title": str(form.get("title") or question)[:40],
        "one_liner": one_liner,
        "body": body,
        "anchors": anchors,
        "module": str(form.get("module") or base.get("module") or ""),
        "source_ref": sources or None,
        "owner": str(form.get("owner") or base.get("owner") or ""),
        "verified_at": base.get("verified_at") or date.today().isoformat(),
        "expires_at": str(form.get("expires_at") or "") or None,
    }
    if patterns:
        card["question_patterns"] = patterns
    # 保留 base 里未在表单暴露但检索需要的字段
    for k in ("related", "detail", "error_signatures", "preconditions", "fields", "scope"):
        if base.get(k):
            card[k] = base[k]
    # 清理空值（表单没填的选填项不写进卡，避免「空字段」污染）
    return {k: v for k, v in card.items() if v not in (None, "", [], {})}


def validate_form(form: dict) -> list[str]:
    """
    按卡型校验表单（人话错误提示，不用英文字段名）。

    simple：标题 + 一句话答案即可，其余选填。
    full：额外要求正文与来源，沿用严格口径。

    Args:
        form: 表单值

    Returns:
        错误列表（空 = 可入库）
    """
    errors: list[str] = []
    title = str(form.get("title") or "").strip()
    one = str(form.get("one_liner") or "").strip()
    body = str(form.get("body") or "").strip()
    kind = form.get("kind") or SIMPLE

    if not title:
        errors.append("请填写「问题标题」")
    if not one:
        errors.append("请填写「一句话答案」")
    elif len(one) > 80:
        errors.append(f"「一句话答案」太长了（{len(one)} 字），控制在 80 字内")
    if "【待补" in one or "【待补" in body:
        errors.append("还有【待补】占位符没填")

    if kind == FULL:
        if len(body) < 20:
            errors.append("完整业务卡的「详细说明」至少 20 字")
        sources = [s for s in str(form.get("source_ref") or "").splitlines() if s.strip()]
        if not sources:
            errors.append("完整业务卡请填写「来源」（可写文档名或后端模块）")
    return errors


def form_to_yaml(form: dict, base_card: dict | None = None) -> str:
    """
    表单 → 合法 YAML 文本（供 ReviewQueue 存储与 approve 走既有流程）。

    Args:
        form: 表单值
        base_card: 原卡（amend）

    Returns:
        YAML 文本
    """
    card = form_to_card(form, base_card=base_card)
    return dump_card_yaml(card)


def dump_card_yaml(card: dict) -> str:
    """
    把卡片 dict 序列化成**人类可读**的 YAML（多行文本用 block literal）。

    直接 yaml.safe_dump 会把含换行的 body 转成 `"a\\nb\\n"` 引号单行、把列表
    展平成紧凑格式，导致每次写卡都把整份文件重排、diff 噪音巨大、人也不好读。
    这里让多行字符串走 YAML block literal（``|``），列表保持缩进展开，
    与仓库里手写卡片的风格一致。

    Args:
        card: 卡片 dict

    Returns:
        可读的 YAML 文本
    """

    class _BlockDumper(yaml.SafeDumper):
        pass

    def _str_representer(dumper, data):
        # 多行且含换行 → block literal（保留可读性）；否则普通字符串
        if "\n" in data:
            return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
        return dumper.represent_scalar("tag:yaml.org,2002:str", data)

    _BlockDumper.add_representer(str, _str_representer)
    return yaml.dump(
        card, Dumper=_BlockDumper, allow_unicode=True, sort_keys=False,
        default_flow_style=False, width=100,
    )

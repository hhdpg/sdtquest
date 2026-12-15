"""知识卡校验核心（可复用）。

从 scripts/validate_cards.py 抽出纯校验规则，供两处共用：
    · scripts/validate_cards.py —— 命令行批量校验（CI / make 流程）
    · 看板「补卡待审」页 —— 单张草稿「通过」前的门禁

为什么独立成模块而不留在 scripts：
    审核要「不通过校验不许入库」，看板运行时必须能调用同一套规则；
    scripts 不是可导入的运行时依赖（历史上正是 scripts/card_loader 反向
    依赖的教训）。这里只放纯函数，不依赖 CLI、不自己读命令行参数。

核对 docs/knowledge-design-v2.md §4.3 的校验口径。
"""

import re
from pathlib import Path

from loguru import logger

REQUIRED_FIELDS = (
    "card_id", "type", "title", "one_liner", "body",
    "anchors", "module", "source_ref", "owner", "verified_at",
)

VALID_TYPES = {"glossary", "task", "rule", "state", "trouble", "flow", "faq"}

# 代码名泄漏检测：标题/一句话答案中不应出现这些形态
CODE_LEAK_PATTERNS = (
    (re.compile(r"\bus_[a-z_]+\b"), "表名"),
    (re.compile(r"\b[a-z]+[A-Z]\w*\b"), "驼峰标识符"),
    (re.compile(r"\b[A-Z][A-Z0-9_]{3,}\b"), "枚举常量"),
    (re.compile(r"/api/[a-zA-Z0-9/_-]+"), "接口路径"),
)

MIN_ONELINER_CHARS = 10
MAX_ONELINER_CHARS = 80
MIN_BODY_CHARS = 60
MAX_BODY_CHARS = 800          # body 是摘要层；细节放 detail，不受此限
MAX_DETAIL_CHARS = 8000       # detail 软上限，超出提示拆成多张卡
MIN_ANCHORS = 3

# 内容渐进的新字段：可为空，填了才校验格式，不阻断入库
OPTIONAL_LIST_FIELDS = ("question_patterns", "error_signatures", "preconditions")
MIN_QUESTION_PATTERNS = 3     # 填了则至少 3 条口语问法
MAX_QUESTION_PATTERN_CHARS = 40

# 预留字段：卡片 schema 里有、填写率也不低，但检索与 Prompt 组装都不读。
RESERVED_FIELDS = ("roles", "permissions")

# 草稿未填占位符可能落在这些文本字段里（人员/时间/来源最容易漏）
_PLACEHOLDER_SCAN_FIELDS = (
    "one_liner", "body", "detail", "owner", "expires_at", "source_ref", "module",
)


def validate_card(card: dict, path: Path | None = None) -> list[str]:
    """
    校验单张卡片。

    Args:
        card: 卡片数据
        path: 卡片文件路径（仅用于错误定位提示，可为 None）

    Returns:
        错误信息列表，空列表表示通过
    """
    errors: list[str] = []

    # 简单问答卡（faq、无 detail、来源≤1、正文短）：放宽厚卡口径。
    # 与「看板通过」的 validate_draft 共用同一判定，避免两套口径打架。
    if _is_simple_card(card):
        errors.extend(_validate_simple(card))
        # 卡型合法性仍要查
        if card.get("type") and card["type"] not in VALID_TYPES:
            errors.append(f"非法卡型: {card['type']}（应为 {sorted(VALID_TYPES)}）")
        # code 泄漏仍要查
        for field in ("title", "one_liner"):
            text = str(card.get(field, ""))
            for pattern, label in CODE_LEAK_PATTERNS:
                m = pattern.search(text)
                if m:
                    errors.append(f"{field} 含{label}，违反双视图规范: {m.group()}")
        return errors

    # 必填字段
    for f in REQUIRED_FIELDS:
        if not card.get(f):
            errors.append(f"缺少必填字段: {f}")

    if errors:
        return errors

    # 卡型合法
    if card["type"] not in VALID_TYPES:
        errors.append(f"非法卡型: {card['type']}（应为 {sorted(VALID_TYPES)}）")

    # 一句话答案长度
    one_liner = str(card["one_liner"])
    if len(one_liner) > MAX_ONELINER_CHARS:
        errors.append(f"one_liner 超过 {MAX_ONELINER_CHARS} 字（当前 {len(one_liner)}）")
    if len(one_liner) < MIN_ONELINER_CHARS:
        errors.append(f"one_liner 过短（当前 {len(one_liner)} 字）")

    # 正文长度
    # body 是「摘要层」：始终进 Prompt，上限仍有限制，避免单卡稀释语义。
    # 超出上限的细节应拆到 detail（详情层）——detail 按标题分块入索引、
    # 命中后只回填命中的块，不受此限制。
    body = str(card["body"])
    detail = str(card.get("detail") or "")
    total = len(body) + len(detail)
    if len(body) > MAX_BODY_CHARS:
        errors.append(
            f"body 长度 {len(body)} 字，超过摘要层上限 {MAX_BODY_CHARS}；"
            f"请把细节拆到 detail 字段（detail 不计入此上限）"
        )
    if len(detail) > MAX_DETAIL_CHARS:
        errors.append(
            f"detail 长度 {len(detail)} 字，超过 {MAX_DETAIL_CHARS}；"
            f"建议拆成多张卡，而不是继续堆长单卡"
        )
    if total < MIN_BODY_CHARS:
        errors.append(
            f"body+detail 合计 {total} 字，不足 {MIN_BODY_CHARS} 字"
        )

    # anchors 数量
    anchors = card["anchors"]
    if not isinstance(anchors, list):
        errors.append("anchors 应为列表")
    elif len(anchors) < MIN_ANCHORS:
        errors.append(f"anchors 至少 {MIN_ANCHORS} 个（当前 {len(anchors)}）")
    else:
        # anchors 必须是字符串；纯数字锚点无检索价值
        for a in anchors:
            if not isinstance(a, str):
                errors.append(f"anchors 含非字符串项: {a!r}（请加引号）")
            elif a.isdigit():
                errors.append(f"anchors 含纯数字项: {a}（无检索价值，建议删除）")

    # source_ref
    if not isinstance(card["source_ref"], list) or not card["source_ref"]:
        errors.append("source_ref 应为非空列表")
    else:
        for ref in card["source_ref"]:
            if not isinstance(ref, str):
                errors.append(
                    f"source_ref 应为字符串列表，当前含 {type(ref).__name__}: {ref!r}（请加引号）"
                )
                continue
            ref_str = ref
            # 裸 "#1.2" 这种脱离文件名的引用无法定位
            if ref_str.startswith("#"):
                errors.append(f"source_ref 缺少文件名: {ref_str}")
            # 路径含 .md# 但被 YAML 截断的迹象（长度异常短）
            elif len(ref_str) < 8:
                errors.append(f"source_ref 过短，可能被 YAML 截断: {ref_str}")

    # 代码名泄漏（只查用户可见的 title / one_liner）
    for field in ("title", "one_liner"):
        text = str(card.get(field, ""))
        for pattern, label in CODE_LEAK_PATTERNS:
            m = pattern.search(text)
            if m:
                errors.append(f"{field} 含{label}，违反双视图规范: {m.group()}")

    # 内容渐进字段：填了才校验，空值不阻断（逐卡补内容）
    for field in OPTIONAL_LIST_FIELDS:
        val = card.get(field)
        if val is None:
            continue
        if not isinstance(val, list):
            errors.append(f"{field} 应为列表")
            continue
        for item in val:
            if not isinstance(item, str):
                errors.append(f"{field} 含非字符串项: {item!r}")

    patterns = card.get("question_patterns") or []
    if patterns:
        if len(patterns) < MIN_QUESTION_PATTERNS:
            errors.append(
                f"question_patterns 已填写，至少 {MIN_QUESTION_PATTERNS} 条（当前 {len(patterns)}）"
            )
        for p in patterns:
            if isinstance(p, str) and len(p) > MAX_QUESTION_PATTERN_CHARS:
                errors.append(
                    f"question_patterns 单条超 {MAX_QUESTION_PATTERN_CHARS} 字: {p[:20]}…"
                )

    # scope：{"applies": [...], "not_applies": [...]}
    scope = card.get("scope")
    if scope is not None and not isinstance(scope, dict):
        errors.append("scope 应为映射（applies / not_applies）")

    # fields：字段名 → 含义
    fields = card.get("fields")
    if fields is not None and not isinstance(fields, dict):
        errors.append("fields 应为映射（字段名 → 含义）")

    # trouble 卡建议配报错原文（提示，不阻断）
    if card.get("type") == "trouble" and not card.get("error_signatures"):
        logger.warning("trouble 卡未配 error_signatures | card={}", card.get("card_id"))

    # card_id 格式
    if not re.match(r"^[a-z0-9]+-[a-z0-9-]+$", str(card["card_id"])):
        errors.append(f"card_id 格式建议为 module-cardtype-slug，当前: {card['card_id']}")

    return errors


def check_duplicates(cards: list[tuple[Path, dict]]) -> list[str]:
    """检查 card_id 重复"""
    seen: dict[str, Path] = {}
    errors: list[str] = []
    for path, card in cards:
        cid = card.get("card_id")
        if not cid:
            continue
        if cid in seen:
            errors.append(f"card_id 重复: {cid} （{seen[cid].name} 与 {path.name}）")
        else:
            seen[cid] = path
    return errors


def check_relations(cards: list[tuple[Path, dict]]) -> list[str]:
    """
    检查 related 关联的连通性。

    · 断链：related 指向不存在的 card_id
    · 孤立：既没有被别人引用，自己也没有 related
    · 单向：A 关联 B，但 B 没关联 A（只提示，不算错误）

    Args:
        cards: 卡片列表

    Returns:
        错误信息列表
    """
    all_ids: set[str] = {
        str(c.get("card_id")) for _, c in cards if c.get("card_id")
    }
    errors: list[str] = []
    incoming: dict[str, int] = {cid: 0 for cid in all_ids}

    for path, card in cards:
        cid = card.get("card_id")
        if not cid:
            continue
        for rel in (card.get("related") or []):
            if rel not in all_ids:
                errors.append(f"断链: {cid} → {rel}（目标卡片不存在）")
            else:
                incoming[rel] = incoming.get(rel, 0) + 1

    for path, card in cards:
        cid = card.get("card_id")
        if not cid:
            continue
        # 简单问答卡（一句话就能答清的小问题）不要求关联，单独成卡是常态
        if _is_simple_card(card):
            continue
        has_out = bool(card.get("related"))
        has_in = incoming.get(cid, 0) > 0
        if not has_out and not has_in:
            errors.append(f"孤立卡: {cid}（无任何关联，检索时无法串联上下文）")

    return errors


def check_expiry(cards: list[tuple[Path, dict]]) -> list[str]:
    """
    检查卡片有效期。

    卡片带 expires_at 字段用于声明知识有效期，之前无任何代码读取，
    会静默老化成错答案。这里在 CI 阶段暴露。

    Args:
        cards: 卡片列表

    Returns:
        错误信息列表（已过期为错误；30 天内到期为提示）
    """
    from datetime import date, datetime, timedelta

    today = date.today()
    warn_before = today + timedelta(days=30)
    errors: list[str] = []

    for path, card in cards:
        cid = card.get("card_id")
        raw = card.get("expires_at")
        if not cid or not raw:
            continue

        try:
            if isinstance(raw, datetime):
                expires = raw.date()
            elif isinstance(raw, date):
                expires = raw
            else:
                expires = date.fromisoformat(str(raw)[:10])
        except (TypeError, ValueError):
            errors.append(f"{cid} expires_at 格式无法解析: {raw}")
            continue

        if expires < today:
            errors.append(f"{cid} 已过期（{expires}），需复核更新")
        elif expires <= warn_before:
            logger.warning("卡片即将过期 | card={} | expires={}", cid, expires)

    return errors


def check_reserved_fields(cards: list[tuple[Path, dict]]) -> list[str]:
    """
    检查预留字段是否被误当成生效字段使用。

    当前唯一能自动判定的风险：卡片的 roles/permissions 写了，但检索层根本不读，
    会造成「以为做了权限隔离」——实际上所有群、所有角色都能命中全部知识。

    这里只做提示，不阻断；措辞明确「不生效」，避免维护者继续为它投入填写成本。

    Args:
        cards: 卡片列表

    Returns:
        提示信息列表（不计入失败）
    """
    notes: list[str] = []
    filled = sum(
        1 for _, c in cards
        if any(c.get(f) for f in RESERVED_FIELDS)
    )
    if filled:
        notes.append(
            f"{filled}/{len(cards)} 张卡填写了预留字段 "
            f"{'/'.join(RESERVED_FIELDS)}。⚠️ 检索层不读取这两个字段，"
            f"无任何权限隔离效果（权限感知检索见问题清单 #26，本轮未做）；"
            f"无需为此继续补填"
        )
    # question_patterns 已接入向量视图、BM25 与规则打分（#25），
    # 填充率仍低会让口语问法在三条通道上都吃亏。
    missing_patterns = sum(
        1 for _, c in cards
        if not c.get("question_patterns")
        and len(str(c.get("body") or "")) > 120
    )
    if missing_patterns:
        notes.append(
            f"{missing_patterns}/{len(cards)} 张厚卡未填 question_patterns，"
            f"口语化问法召回可能不足（可跑 scripts/backfill_question_patterns.py 预填后再人工审核）"
        )
    return notes


# 字段 → (是否已接入检索/Prompt, 说明)
_FIELD_USAGE: dict[str, tuple[bool, str]] = {
    "question_patterns": (
        True, "已进问法视图向量、BM25 字段权重、规则打分；填充率低会削弱口语召回",
    ),
    "detail": (
        True, "已进详情块视图与 Prompt 回填；填充率低说明长流程知识仍堆在 body",
    ),
    "error_signatures": (
        True, "已进问法视图与 BM25；排障类问题靠它字面命中报错原文",
    ),
    "preconditions": (True, "已进 Prompt（前置条件段）"),
    "fields": (True, "已进 Prompt（字段说明段）"),
    "scope": (True, "已进 Prompt（适用/不适用范围）"),
    "roles": (False, "预留未生效：检索层不读取，无权限隔离效果（见清单 #26）"),
    "permissions": (False, "预留未生效：检索层不读取，无权限隔离效果（见清单 #26）"),
}


def field_usage_report(cards: list[tuple[Path, dict]]) -> list[dict]:
    """
    逐字段统计填写率并标明是否真正生效（问题清单 #25）。

    区分两类「空转」：
        · 字段已接入但填充率低 → 应该补内容（影响召回/答案质量）；
        · 字段根本没接入 → 填了也没用（应停止要求填写，或后续接上）。

    Args:
        cards: 卡片列表

    Returns:
        [{field, filled, total, rate, active, note}]，按填写率升序
    """
    total = len(cards)
    out: list[dict] = []
    for field_name, (active, note) in _FIELD_USAGE.items():
        filled = sum(
            1 for _, c in cards
            if c.get(field_name) not in (None, "", [], {})
        )
        out.append({
            "field": field_name,
            "filled": filled,
            "total": total,
            "rate": round(filled / total, 3) if total else 0.0,
            "active": active,
            "note": note,
        })
    out.sort(key=lambda x: x["rate"])
    return out


def orphan_cards(cards: list[tuple[Path, dict]]) -> list[dict]:
    """
    列出「body 已接近上限却无 detail」的厚卡（长流程知识应下沉 detail）。

    与 card_warnings 的逐卡提示互补：这里是汇总视图，供面板展示「还有多少
    张卡该下沉」，不逐张刷屏。

    Args:
        cards: 卡片列表

    Returns:
        [{card_id, title, body_len}]，按 body 长度降序
    """
    rows: list[dict] = []
    for _, c in cards:
        body_len = len(str(c.get("body") or ""))
        if body_len >= 550 and not str(c.get("detail") or "").strip():
            rows.append({
                "card_id": str(c.get("card_id") or ""),
                "title": str(c.get("title") or ""),
                "body_len": body_len,
            })
    rows.sort(key=lambda x: x["body_len"], reverse=True)
    return rows


def card_warnings(card: dict) -> list[str]:
    """
    单张卡片的内容治理告警（不计失败，仅供维护者参考）。

    与 validate_card 的区别：错误拦截入库，告警只提示「离上限/最佳实践还差
    多少」。当前规则：body 已接近上限（≥550）却没有 detail——说明长流程
    知识在摘要层顶格，细节该下沉到 detail（否则只能靠拆卡/related 补）。

    Args:
        card: 卡片数据

    Returns:
        告警信息列表，空列表表示无需关注
    """
    warnings: list[str] = []
    body_len = len(str(card.get("body") or ""))
    has_detail = bool(str(card.get("detail") or "").strip())
    if body_len >= 550 and not has_detail:
        warnings.append(
            f"body {body_len} 字接近上限 {MAX_BODY_CHARS} 且无 detail，"
            f"建议把流程细节下沉到 detail（detail 单独分块入索引，不进 Prompt 预算）"
        )
    return warnings


def validate_draft(card: dict) -> list[str]:
    """
    校验单张待入库草稿（看板「通过」前的门禁）。

    分档校验（2026-12 起）：
    - 简单问答卡（type=faq 且无 detail、来源≤1、正文较短）：用户日常
      「一句话能答清」的问题，只要求「标题 + 一句话答案 + 正文非空」，
      不强制 anchors≥3 / body≥60 / source_ref 非空——原先的厚卡口径对
      这类问题填不出来。
    - 完整业务卡：沿用 validate_card 的严格口径。

    两类都拦截【待补】占位符残留，防止骨架直接入索引。占位符检查覆盖
    全部文本字段（不止正文）：owner/expires_at 里的占位符会落成
    「负责人=【待补】」「有效期无法解析」的脏卡，此前正是漏检点。

    Args:
        card: 草稿卡片 dict

    Returns:
        错误信息列表，空列表表示可入库
    """
    errors = validate_card(card)
    blob = " ".join(
        str(card.get(f) or "") for f in _PLACEHOLDER_SCAN_FIELDS
    )
    if "【待补" in blob:
        errors.append("仍有【待补】占位符未填（正文/负责人/有效期等），请补全后再提交")
    return errors


def _is_simple_card(card: dict) -> bool:
    """判定简单问答卡：faq 且无 detail、来源不超过 1、正文较短。"""
    if card.get("type") != "faq":
        return False
    if card.get("detail"):
        return False
    if len(card.get("source_ref") or []) > 1:
        return False
    return len(str(card.get("body") or "")) <= 200


def _validate_simple(card: dict) -> list[str]:
    """简单问答卡的放宽度校验。"""
    errors: list[str] = []
    if not str(card.get("title") or "").strip():
        errors.append("缺少必填：标题")
    if not str(card.get("one_liner") or "").strip():
        errors.append("缺少必填：一句话答案")
    if not str(card.get("body") or card.get("detail") or "").strip():
        errors.append("缺少必填：正文（简单问答至少要一句说明）")
    return errors

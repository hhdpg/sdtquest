"""知识卡片加载与转换（运行时可用的唯一实现）。

为什么放在 src 而不是 scripts：
    线上检索、启动自检、建库脚本、评估脚本都要用同一份「卡片 → 检索视图 /
    KnowledgeItem」的转换逻辑。历史上该实现放在 scripts/，导致 src 运行时
    `from scripts.card_loader import ...` 形成反向依赖（部署须连 scripts 一起
    打包、分层被破坏）。现统一收敛到 src.rag，scripts 侧保留薄转发以兼容旧入口。

向量化文本的取舍（2026-11 实测，GLM embedding-3，20 条真实问法）：
    · 只用 one_liner + body：top1 命中 16/20
    · 加上 title + anchors：  top1 命中 18/20
    原因是 title 与 anchors 写的就是「用户会怎么问」，
    而 one_liner/body 写的是「答案」，两者语义空间不同。
    卡片正文本身不重复标题（已校验），因此这里加进来不会引入冗余。
"""

from pathlib import Path

import hashlib
import json

import yaml
from loguru import logger

from src.domain.enums import KnowledgeType
from src.domain.models import CardView, KnowledgeItem
from src.rag.chunking import chunk_text

# 卡型 → KnowledgeType 的映射（写入向量库时用）
TYPE_MAP: dict[str, KnowledgeType] = {
    "task": KnowledgeType.PAGE,
    "rule": KnowledgeType.MANUAL,
    "trouble": KnowledgeType.MANUAL,
    "glossary": KnowledgeType.MANUAL,
    "flow": KnowledgeType.WORKFLOW,
    "state": KnowledgeType.MANUAL,
    "faq": KnowledgeType.MANUAL,
}


def load_cards(root: Path) -> list[dict]:
    """
    加载卡片目录下全部 YAML。

    Args:
        root: 卡片根目录

    Returns:
        卡片 dict 列表（按文件名排序，保证建库顺序稳定）
    """
    cards: list[dict] = []
    for p in sorted(root.rglob("*.yaml")):
        try:
            d = yaml.safe_load(p.read_text(encoding="utf-8"))
        except yaml.YAMLError as e:
            logger.warning("卡片解析失败 | file={} | error={}", p.name, e)
            continue
        if isinstance(d, dict) and d.get("card_id"):
            cards.append(d)
    return cards


def build_embedding_text(card: dict) -> str:
    """
    拼接用于向量化的文本。

    顺序：标题(含用户问法) → 一句话答案 → 正文 → 关键词。
    标题和 anchors 必须进来，否则用户换个说法提问就召不回。

    Args:
        card: 卡片 dict

    Returns:
        供 embedding 使用的文本
    """
    anchors = [str(a) for a in (card.get("anchors") or [])]

    parts = [card.get("title", "").strip()]
    one_liner = (card.get("one_liner") or "").strip()
    if one_liner:
        parts.append(one_liner)
    body = (card.get("body") or "").strip()
    if body:
        parts.append(body)
    if anchors:
        parts.append("关键词：" + "、".join(anchors))

    return "\n\n".join(p for p in parts if p)


def compute_fingerprint(cards: list[dict]) -> str:
    """
    计算卡片集合的内容指纹。

    对每张卡按其「参与检索的内容」生成独立 hash，再整体排序聚合，
    得到与「顺序无关、与内容相关」的集合指纹。用于判断索引是否与
    当前卡片一致：卡片任一字段变化，指纹就会变。

    Args:
        cards: 卡片 dict 列表

    Returns:
        16 进制 sha256 前缀（前 16 位足够区分）
    """
    per_card = []
    for c in sorted(cards, key=lambda x: str(x.get("card_id", ""))):
        # 跳过非法卡（无 card_id），与 load_cards 的过滤口径一致，避免抛错
        if not c.get("card_id"):
            continue
        # 用参与向量化的视图文本作为内容签名，等同「检索会看到的全部内容」
        texts = [v.text for v in build_views(c)]
        digest = hashlib.sha256(
            "\n".join(texts).encode("utf-8")
        ).hexdigest()
        per_card.append(f"{c.get('card_id', '')}:{digest}")
    joined = "\n".join(per_card)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


def write_manifest(
    path: Path,
    provider: str,
    card_count: int,
    fingerprint: str,
) -> None:
    """
    写入索引清单（manifest），记录本次建库对应的卡片指纹。

    Args:
        path: manifest 文件路径
        provider: local / glm
        card_count: 卡片数量
        fingerprint: 卡片集合指纹
    """
    from datetime import datetime

    data = {
        "provider": provider,
        "card_count": card_count,
        "fingerprint": fingerprint,
        "built_at": datetime.now().isoformat(timespec="seconds"),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def read_manifest(path: Path) -> dict | None:
    """
    读取索引清单。

    Args:
        path: manifest 文件路径

    Returns:
        manifest dict；文件不存在或损坏时返回 None
    """
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (json.JSONDecodeError, OSError):
        return None


def to_knowledge_item(card: dict) -> KnowledgeItem:
    """
    卡片 dict → KnowledgeItem（写入向量库）。

    content 同时承担两个角色：向量库里的 document 字段。
    这里存 one_liner + body（不含标题与 anchors），
    因为标题会由 ContextAssembler 单独输出，避免 prompt 内重复。
    向量化用的是 build_embedding_text()，与 content 分离。

    Args:
        card: 卡片 dict

    Returns:
        KnowledgeItem
    """
    content = f"{card.get('one_liner', '')}\n\n{card.get('body', '')}".strip()
    anchors = [str(a) for a in (card.get("anchors") or [])]
    related = [str(r) for r in (card.get("related") or []) if r]
    detail = str(card.get("detail") or "").strip()

    return KnowledgeItem(
        id=card["card_id"],
        type=TYPE_MAP.get(card.get("type", ""), KnowledgeType.MANUAL),
        title=card.get("title", ""),
        content=content,
        page_name=card.get("module", ""),
        page_path=card.get("entry_path", ""),
        tags=anchors,
        source_file="; ".join(str(s) for s in (card.get("source_ref") or [])),
        one_liner=card.get("one_liner"),
        module=card.get("module"),
        related=related,
        detail=detail,
        question_patterns=[str(p) for p in (card.get("question_patterns") or []) if p],
        error_signatures=[str(e) for e in (card.get("error_signatures") or []) if e],
        scope=card.get("scope") or {},
        preconditions=[str(p) for p in (card.get("preconditions") or []) if p],
        fields=card.get("fields") or {},
    )


def _view_prefix(card: dict) -> str:
    """视图文本前缀：让块脱开卡片也能被读懂，同时给检索一点卡上下文。"""
    module = str(card.get("module") or "").strip()
    card_type = str(card.get("type") or "").strip()
    title = str(card.get("title") or "").strip()
    head = "/".join(p for p in (module, card_type) if p)
    return f"[{head}] {title}".strip() if head or title else ""


def build_views(card: dict) -> list[CardView]:
    """
    把一张卡拆成检索视图（每个视图对应向量库中的一条记录）。

    三类视图:
        · qa      问法视图：title + anchors + question_patterns
        · summary 结论视图：title + one_liner
        · detail  正文块视图：detail 按标题切块，为空时回退 body

    为什么 qa 视图不含 body:
        body 是答案，混进问法视图会稀释「用户会怎么问」的语义。

    Args:
        card: 卡片 dict

    Returns:
        CardView 列表（至少 3 个：qa/summary/detail 各 1）
    """
    cid = card["card_id"]
    title = str(card.get("title") or "").strip()
    one_liner = str(card.get("one_liner") or "").strip()
    anchors = [str(a) for a in (card.get("anchors") or []) if a]
    patterns = [str(p) for p in (card.get("question_patterns") or []) if p]
    errors = [str(e) for e in (card.get("error_signatures") or []) if e]
    module = str(card.get("module") or "").strip()
    card_type = str(card.get("type") or "").strip()
    expires_at = str(card.get("expires_at") or "")

    base_meta = {
        "card_id": cid,
        "type": card_type,
        "module": module,
        "title": title,
        # tags 进 metadata：稀疏检索按「标题/锚点/正文」字段加权命中，
        # 视图化后 anchors 只在 qa 视图文本里，需要从 metadata 取回。
        "tags": ",".join(anchors),
        # 报错原文进 metadata：精确通道（阶段 B）可直接做子串强匹配。
        "error_signatures": "|".join(errors),
        "expires_at": expires_at,
    }

    views: list[CardView] = []

    # ── 问法视图 ──
    # 报错原文并入问法视图：用户常直接粘贴报错来问，把报错原文也当「问法」
    # 才能让「当前时间不在店铺配送时间内」这类精确报错召回对应卡。
    qa_parts = [title] + anchors + patterns + errors
    qa_text = "\n".join(p for p in qa_parts if p).strip()
    if qa_text:
        views.append(CardView(
            vector_id=f"{cid}#qa",
            card_id=cid,
            view="qa",
            text=qa_text,
            metadata={**base_meta, "view": "qa", "chunk_index": -1, "chunk_title": ""},
        ))

    # ── 结论视图 ──
    # body 是摘要层、detail 是长内容；summary 视图只取标题+一句话答案会让
    # 「答案其实写在 detail 里」的长流程知识在摘要侧召回不到。追加 detail
    # 前 200 字（仅影响向量文本，不进 Prompt），让长卡在两头都能被语义命中。
    detail_head = str(card.get("detail") or "").strip()[:200]
    summary_text = "\n".join(
        p for p in (
            f"[{module}/{card_type}]" if module else "",
            title,
            one_liner,
            detail_head,
        ) if p
    )
    if summary_text.strip():
        views.append(CardView(
            vector_id=f"{cid}#summary",
            card_id=cid,
            view="summary",
            text=summary_text.strip(),
            metadata={**base_meta, "view": "summary", "chunk_index": -1, "chunk_title": ""},
        ))

    # ── 正文块视图：detail 优先，为空回退 body ──
    source = str(card.get("detail") or "").strip() or str(card.get("body") or "").strip()
    prefix = _view_prefix(card)
    for chunk in chunk_text(source):
        block = f"{prefix}\n{chunk.text}".strip() if prefix else chunk.text
        views.append(CardView(
            vector_id=f"{cid}#detail#c{chunk.index}",
            card_id=cid,
            view="detail",
            text=block,
            chunk_index=chunk.index,
            chunk_title=chunk.title,
            metadata={
                **base_meta,
                "view": "detail",
                "chunk_index": chunk.index,
                "chunk_title": chunk.title,
            },
        ))

    return views

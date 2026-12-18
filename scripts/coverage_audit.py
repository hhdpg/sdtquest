#!/usr/bin/env python3
"""P2-3 知识覆盖审计：资料库章节 vs 卡片 source_ref 对账。

输入：
    · data/manuals 下已转 markdown 的原始资料（按 Markdown 标题切章节）
    · data/cards 全部卡片（按 source_ref 是否引用该资料名，或 anchors/title
      是否提到该章节主题）

输出：
    · 哪些资料章节「完全没被任何卡片引用」（长尾未入卡）
    · 按资料分组统计已入卡章节数 / 未入卡章节数
    · 未入卡清单（按章节字数从高到低），可选追加写入 knowledge-gaps 建议文件

用法:
    uv run scripts/coverage_audit.py                 # 打印概览
    uv run scripts/coverage_audit.py --json out.json # 导出明细
    uv run scripts/coverage_audit.py --write-gaps    # 把未入卡章节写入 docs/notes/knowledge-gaps.md 末尾
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import yaml

MANUALS_ROOT = Path("data/manuals")
CARDS_ROOT = Path("data/cards")
GAPS_PATH = Path("docs/notes/knowledge-gaps.md")
MIN_SECTION_CHARS = 60


def _load_cards() -> list[dict]:
    cards: list[dict] = []
    for p in sorted(CARDS_ROOT.rglob("*.yaml")):
        try:
            d = yaml.safe_load(p.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            continue
        if isinstance(d, dict) and d.get("card_id"):
            cards.append(d)
    return cards


def _doc_keys(path: Path) -> list[str]:
    """资料名与常见变体（用于匹配卡片 source_ref / title / anchors）。"""
    stem = path.stem
    key = re.sub(r"^\d+[_\-.、]\s*", "", stem)   # 去掉 01_ 这类数字前缀
    keys = {stem, key, stem.replace("_", ""), key.replace("_", "")}
    # 去掉括号注记（如「（含供应链服务）」）
    no_paren = re.sub(r"[（(].*?[）)]", "", key)
    if no_paren.strip():
        keys.add(no_paren.strip())
    return [k for k in keys if len(k) >= 2]


def _sections(path: Path) -> list[dict]:
    """按 Markdown 标题抽章节（只取标题行 + 正文，粗粒度）。"""
    lines = path.read_text(encoding="utf-8").split("\n")
    out: list[dict] = []
    heading = ""
    buf: list[str] = []

    def flush() -> None:
        nonlocal buf
        body = "\n".join(buf).strip()
        if heading and len(body) >= MIN_SECTION_CHARS:
            out.append({"title": heading, "chars": len(body), "body": body[:200]})
        buf = []

    for line in lines:
        m = re.match(r"^(#{1,4})\s+(.*)$", line.strip())
        if m:
            flush()
            heading = m.group(2).strip()
            continue
        buf.append(line)
    flush()
    return out


def _card_text(card: dict) -> str:
    parts = [
        str(card.get("title") or ""),
        str(card.get("one_liner") or ""),
        " ".join(str(a) for a in (card.get("anchors") or [])),
        " ".join(str(s) for s in (card.get("source_ref") or [])),
        str(card.get("body") or "")[:300],
    ]
    return " ".join(parts)


def main() -> int:
    parser = argparse.ArgumentParser(description="资料库章节 vs 卡片覆盖审计")
    parser.add_argument("--json", type=Path, default=None)
    parser.add_argument("--write-gaps", action="store_true")
    args = parser.parse_args()

    cards = _load_cards()
    card_texts = [(c.get("card_id", ""), _card_text(c).lower()) for c in cards]

    files = [p for p in sorted(MANUALS_ROOT.rglob("*.md"))
             if "_raw" not in p.parts and not p.name.startswith(".")]

    by_doc: dict[str, dict] = {}
    all_uncovered: list[dict] = []
    for p in files:
        keys = [k.lower() for k in _doc_keys(p)]
        cited_cards = [cid for cid, txt in card_texts if any(k in txt for k in keys)]
        sections = _sections(p)
        covered_sections = 0
        uncovered: list[dict] = []
        for sec in sections:
            title = sec["title"].lower()
            # 章节标题的关键词是否出现在引用该资料的卡或任意卡里
            topic_hit = any(
                title[:12] and title[:12] in txt for _, txt in card_texts
            )
            if cited_cards or topic_hit:
                covered_sections += 1
            else:
                uncovered.append(sec)
        by_doc[p.stem] = {
            "cards_citing_doc": len(cited_cards),
            "sections": len(sections),
            "covered_sections": covered_sections,
            "uncovered_sections": len(uncovered),
        }
        for sec in uncovered:
            all_uncovered.append({
                "doc": p.stem,
                "section": sec["title"],
                "chars": sec["chars"],
            })

    total_sections = sum(v["sections"] for v in by_doc.values())
    total_uncovered = len(all_uncovered)
    print(f"资料 {len(files)} 份 · 章节 {total_sections} 个 · "
          f"未被任何卡片引用 {total_uncovered} 个 "
          f"({(total_uncovered / total_sections * 100) if total_sections else 0:.0f}%)")
    print("\n按资料：")
    for name, v in sorted(by_doc.items(), key=lambda kv: -kv[1]["uncovered_sections"]):
        print(f"  {name[:34]:<36} 章节 {v['sections']:3d} · 未入卡 {v['uncovered_sections']:3d} · "
              f"被卡引用 {v['cards_citing_doc']:3d} 张")

    all_uncovered.sort(key=lambda x: -x["chars"])
    if all_uncovered:
        print("\n未入卡章节 Top 20（按字数）：")
        for u in all_uncovered[:20]:
            print(f"  {u['chars']:4d}字  [{u['doc']}] {u['section'][:50]}")

    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps({
            "documents": by_doc,
            "uncovered": all_uncovered,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n明细已写入 {args.json}")

    if args.write_gaps and all_uncovered:
        lines = ["\n\n---\n\n## P2-3 覆盖审计：未入卡资料章节（自动生成）\n"]
        for u in all_uncovered[:80]:
            lines.append(f"- [{u['doc']}] {u['section']}（{u['chars']} 字）")
        with GAPS_PATH.open("a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        print(f"\n已追加 {min(len(all_uncovered), 80)} 条到 {GAPS_PATH}")

    return 0


if __name__ == "__main__":
    sys.exit(main())

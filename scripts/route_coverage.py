#!/usr/bin/env python3
"""路由 × 卡片覆盖率盘点。

用途：
    「知识库答不出很多问题」需要一个可验收的边界。前端菜单就是这条边界：
    201 条真实路由 = 用户能在系统里看到的全部功能入口。
    本脚本把路由与现有卡片交叉，输出谁已覆盖、谁完全没卡、谁只有薄覆盖。

匹配方式（三级，从严到宽）：
    1. 卡片 entry_path 的菜单文案命中路由的「父菜单 → 子菜单」
    2. 卡片 entry_path 的末级菜单名命中路由末级菜单名
    3. 卡片 anchors 里出现路由菜单名（覆盖类，只作参考）

用法:
    uv run scripts/route_coverage.py
    uv run scripts/route_coverage.py --facts data/code_facts/facts.json --json out.json
"""

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import yaml


def load_cards(cards_root: Path) -> list[dict]:
    """加载全部卡片 YAML。"""
    cards: list[dict] = []
    for p in sorted(cards_root.rglob("*.yaml")):
        try:
            data = yaml.safe_load(p.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            continue
        if isinstance(data, dict) and data.get("card_id"):
            data["_file"] = str(p.relative_to(cards_root.parent.parent))
            cards.append(data)
    return cards


def _norm(text: str) -> str:
    """归一化菜单文案：去掉箭头两侧空白与分隔符。"""
    return "".join(str(text).split()).replace("→", "").replace(">", "")


def route_leaf(route: dict) -> str:
    """路由的末级菜单名。"""
    return route["menu_title"]


def match_route(route: dict, cards: list[dict]) -> dict:
    """
    判断一条路由被哪些卡片覆盖。

    Args:
        route: 路由事实
        cards: 全部卡片

    Returns:
        {"exact": [...], "leaf": [...], "anchor": [...]}，元素为 card_id
    """
    leaf = _norm(route_leaf(route))
    menu = _norm(route["menu_path"])
    root = _norm(route.get("menu_root") or "")
    exact, by_leaf, by_anchor = [], [], []
    for card in cards:
        entry_raw = str(card.get("entry_path") or "")
        entry = _norm(entry_raw)
        if entry and (entry == menu or menu.endswith(entry) or entry.endswith(menu)):
            exact.append(card["card_id"])
            continue

        # 拆出卡片的「父菜单」与「末级菜单」。
        # 只看末级会误判：叶子名「下单」两字，会把
        # 「微信小程序 → 顺店通 → 下单」也算成覆盖「阿迪运单管理 → 下单」。
        # 因此父菜单不同则不算覆盖（父菜单为空视为通用卡，不做限制）。
        card_root = _norm(entry_raw.split("→")[0]) if "→" in entry_raw else ""
        card_tail = entry_raw.split("→")[-1] if "→" in entry_raw else entry_raw
        segments = [_norm(s) for s in re.split(r"[/、,，]", card_tail) if _norm(s)]
        root_ok = (not card_root) or (not root) or card_root == root

        if leaf and root_ok and any(seg == leaf for seg in segments):
            by_leaf.append(card["card_id"])
            continue

        anchors = [_norm(a) for a in (card.get("anchors") or [])]
        if leaf and any(leaf == a or (len(leaf) >= 3 and leaf in a) for a in anchors):
            by_anchor.append(card["card_id"])
    return {"exact": exact, "leaf": by_leaf, "anchor": by_anchor}


def main() -> None:
    parser = argparse.ArgumentParser(description="路由覆盖率盘点")
    parser.add_argument("--facts", type=Path, default=Path("data/code_facts/facts.json"))
    parser.add_argument("--cards", type=Path, default=Path("data/cards"))
    parser.add_argument("--json", type=Path, default=Path("data/code_facts/coverage.json"))
    args = parser.parse_args()

    facts = json.loads(args.facts.read_text(encoding="utf-8"))
    cards = load_cards(args.cards)
    visible = [r for r in facts["routes"] if not r["hidden"]]

    rows: list[dict] = []
    for route in visible:
        m = match_route(route, cards)
        covered = m["exact"] or m["leaf"]
        rows.append({
            "menu_path": route["menu_path"],
            "route_path": route["route_path"],
            "buttons": len(route["buttons"]),
            "card_count": len(covered),
            "card_ids": covered,
            "anchor_only": m["anchor"] if not covered else [],
            "page_file": route["page_file"],
        })

    covered = [r for r in rows if r["card_count"] > 0]
    uncovered = [r for r in rows if r["card_count"] == 0]
    anchor_hits = [r for r in uncovered if r["anchor_only"]]

    summary = {
        "visible_routes": len(rows),
        "covered": len(covered),
        "uncovered": len(uncovered),
        "uncovered_but_anchor_hit": len(anchor_hits),
        "coverage_rate": round(len(covered) / len(rows) * 100, 1) if rows else 0.0,
        "rows": rows,
    }
    args.json.parent.mkdir(parents=True, exist_ok=True)
    args.json.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"可见路由 {len(rows)} 条 · 已覆盖 {len(covered)} "
          f"· 未覆盖 {len(uncovered)} · 覆盖率 {summary['coverage_rate']}%")

    # 按模块汇总未覆盖，方便排优先级
    from collections import defaultdict
    by_module: dict[str, list[str]] = defaultdict(list)
    for r in uncovered:
        by_module[r["menu_path"].split(" → ")[0]].append(r["menu_path"])
    print("\n未覆盖按模块：")
    for mod, items in sorted(by_module.items(), key=lambda x: -len(x[1])):
        print(f"  {mod:12s} {len(items):2d} 条")

    print("\n未覆盖明细（前 60 条，含按钮数）：")
    for r in sorted(uncovered, key=lambda x: -x["buttons"])[:60]:
        hint = " [锚点疑似命中]" if r["anchor_only"] else ""
        print(f"  {r['buttons']:2d}btn  {r['menu_path']}{hint}")


if __name__ == "__main__":
    main()

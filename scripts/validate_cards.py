#!/usr/bin/env python3
"""知识卡校验脚本。

按 docs/knowledge-design-v2.md §4.3 校验 YAML 卡片是否合规。

校验规则已抽到 src.services.card_validation（看板审核页复用同一套），
本脚本只负责读目录、逐个调用规则、打印结果。

用法:
    uv run scripts/validate_cards.py --dir data/cards
    uv run scripts/validate_cards.py --dir data/cards --verbose

依赖:
    - PyYAML
"""

import argparse
import sys
from pathlib import Path

# 确保可以导入 src 模块
sys.path.insert(0, str(Path(__file__).parent.parent))

try:
    import yaml
except ImportError:
    print("❌ 缺少 PyYAML，请先安装: uv add pyyaml")
    sys.exit(1)

from src.services.card_validation import (  # noqa: E402
    card_warnings,
    check_duplicates,
    check_expiry,
    check_relations,
    check_reserved_fields,
    field_usage_report,
    orphan_cards,
    validate_card,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="校验知识卡是否符合设计规范")
    parser.add_argument("--dir", type=str, default="data/cards", help="卡片目录")
    parser.add_argument("--verbose", "-v", action="store_true", help="输出详细信息")
    args = parser.parse_args()

    root = Path(args.dir)
    if not root.is_dir():
        print(f"❌ 目录不存在: {root}")
        return 1

    files = sorted(root.rglob("*.yaml")) + sorted(root.rglob("*.yml"))
    if not files:
        print(f"⚠️  {root} 下未找到 YAML 卡片")
        return 1

    print(f"\n📋 校验 {len(files)} 张卡片（{root}）")
    print("=" * 64)

    all_cards: list[tuple[Path, dict]] = []
    failed = 0

    for path in files:
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as e:
            print(f"❌ {path.name}\n   YAML 解析失败: {str(e)[:120]}")
            failed += 1
            continue

        if not isinstance(data, dict):
            print(f"❌ {path.name}\n   顶层应为映射结构")
            failed += 1
            continue

        all_cards.append((path, data))
        errors = validate_card(data, path)

        if errors:
            failed += 1
            print(f"\n❌ {path.name}  [{data.get('card_id', '?')}]")
            for err in errors:
                print(f"   · {err}")
        elif args.verbose:
            print(f"✅ {path.name}  [{data['card_id']}]  {data['type']}")

    dup_errors = check_duplicates(all_cards)
    if dup_errors:
        failed += len(dup_errors)
        print("\n❌ 重复检查")
        for err in dup_errors:
            print(f"   · {err}")

    rel_errors = check_relations(all_cards)
    if rel_errors:
        failed += len(rel_errors)
        print("\n❌ 关联连通性检查")
        for err in rel_errors:
            print(f"   · {err}")

    expiry_errors = check_expiry(all_cards)
    if expiry_errors:
        failed += len(expiry_errors)
        print("\n❌ 有效期检查")
        for err in expiry_errors:
            print(f"   · {err}")

    reserved_notes = check_reserved_fields(all_cards)
    if reserved_notes:
        print("\nℹ️  预留字段提示（不影响校验结果）")
        for note in reserved_notes:
            print(f"   · {note}")

    # 内容治理告警：只提示、不计失败（保持 CI 通过）
    body_warn = 0
    for path, data in all_cards:
        for warn in card_warnings(data):
            body_warn += 1
            print(f"\n💡 {path.name}  [{data.get('card_id', '?')}]")
            print(f"   · {warn}")
    if body_warn:
        print(f"\n💡 共 {body_warn} 条内容治理告警（不影响校验结果）")

    # 字段填充率报表（#25）：区分「已接入但填充率低」与「根本没接入」
    usage = field_usage_report(all_cards)
    if usage:
        print("\nℹ️  字段填充率与生效状态（不计入校验结果）")
        for row in usage:
            state = "已接入" if row["active"] else "未接入"
            print(f"   · {row['field']:<18} {row['filled']}/{row['total']}"
                  f"（{row['rate']:.0%}）  {state}  {row['note']}")
    orphans = orphan_cards(all_cards)
    if orphans:
        print(f"\n💡 {len(orphans)} 张厚卡 body≥550 且无 detail，建议把流程细节下沉到 detail"
              f"（最长：{orphans[0]['title'][:20]} {orphans[0]['body_len']} 字）")

    print("\n" + "=" * 64)
    passed = len(files) - failed
    print(f"{'✅' if failed == 0 else '⚠️ '} 通过 {passed}/{len(files)} 张卡片")
    if failed:
        print(f"   失败 {failed} 项，请按提示修正后重跑")

    # 卡型分布
    if all_cards:
        from collections import Counter
        dist = Counter(c.get("type", "?") for _, c in all_cards)
        print("\n📊 卡型分布: " + "  ".join(f"{k}={v}" for k, v in sorted(dist.items())))

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

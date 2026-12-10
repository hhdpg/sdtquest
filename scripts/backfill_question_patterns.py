#!/usr/bin/env python3
"""批量补 question_patterns（口语问法）。

背景：question_patterns 会进「问法视图」向量，是口语化问法能否召回的关键；
但 245 张卡里长期只有个位数填写。本脚本从卡片 title + one_liner + body
让 LLM 生成 3~5 条「用户会怎么问」，**默认只预览不写盘**，人工核对后用
--apply 落盘。

安全边界（与补卡草稿一致）：
    · 只生成「怎么问」，不生成任何业务答案/事实；
    · 默认 dry-run，只打印每组建议；
    · --apply 时只新增不存在的问法，绝不改写既有字段；
    · 已有 question_patterns 的卡默认跳过（--force 才重生成）。

用法:
    uv run scripts/backfill_question_patterns.py            # 预览
    uv run scripts/backfill_question_patterns.py --limit 20 # 只看前 20 张
    uv run scripts/backfill_question_patterns.py --apply    # 写盘
"""

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from loguru import logger

from src.config import settings  # noqa: E402
from src.domain.ports import GenerateOptions

MAX_PATTERNS = 5
MIN_BODY_LEN = 120   # 太薄的卡没必要生成，问法本来就跟标题一致


def _parse(text: str) -> list[str]:
    """从 LLM 输出里解析问法列表（容忍代码块包裹）。"""
    m = re.search(r"\{.*\}|\[.*\]", text or "", re.S)
    if not m:
        return []
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):
        items = data.get("patterns") or data.get("questions") or []
    elif isinstance(data, list):
        items = data
    else:
        return []
    out = [str(x).strip() for x in items if str(x).strip()]
    return out[:MAX_PATTERNS]


async def _propose(llm, card: dict) -> list[str]:
    """让 LLM 生成 3~5 条口语问法。"""
    prompt = (
        "你是企业知识库编辑。下面是一张业务知识卡。请只生成「用户可能怎么问这个问题」"
        "的不同口语说法，不要回答问题本身，不要编造业务事实。\n"
        "严格输出 JSON：{\"patterns\": [3~5 句口语化问法]}。中文。\n\n"
        f"标题：{card.get('title', '')}\n"
        f"一句话结论：{card.get('one_liner', '')}\n"
        f"正文：{str(card.get('body') or '')[:800]}"
    )
    text = await llm.generate(prompt, GenerateOptions(temperature=0.3, max_tokens=300))
    return _parse(text)


def _write_card(path: Path, card: dict, patterns: list[str], apply: bool) -> int:
    """把新问法并进卡片；返回新增条数。"""
    existing = [str(p) for p in (card.get("question_patterns") or [])]
    added = [p for p in patterns if p not in existing]
    if not added:
        return 0
    if not apply:
        return len(added)
    import yaml

    card["question_patterns"] = existing + added
    path.write_text(
        yaml.safe_dump(card, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return len(added)


async def main_async(args) -> int:
    import yaml

    from src.llm.factory import LLMProviderManager

    rows = []
    for p in sorted(Path(args.dir).rglob("*.yaml")):
        try:
            d = yaml.safe_load(p.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            continue
        if not isinstance(d, dict) or not d.get("card_id"):
            continue
        if d.get("question_patterns") and not args.force:
            continue
        if len(str(d.get("body") or "")) < MIN_BODY_LEN:
            continue
        rows.append((p, d))
        if args.limit and len(rows) >= args.limit:
            break

    if not rows:
        print("没有需要补问法的卡片（已有 question_patterns 的默认跳过，--force 可重生成）")
        return 0

    llm = LLMProviderManager().llm
    print(f"准备为 {len(rows)} 张卡生成口语问法（{'写盘' if args.apply else '预览'}）\n")

    total = 0
    for p, card in rows:
        try:
            patterns = await _propose(llm, card)
        except Exception as e:
            logger.warning("生成失败，跳过 | card={} | error={}", card.get("card_id"), e)
            continue
        n = _write_card(p, card, patterns, args.apply)
        total += n
        cid = card.get("card_id")
        print(f"[{cid}] +{n}")
        for pat in patterns:
            print(f"    · {pat}")

    verb = "写入" if args.apply else "建议（未写盘）"
    print(f"\n完成：{verb} {total} 条问法。")
    if not args.apply:
        print("核对无误后加 --apply 落盘，再重建索引：make build-index")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="批量补 question_patterns（口语问法）")
    parser.add_argument("--dir", default="data/cards", help="卡片目录")
    parser.add_argument("--limit", type=int, default=0, help="最多处理多少张（0=全部）")
    parser.add_argument("--apply", action="store_true", help="写盘（默认只预览）")
    parser.add_argument("--force", action="store_true", help="已有问法也重新生成")
    args = parser.parse_args()

    logger.remove()
    logger.add(sys.stderr, level="WARNING")
    _ = settings  # 触发配置加载，确保 .env 生效
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())

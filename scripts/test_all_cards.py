#!/usr/bin/env python3
"""全量卡片逐卡测试：为每张卡生成口语化问法并用真实检索链路测召回。

流程:
  1. 加载 data/cards 全部卡片
  2. 对每张卡用 GLM(免费) 生成 3 条口语化用户问法（缓存到 json，断点续跑）
  3. 用进程内 HybridRetriever（与线上一致的 dense+sparse+RRF+rerank）测召回
  4. 输出问题清单：召回失败 / 挤出前三 / 边界混淆

用法:
    uv run scripts/test_all_cards.py                 # 全量
    uv run scripts/test_all_cards.py --phase gen     # 只生成问法
    uv run scripts/test_all_cards.py --phase test    # 只跑检索
    uv run scripts/test_all_cards.py --limit 10      # 先跑 10 张验证
"""

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import yaml

from src.config import settings

OUT_PATH = Path("data/backup/card_test_questions.json")
REPORT_PATH = Path("data/backup/card_test_report.json")

GEN_PROMPT = """你是顺店通系统的用户。下面是一张知识卡的内容，请站在用户角度
写出 {n} 条用户可能会问的口语化问题。

要求：
- 每条一句话，像在钉钉群里问同事那样口语化，不要照抄标题原词
- 覆盖卡片的不同侧面（怎么操作/什么意思/报错怎么办等）
- 不要出现「知识卡」「资料」这类元词汇

卡片标题：{title}
卡片摘要：{one_liner}
卡片正文（截断）：
{body}
"""


def load_cards() -> list[dict]:
    """加载全部卡片。"""
    root = Path("data/cards")
    cards = []
    for p in sorted(root.rglob("*.yaml")):
        try:
            d = yaml.safe_load(p.read_text(encoding="utf-8"))
        except yaml.YAMLError as e:
            print(f"⚠️  YAML 解析失败 {p.name}: {e}")
            continue
        if isinstance(d, dict) and d.get("card_id"):
            cards.append(d)
    return cards


def load_cache() -> dict:
    """加载已生成的问法缓存。"""
    if OUT_PATH.exists():
        return json.loads(OUT_PATH.read_text(encoding="utf-8"))
    return {}


def save_cache(cache: dict) -> None:
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(
        json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8"
    )


async def gen_questions(cards: list[dict], cache: dict, limit: int) -> None:
    """用 GLM 为每张卡生成口语问法，增量写缓存。"""
    from src.llm.glm_client import GLMClient
    from src.domain.ports import GenerateOptions

    client = GLMClient()
    opts = GenerateOptions(temperature=0.6, max_tokens=512)
    todo = [c for c in cards if c["card_id"] not in cache]
    if limit:
        todo = todo[:limit]
    print(f"需生成 {len(todo)} 张（已缓存 {len(cache)}）")

    for i, card in enumerate(todo, 1):
        prompt = GEN_PROMPT.format(
            n=3,
            title=card.get("title", ""),
            one_liner=card.get("one_liner", ""),
            body=(card.get("body") or "")[:600],
        )
        try:
            out = await client.generate(prompt, opts)
            qs = [
                ln.lstrip(" 0123456789.-、）) ").strip()
                for ln in out.splitlines()
                if ln.strip() and len(ln.strip()) > 6
            ][:3]
            if not qs:
                raise ValueError(f"解析不出问法: {out[:80]}")
            cache[card["card_id"]] = qs
        except Exception as e:  # noqa: BLE001 —— 单卡失败不中断，标记后继续
            cache[card["card_id"]] = []
            print(f"  ❌ {card['card_id']}: {e}")
        if i % 10 == 0:
            save_cache(cache)
            print(f"  进度 {i}/{len(todo)}")
        await asyncio.sleep(0.3)  # 免费额度限流保护

    save_cache(cache)
    print(f"生成完成，缓存共 {len(cache)} 张")


async def run_retrieval(cards: list[dict], cache: dict, top_n: int) -> dict:
    """用真实检索器逐卡测召回，输出问题清单。

    集合必须与线上一致：按 blue-green 指针（data/active_kb.json）取当前
    版本化集合。裸建 HybridRetriever 会落到默认集合（旧/空），dense 全空，
    测试结果失真——2026-12-15 实测教训。
    """
    from src.rag.retriever import HybridRetriever
    from src.rag.vectorstore import ChromaVectorStore
    from src.rag.store_provider import get_store_provider
    from src.rag.kb_pointer import active_collection
    from src.config import settings

    coll = active_collection("local", settings.CHROMA_COLLECTION)
    print(f"检索集合（按指针）: {coll}")
    store = get_store_provider().store(coll)
    retriever = HybridRetriever(vectorstore=store)
    report = {"ok": [], "miss": [], "out3": [], "noq": [], "collection": coll}
    total = len(cards)

    for i, card in enumerate(cards, 1):
        cid = card["card_id"]
        qs = cache.get(cid) or []
        if not qs:
            report["noq"].append(cid)
            continue

        for q in qs:
            t0 = time.time()
            try:
                docs = await retriever.retrieve(q, top_k=top_n)
            except Exception as e:  # noqa: BLE001
                report["miss"].append({"card": cid, "q": q, "error": str(e)[:120]})
                continue
            got_ids = [d.id for d in docs]
            if cid in got_ids[:1]:
                report["ok"].append({"card": cid, "q": q, "pos": got_ids.index(cid) + 1, "lat": round(time.time()-t0, 1)})
            elif cid in got_ids[:3]:
                report["out3"].append({"card": cid, "q": q, "pos": got_ids.index(cid) + 1, "top1": got_ids[0]})
            else:
                report["miss"].append({"card": cid, "q": q, "got": got_ids[:3]})
        if i % 10 == 0:
            print(f"  检索进度 {i}/{total}")

    # 汇总
    n_ok = len(report["ok"])
    n_all = n_ok + len(report["out3"]) + len(report["miss"])
    print(f"\n═══ 召回测试结果 ═══")
    print(f"第一命中: {n_ok}/{n_all} ({n_ok/n_all:.0%})" if n_all else "无用例")
    print(f"前三但非第一: {len(report['out3'])}")
    print(f"完全未召回: {len(report['miss'])}")
    print(f"无问法(生成失败): {len(report['noq'])}")

    # 按卡汇总失败数
    bad_by_card: dict[str, int] = {}
    for it in report["miss"] + report["out3"]:
        bad_by_card[it["card"]] = bad_by_card.get(it["card"], 0) + 1
    top_bad = sorted(bad_by_card.items(), key=lambda x: -x[1])[:20]
    print(f"\n失败最多的卡 top20:")
    for cid, n in top_bad:
        print(f"  {n} 次  {cid}")

    REPORT_PATH.write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(f"\n报告: {REPORT_PATH}")
    return report


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", choices=["gen", "test", "all"], default="all")
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 张（0=全部）")
    parser.add_argument("--top-n", type=int, default=5, help="与线上 RAG_TOP_K 一致")
    args = parser.parse_args()

    cards = load_cards()
    print(f"加载 {len(cards)} 张卡")
    cache = load_cache()

    if args.phase in ("gen", "all"):
        asyncio.run(gen_questions(cards, cache, args.limit))
    if args.phase in ("test", "all"):
        if args.limit:
            cards = cards[: args.limit]
        asyncio.run(run_retrieval(cards, cache, args.top_n))
    return 0


if __name__ == "__main__":
    sys.exit(main())

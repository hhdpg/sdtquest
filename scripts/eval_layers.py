#!/usr/bin/env python3
"""逐层贡献度评测：召回 → 融合 → 规则排序 → 精排。

拆分检索器后，改某个阈值/参数时能回答「是哪一层在变」——这是这个脚本
存在的唯一理由。它固定同一批真实问句，分别测：

1. **召回层**：gold 是否被 Dense/Sparse 召回（Recall@k）。掉在这里 = 卡没进候选池；
2. **融合后**：RRF 后 gold 的名次；
3. **规则排序后**：规则重排后 gold 是否 Top-1（含向量首位保护）；
4. **精排后**（RERANKER_MODE=on 时）：最终 Top-1。

每层报 Top-1 / Recall@5 / MRR，并对「上一层有、这一层丢」的样本打标记，
直接指出缺陷发生在哪一步。

用法:
    uv run scripts/eval_layers.py --provider local
    uv run scripts/eval_layers.py --provider glm --verbose
"""

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from loguru import logger

from scripts.real_cases import answerable_cases


def _rank(ids: list[str], gold: str) -> int:
    """gold 在 ids 中的名次（1 起），未出现返回 0。"""
    return ids.index(gold) + 1 if gold in ids else 0


def _metrics(ranks: list[int]) -> dict:
    """按名次列表算 Top-1 / Recall@5 / MRR。"""
    n = len(ranks) or 1
    top1 = sum(1 for r in ranks if r == 1)
    recall5 = sum(1 for r in ranks if 1 <= r <= 5)
    mrr = sum((1.0 / r) for r in ranks if r > 0) / n
    return {"top1": top1, "recall5": recall5, "mrr": mrr, "n": len(ranks)}


async def run(provider: str, verbose: bool) -> None:
    from src.config import settings
    from src.llm.factory import collection_for
    from src.rag.embedding import EmbeddingService
    from src.rag.retriever import HybridRetriever
    from src.rag.store_provider import get_store_provider

    retriever = HybridRetriever(
        vectorstore=get_store_provider().store(collection_for(provider)),
        embedding=EmbeddingService.for_provider(provider),
    )

    recall_ranks: list[int] = []
    fusion_ranks: list[int] = []
    final_ranks: list[int] = []
    dropped: list[tuple[str, str, int, int]] = []

    cases = answerable_cases()
    print(f"逐层评测 | provider={provider} | 样本={len(cases)} | "
          f"RERANKER_MODE={settings.RERANKER_MODE}")

    for c in cases:
        # 借用 retrieve 的 trace 拿到各阶段候选（不影响结果）
        from src.rag.trace import RetrievalTrace

        trace = RetrievalTrace()
        results = await retriever.retrieve(c.question, top_k=5, trace=trace)

        dense_ids = [cid for cid, _ in trace.dense]
        sparse_ids = list(trace.sparse)
        # 召回层：gold 在 dense 或 sparse 任一通道出现（取较好名次）
        r_rank = min(
            [x for x in (_rank(dense_ids, c.gold_card), _rank(sparse_ids, c.gold_card)) if x > 0],
            default=0,
        )
        f_rank = _rank(trace.rrf, c.gold_card)
        final_rank = _rank([it.id for it in results], c.gold_card)

        recall_ranks.append(r_rank)
        fusion_ranks.append(f_rank)
        final_ranks.append(final_rank)

        if r_rank == 1 and final_rank != 1:
            dropped.append((c.question, c.gold_card, r_rank, final_rank))

        if verbose:
            print(f"  {c.question[:34]:<36} 召回={r_rank or '-':<3} "
                  f"融合={f_rank or '-':<3} 最终={final_rank or '-'}")

    layers = [
        ("召回层（Dense∪Sparse）", _metrics(recall_ranks)),
        ("融合层（RRF）", _metrics(fusion_ranks)),
        ("排序+精排后（最终）", _metrics(final_ranks)),
    ]
    print("\n" + "=" * 64)
    print(f"{'层':<24}{'Top-1':>10}{'Recall@5':>12}{'MRR':>10}")
    for name, m in layers:
        n = m["n"] or 1
        print(f"{name:<24}{m['top1']:>6}/{n:<4}{m['recall5']:>7}/{n:<4}{m['mrr']:>9.3f}")

    if dropped:
        print(f"\n⚠️  召回第 1、排序后掉出第 1 的样本 {len(dropped)} 条（排序层需关注）：")
        for q, gold, r, f in dropped[:10]:
            print(f"  · {q[:36]} → {gold}（召回@{r} → 最终@{f or '未进窗口'}）")


def main() -> int:
    parser = argparse.ArgumentParser(description="检索逐层贡献度评测")
    parser.add_argument("--provider", choices=["glm", "local"], default="local")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    logger.remove()
    logger.add(sys.stderr, level="WARNING")
    asyncio.run(run(args.provider, args.verbose))
    return 0


if __name__ == "__main__":
    sys.exit(main())

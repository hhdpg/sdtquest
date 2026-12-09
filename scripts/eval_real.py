#!/usr/bin/env python3
"""真实问答集回归：真实用户原话能否召回正确卡。

与 eval_cards 的区别：
    eval_cards 跑的是维护者构造的同域集（有循环验证问题）。
    本脚本只跑真实用户原话，是「改动是否真的帮到线上」的判据。

指标（与主流 RAG 评测口径对齐）：
    · Top-1 命中率   —— gold 卡是否为召回第 1
    · Recall@3/@5    —— gold 卡是否在召回前 k 内（多卡组合回答可接受）
    · MRR            —— 平均倒数名次（越接近 1 越好）
    · 误确认率       —— 不可答样本被检索「确认相关」的比例（越低越好）
    · 检索延迟 p50/p95 —— 真实问句端到端检索耗时
    · 未拦截率       —— 不可答样本未被澄清拦截的比例

用法:
    uv run scripts/eval_real.py                 # 默认 glm
    uv run scripts/eval_real.py --provider local
    uv run scripts/eval_real.py --verbose       # 打印每条的名次

退出码：任一硬门禁不达标返回 1（用于发布门禁）：
    1. Top-1 命中率 < --min-top1（默认 0.6）
    2. 误确认率 > --max-false-confirm（默认 0.2）
"""

import argparse
import asyncio
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from loguru import logger

from scripts.real_cases import answerable_cases, partial_cases, unanswerable_cases

RECALL_KS = (3, 5)


async def run(provider: str, verbose: bool) -> dict:
    """
    跑真实集检索并汇总指标。

    Returns:
        {top1, total, recall:{k:hits}, mrr, wrong, bad_total, blocked,
         latencies}
    """
    from src.llm.factory import collection_for
    from src.rag.embedding import EmbeddingService
    from src.rag.retriever import HybridRetriever
    from src.rag.vectorstore import ChromaVectorStore

    retriever = HybridRetriever(
        vectorstore=ChromaVectorStore(collection_name=collection_for(provider)),
        embedding=EmbeddingService.for_provider(provider),
    )

    ok = 0
    rr_sum = 0.0
    recall_hits = {k: 0 for k in RECALL_KS}
    latencies: list[float] = []

    cases = answerable_cases()
    print(f"\n【可答样本】（provider={provider}）")
    for c in cases:
        t0 = time.perf_counter()
        results = await retriever.retrieve(c.question, top_k=max(RECALL_KS))
        latencies.append(time.perf_counter() - t0)

        top1 = results[0].id if results else "无命中"
        ids = [r.id for r in results]
        rank = ids.index(c.gold_card) + 1 if c.gold_card in ids else 0
        hit = rank == 1
        ok += hit
        if rank:
            rr_sum += 1.0 / rank
        for k in RECALL_KS:
            recall_hits[k] += bool(rank and rank <= k)

        mark = "✅" if hit else ("🟡" if rank else "❌")
        if verbose or not hit:
            rank_label = rank or "未召回"
            suffix = "" if hit else f"  (gold {c.gold_card} @{rank_label})"
            print(f"  {mark} {c.question[:40]:<42} → {top1}{suffix}")
    print(f"  ── Top-1 命中 {ok}/{len(cases)}")

    # 不可答样本：理想情况下应当判 low_relevance / 澄清。
    # 这里按线上真实链路判定：先过 QAService 的澄清拦截，
    # 再看过检索是否「检索到候选且被确认相关」，属于误答风险。
    from unittest.mock import MagicMock

    from src.domain.models import Question
    from src.services.qa_service import QAService

    svc = QAService(llm=MagicMock(), rag_pipeline=MagicMock(), question_repo=MagicMock())
    wrong = 0
    blocked = 0
    bad = unanswerable_cases()
    print("\n【不可答样本】（应澄清或拒答）")
    for c in bad:
        q = Question(text=c.question, sender_id="u", conversation_id="c")
        clarify = svc._needs_clarification(q, None)
        if clarify:
            blocked += 1
            print(f"  ✅ 澄清   {c.question[:36]:<38} → {clarify[:24]}")
            continue
        results = await retriever.retrieve(c.question, top_k=3)
        confirmed = bool(results) and results[0].relevance_source in ("rule", "dense", "rerank")
        wrong += confirmed
        tag = "⚠️ 误确认" if confirmed else "✅ 未确认"
        print(f"  {tag} {c.question[:36]:<38} "
              f"→ {results[0].id if results else '无命中'}")
    print(f"  ── 未拦截且误确认 {wrong}/{len(bad)}")

    # 主题相关但答不了细节：库里有同主题卡，拿它硬答属于「部分相关误确认」。
    # 这类单独统计，避免与「完全无卡」的澄清样本混算拉高整体误确认率。
    partial_wrong = 0
    partial = partial_cases()
    if partial:
        print("\n【主题相关但答不了细节】（应说明不覆盖或澄清）")
        for c in partial:
            results = await retriever.retrieve(c.question, top_k=3)
            confirmed = bool(results) and results[0].relevance_source in ("rule", "dense", "rerank")
            partial_wrong += confirmed
            tag = "⚠️ 相关卡硬答" if confirmed else "✅ 未确认"
            print(f"  {tag} {c.question[:36]:<38} "
                  f"→ {results[0].id if results else '无命中'}")
        print(f"  ── 部分相关误确认 {partial_wrong}/{len(partial)}")

    return {
        "top1": ok,
        "total": len(cases),
        "recall": recall_hits,
        "mrr": rr_sum / len(cases) if cases else 0.0,
        "wrong": wrong,
        "bad_total": len(bad),
        "blocked": blocked,
        "partial_wrong": partial_wrong,
        "partial_total": len(partial),
        "latencies": latencies,
    }


def _pct(values: list[float], q: float) -> float:
    """分位数（线性插值），空列表返回 0。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def main() -> int:
    parser = argparse.ArgumentParser(description="真实问答集回归")
    parser.add_argument("--provider", choices=["glm", "local"], default="glm")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--min-top1", type=float, default=0.6,
                        help="可答样本 Top-1 命中率门禁（默认 0.6）")
    parser.add_argument("--max-false-confirm", type=float, default=0.2,
                        help="不可答样本误确认率上限（默认 0.2）")
    args = parser.parse_args()

    logger.remove()
    logger.add(sys.stderr, level="WARNING")

    m = asyncio.run(run(args.provider, args.verbose))

    rate = m["top1"] / m["total"] if m["total"] else 0
    false_rate = m["wrong"] / m["bad_total"] if m["bad_total"] else 0
    partial_rate = (m["partial_wrong"] / m["partial_total"]
                    if m["partial_total"] else 0)
    print("\n" + "=" * 60)
    print(f"真实集 Top-1 命中率: {rate:.0%}（{m['top1']}/{m['total']}）")
    for k in RECALL_KS:
        hits = m["recall"][k]
        if m["total"]:
            print(f"Recall@{k}:          {hits / m['total']:.0%}（{hits}/{m['total']}）")
        else:
            print(f"Recall@{k}:          n/a")
    print(f"MRR:               {m['mrr']:.3f}")
    print(f"检索延迟:           p50={_pct(m['latencies'], 0.5):.2f}s "
          f"p95={_pct(m['latencies'], 0.95):.2f}s "
          f"mean={statistics.mean(m['latencies']) if m['latencies'] else 0:.2f}s")
    print(f"不可答误确认:        {m['wrong']}/{m['bad_total']}（{false_rate:.0%}）")
    print(f"不可答澄清拦截:      {m['blocked']}/{m['bad_total']}")
    print(f"部分相关误确认:      {m['partial_wrong']}/{m['partial_total']}"
          f"（{partial_rate:.0%}，仅观察；须由生成层说明不覆盖，不计入门禁）")

    failed = []
    if rate < args.min_top1:
        failed.append(f"Top-1 {rate:.0%} < {args.min_top1:.0%}")
    if false_rate > args.max_false_confirm:
        failed.append(f"误确认 {false_rate:.0%} > {args.max_false_confirm:.0%}")
    if failed:
        print("❌ 门禁未通过: " + "；".join(failed))
        return 1
    print("✅ 门禁通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())

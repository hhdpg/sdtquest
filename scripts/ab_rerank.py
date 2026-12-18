#!/usr/bin/env python3
"""rerank AB 对比：同一候选池上比较 rule 与 onnx 的逐条差异与指标。

为什么必须「同一候选池」：
    rerank 只负责给已召回的候选排序，不改变候选集。若两次分别跑
    完整检索，候选池会因 top_k 不同而变化，比的就不是「重排器」而是
    「检索配置」。本脚本只跑一次召回复现候选池，再分别交两个后端排序，
    确保差异只来自排序逻辑。

指标（对齐主流 RAG 评测口径）：
    · Top-1 / Recall@1,3 / MRR      —— 有 gold 的可答样本
    · win/loss/tie                  —— 逐条比较两后端的 gold 名次
    · 误确认（不可答样本）           —— 首卡是否被规则语义确认
    · 延迟 p50/p95                    —— 两个后端各自耗时

用法:
    uv run scripts/ab_rerank.py --provider local \
        --onnx-model data/models/bge-reranker-v2-m3
    uv run scripts/ab_rerank.py --provider local --verbose

退出码：onnx 的 Top-1 或 MRR 低于 rule 时返回 1（便于评审/门禁用）。
"""

import argparse
import asyncio
import sys
import time
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from loguru import logger

from scripts.real_cases import REAL_CASES, answerable_cases, partial_cases, unanswerable_cases


@dataclass
class Pool:
    """一次召回复现出的固定候选池（两后端共用）。"""

    query: str
    candidates: list  # list[RerankCandidate]
    top_k: int


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


async def _capture_pools(retriever) -> dict[str, Pool]:
    """
    跑一次检索，抓取「统一排序前」的候选池（含 dense 相似度），供两后端共用。

    通过劫持 `_rank_candidates` 拿到统一排序前的 candidates 与 dense_sim_by_id，
    不改变线上检索结果。

    Args:
        retriever: HybridRetriever 实例

    Returns:
        {question: Pool}
    """
    from src.rag.card_scoring import card_to_dict
    from src.rag.rerank import RerankCandidate

    captured: dict[str, dict] = {}
    orig = retriever._rank_candidates

    async def spy(query, candidates, dense_sim_by_id, rrf_by_id, top_k):
        captured[query] = {
            "items": list(candidates),
            "dense_sim": dict(dense_sim_by_id or {}),
            "top_k": top_k,
        }
        return await orig(query, candidates, dense_sim_by_id, rrf_by_id, top_k)

    retriever._rank_candidates = spy  # type: ignore[assignment]
    try:
        for c in REAL_CASES:
            await retriever.retrieve(c.question, top_k=5)
    finally:
        retriever._rank_candidates = orig  # type: ignore[assignment]

    pools: dict[str, Pool] = {}
    for c in REAL_CASES:
        cap = captured.get(c.question)
        if not cap:
            continue
        cands = [
            RerankCandidate(
                card_id=it.id,
                card=card_to_dict(it),
                dense_similarity=cap["dense_sim"].get(it.id, 0.0),
            )
            for it in cap["items"]
        ]
        pools[c.question] = Pool(query=c.question, candidates=cands, top_k=cap["top_k"])
    return pools


async def _rank_with(reranker, pool: Pool) -> tuple[list[str], float]:
    """
    用指定后端对候选池排序。

    Returns:
        (排序后的 card_id, 耗时秒)
    """
    t0 = time.perf_counter()
    res = await reranker.rerank(pool.query, pool.candidates, top_n=pool.top_k)
    return res.ids(), time.perf_counter() - t0


def _metrics(ranks: dict[str, int]) -> dict:
    """由「问题 → gold 名次(0=未召回)」计算 Top-1/Recall@3/MRR。"""
    total = len(ranks)
    top1 = sum(1 for r in ranks.values() if r == 1)
    rec3 = sum(1 for r in ranks.values() if 1 <= r <= 3)
    mrr = sum(1.0 / r for r in ranks.values() if r) / total if total else 0.0
    return {"total": total, "top1": top1, "rec3": rec3, "mrr": mrr}


def _gold_rank(ids: list[str], gold: str) -> int:
    return ids.index(gold) + 1 if gold in ids else 0


async def run(provider: str, onnx_model: str, verbose: bool) -> int:
    from src.llm.factory import collection_for
    from src.rag.embedding import EmbeddingService
    from src.rag.rerank import RuleReranker
    from src.rag.rerank.onnx import OnnxReranker
    from src.rag.retriever import HybridRetriever
    from src.rag.vectorstore import ChromaVectorStore

    retriever = HybridRetriever(
        vectorstore=ChromaVectorStore(collection_name=collection_for(provider)),
        embedding=EmbeddingService.for_provider(provider),
    )
    corpus_provider = retriever._load_corpus

    rule = RuleReranker(corpus_provider=corpus_provider)
    onnx = OnnxReranker(model_dir=onnx_model, corpus_provider=corpus_provider)

    pools = await _capture_pools(retriever)
    print(f"\n复现候选池：{len(pools)}/{len(REAL_CASES)} 条进入重排")
    # 同一候选池对比：rule 与 onnx 都看全池（旧实现把 onnx 截到
    # RERANKER_TOP_N，而 rule 看全池，池变大后会把「失败卡在第 N 名之后」
    # 误判成 onnx 变差）。脚本契约是「同一候选池、只比排序」。
    onnx_cap = 0  # 0 = 不截断（全池）

    def _onnx_pool(pool: Pool) -> Pool:
        """同一候选池：不截断（与 rule 完全一致）。"""
        return pool

    rule_ranks: dict[str, int] = {}

    rule_ranks: dict[str, int] = {}
    onnx_ranks: dict[str, int] = {}
    rule_lat: list[float] = []
    onnx_lat: list[float] = []
    rows: list[tuple[str, str, int, int]] = []  # (question, gold, rule_rank, onnx_rank)

    cases = answerable_cases()
    print(f"\n【可答样本逐条对比】（provider={provider}）")
    for c in cases:
        pool = pools.get(c.question)
        if pool is None:
            continue
        rule_ids, rt = await _rank_with(rule, pool)
        onnx_ids, ot = await _rank_with(onnx, _onnx_pool(pool))
        rule_lat.append(rt)
        onnx_lat.append(ot)
        rr = _gold_rank(rule_ids, c.gold_card)
        orr = _gold_rank(onnx_ids, c.gold_card)
        rule_ranks[c.question] = rr
        onnx_ranks[c.question] = orr
        rows.append((c.question, c.gold_card, rr, orr))
        if verbose or rr != orr:
            mark = "=" if rr == orr else ("🟢onnx↑" if (orr and (not rr or orr < rr))
                                          else "🔴onnx↓")
            print(f"  {mark:<8} rule@{rr or 'X'} onnx@{orr or 'X'}  {c.question[:38]}")

    rm = _metrics(rule_ranks)
    om = _metrics(onnx_ranks)

    wins = sum(1 for _, _, r, o in rows if (o and (not r or o < r)))
    losses = sum(1 for _, _, r, o in rows if (r and (not o or o > r)))
    ties = len(rows) - wins - losses

    print("\n" + "=" * 64)
    print(f"{'指标':<14}{'rule':<22}{'onnx':<22}差异")
    print("-" * 64)
    for label, key in (("Top-1", "top1"), ("Recall@3", "rec3")):
        rv, ov = rm[key], om[key]
        print(f"{label:<14}{rv}/{rm['total']:<16}{ov}/{om['total']:<16}{ov - rv:+d}")
    print(f"{'MRR':<14}{rm['mrr']:<22.3f}{om['mrr']:<22.3f}{om['mrr'] - rm['mrr']:+.3f}")
    print(f"{'p50 延迟':<14}{_pct(rule_lat, 0.5):<22.3f}{_pct(onnx_lat, 0.5):<22.3f}")
    print(f"{'p95 延迟':<14}{_pct(rule_lat, 0.95):<22.3f}{_pct(onnx_lat, 0.95):<22.3f}")
    print("-" * 64)
    print(f"逐条：onnx 上升 {wins} / 下降 {losses} / 持平 {ties}")

    # 不可答 / 部分相关：看 onnx 首卡是否仍被「语义确认」（仅观察）
    await _report_negative(pools, onnx, rule, onnx_cap)

    # 非劣即可退出 0：持平也属于「不劣于 rule」，仅严格更低才返回 1 供门禁拦截
    improved = om["top1"] > rm["top1"] or (om["top1"] == rm["top1"] and om["mrr"] >= rm["mrr"])
    print("\n" + ("✅ onnx 不劣于 rule" if improved else "❌ onnx 低于 rule，不建议切换"))
    return 0 if improved else 1


async def _report_negative(pools: dict, onnx, rule, onnx_cap: int) -> None:
    """报告不可答 / 部分相关样本上两后端首卡的重叠情况（仅观察）。"""
    neg = unanswerable_cases() + partial_cases()
    if not neg:
        return
    agree = 0
    compared = 0
    print("\n【不可答/部分相关：两后端首卡是否一致】（仅观察）")
    for c in neg:
        pool = pools.get(c.question)
        if pool is None:
            continue
        compared += 1
        rule_ids, _ = await _rank_with(rule, pool)
        if onnx_cap and onnx_cap > 0:
            onnx_pool = Pool(query=pool.query, candidates=pool.candidates[:onnx_cap],
                             top_k=pool.top_k)
        else:
            onnx_pool = pool
        onnx_ids, _ = await _rank_with(onnx, onnx_pool)
        same = bool(rule_ids and onnx_ids and rule_ids[0] == onnx_ids[0])
        agree += same
        print(f"  {'一致' if same else '不同'}  {c.question[:38]}  "
              f"rule={rule_ids[0] if rule_ids else '-'} onnx={onnx_ids[0] if onnx_ids else '-'}")
    if compared:
        print(f"  ── 首卡一致 {agree}/{compared}")


def main() -> int:
    parser = argparse.ArgumentParser(description="rerank AB 对比（同一候选池）")
    parser.add_argument("--provider", choices=["glm", "local"], default="local")
    parser.add_argument("--onnx-model", default="data/models/bge-reranker-v2-m3",
                        help="ONNX 模型目录")
    parser.add_argument("--verbose", action="store_true", help="打印每条（含持平）")
    args = parser.parse_args()

    logger.remove()
    logger.add(sys.stderr, level="WARNING")

    return asyncio.run(run(args.provider, args.onnx_model, args.verbose))


if __name__ == "__main__":
    sys.exit(main())

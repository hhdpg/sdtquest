#!/usr/bin/env python3
"""真实问答集回归：真实用户原话能否召回正确卡。

与 eval_cards 的区别：
    eval_cards 跑的是维护者构造的同域集（有循环验证问题）。
    本脚本只跑真实用户原话，是「改动是否真的帮到线上」的判据。

用法:
    uv run scripts/eval_real.py                 # 默认 glm
    uv run scripts/eval_real.py --provider local
    uv run scripts/eval_real.py --verbose       # 打印每条的名次

退出码：可答样本 Top-1 命中率 < 阈值时返回 1（用于发布门禁）。
"""

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from loguru import logger

from scripts.real_cases import answerable_cases, unanswerable_cases


async def run(provider: str, verbose: bool) -> tuple[int, int, int, int]:
    """
    跑真实集检索。

    Returns:
        (可答样本 Top-1 命中数, 可答样本数, 不可答样本被误确认数, 不可答样本数)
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
    cases = answerable_cases()
    print(f"\n【可答样本】（provider={provider}）")
    for c in cases:
        results = await retriever.retrieve(c.question, top_k=3)
        top1 = results[0].id if results else "无命中"
        # gold 在 top-3 内也算召回（答案可由多卡组合）
        ids = [r.id for r in results]
        rank = ids.index(c.gold_card) + 1 if c.gold_card in ids else 0
        hit = rank == 1
        ok += hit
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
    bad = unanswerable_cases()
    print("\n【不可答样本】（应澄清或拒答）")
    for c in bad:
        q = Question(text=c.question, sender_id="u", conversation_id="c")
        clarify = svc._needs_clarification(q, None)
        if clarify:
            print(f"  ✅ 澄清   {c.question[:36]:<38} → {clarify[:24]}")
            continue
        results = await retriever.retrieve(c.question, top_k=3)
        confirmed = bool(results) and results[0].relevance_source in ("rule", "dense")
        wrong += confirmed
        tag = "⚠️ 误确认" if confirmed else "✅ 未确认"
        print(f"  {tag} {c.question[:36]:<38} "
              f"→ {results[0].id if results else '无命中'}")
    print(f"  ── 未拦截且误确认 {wrong}/{len(bad)}")

    return ok, len(cases), wrong, len(bad)


def main() -> int:
    parser = argparse.ArgumentParser(description="真实问答集回归")
    parser.add_argument("--provider", choices=["glm", "local"], default="glm")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--min-top1", type=float, default=0.6,
                        help="可答样本 Top-1 命中率门禁（默认 0.6，真实集样本少）")
    args = parser.parse_args()

    logger.remove()
    logger.add(sys.stderr, level="WARNING")

    ok, total, wrong, bad_total = asyncio.run(run(args.provider, args.verbose))

    rate = ok / total if total else 0
    print("\n" + "=" * 60)
    print(f"真实集 Top-1 命中率: {rate:.0%}（{ok}/{total}）")
    print(f"不可答样本误确认:   {wrong}/{bad_total}")
    return 0 if rate >= args.min_top1 else 1


if __name__ == "__main__":
    sys.exit(main())

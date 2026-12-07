#!/usr/bin/env python3
"""知识卡片索引构建脚本。

把 data/cards 下的 YAML 卡片向量化并写入指定 provider 的向量库。

为什么需要按 provider 分别建库：
    本地 bge-m3 与远程 GLM embedding-3 的向量维度、语义空间都不同，
    不能共用一个 Chroma 集合，否则维度冲突直接报错、或检索结果错乱。
    因此每个 provider 各自一份索引。

用法:
    # 建本地索引（bge-m3）
    uv run scripts/build_index.py --provider local

    # 建远程索引（GLM embedding-3，需要先配 GLM_API_KEY）
    uv run scripts/build_index.py --provider glm

    # 两个都建
    uv run scripts/build_index.py --provider all

    # 只增量追加（不清空）
    uv run scripts/build_index.py --provider local --no-clear
"""

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from loguru import logger

from src.config import settings
from src.llm.factory import SUPPORTED_PROVIDERS, collection_for
from src.rag.embedding import EmbeddingService
from src.rag.vectorstore import ChromaVectorStore
from src.rag.card_loader import (
    build_views,
    compute_fingerprint,
    load_cards,
    write_manifest,
)

# 卡片加载与转换统一走 src/rag/card_loader.py，避免与评估脚本两处漂移


async def build_for_provider(provider: str, cards: list[dict], clear: bool) -> int:
    """
    为单个 provider 建索引。

    Args:
        provider: local / glm
        cards: 卡片列表
        clear: 是否先清空该集合

    Returns:
        写入的向量条数
    """
    collection = collection_for(provider)
    store = ChromaVectorStore(collection_name=collection)
    embed = EmbeddingService.for_provider(provider)

    if clear:
        print(f"🗑️  [{provider}] 清空集合 {collection}")
        await store.clear()

    # 一卡多视角：每张卡产出 qa / summary / detail 三类视图，
    # 每个视图一个向量。检索后按 card_id 聚合回卡片。
    views = [v for c in cards for v in build_views(c)]
    print(f"🔢 [{provider}] {len(cards)} 张卡 → {len(views)} 个视图向量 → {collection}")

    embeddings = await embed.embed_documents([v.text for v in views])
    await store.add_views(views, embeddings)

    count = await store.count()
    print(f"✅ [{provider}] 入库完成，集合 {collection} 现有 {count} 条")

    # 写索引清单：记录本次建库对应的卡片指纹，供启动自检比对。
    fingerprint = compute_fingerprint(cards)
    manifest_path = Path(settings.CHROMA_PERSIST_DIR) / f"manifest_{provider}.json"
    write_manifest(manifest_path, provider, len(cards), fingerprint)
    print(f"📝 [{provider}] 索引清单 → {manifest_path} | fingerprint={fingerprint}")

    return count


async def main_async(args) -> int:
    root = Path(args.dir)
    if not root.is_dir():
        print(f"❌ 目录不存在: {root}")
        return 1

    cards = load_cards(root)
    if not cards:
        print("❌ 未加载到卡片")
        return 1

    providers = list(SUPPORTED_PROVIDERS) if args.provider == "all" else [args.provider]

    for provider in providers:
        try:
            await build_for_provider(provider, cards, clear=not args.no_clear)
        except Exception as e:
            print(f"❌ [{provider}] 建库失败: {e}")
            if args.provider != "all":
                return 1

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="按 provider 构建卡片向量索引")
    parser.add_argument("--dir", type=str, default="data/cards", help="卡片目录")
    parser.add_argument(
        "--provider", choices=[*SUPPORTED_PROVIDERS, "all"], default="local",
        help="为哪个供应商建库（默认 local）",
    )
    parser.add_argument("--no-clear", action="store_true", help="不清空已有集合，追加写入")
    args = parser.parse_args()

    logger.remove()
    logger.add(sys.stderr, level="WARNING")

    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())

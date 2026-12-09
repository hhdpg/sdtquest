#!/usr/bin/env python3
"""知识卡片索引构建脚本（blue-green）。

把 data/cards 下的 YAML 卡片向量化并写入向量库，采用蓝绿方式：
    · 每次构建写到一个**新的版本化集合**（如 knowledge_base__v20261209_1430）；
    · **不删除任何旧集合**，旧版本磁盘数据全部保留，可随时回滚；
    · 构建+校验完成后，把指针（data/active_kb.json）切到新集合；
    · 在线服务读到指针变化即热切换到新集合（无需重启，无空窗）。

为什么是 blue-green 而不是「清空重建」：
    清空重建（delete + create）有「删到写完」的空窗，且运行中的服务持有
    旧集合句柄不会自动切过去。版本化集合 + 指针切换彻底避免这两点，
    且任何一次构建都是「新增一份」，旧数据不丢。

为什么按 provider 分别建库：
    本地 bge-m3 与远程 GLM embedding-3 的向量维度、语义空间都不同，
    不能共用一个 Chroma 集合，否则维度冲突直接报错、或检索结果错乱。

用法:
    # 建本地索引（bge-m3），建新版本并切指针
    uv run scripts/build_index.py --provider local

    # 建远程索引（GLM embedding-3）
    uv run scripts/build_index.py --provider glm

    # 两个都建
    uv run scripts/build_index.py --provider all

    # 建新版本但不切指针（预建，稍后手动切）
    uv run scripts/build_index.py --provider local --no-switch

    # 旧版「原地追加到当前集合」（兼容用，不推荐）
    uv run scripts/build_index.py --provider local --in-place
"""

import argparse
import asyncio
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from loguru import logger

from src.config import settings
from src.llm.factory import SUPPORTED_PROVIDERS, default_collection_for
from src.rag.embedding import EmbeddingService
from src.rag.vectorstore import ChromaVectorStore
from src.rag.card_loader import (
    build_views,
    compute_fingerprint,
    load_cards,
    write_manifest,
)
from src.rag.kb_pointer import set_active_collection, versioned_name

# 卡片加载与转换统一走 src/rag/card_loader.py，避免与评估脚本两处漂移


def _new_version() -> str:
    """生成版本串（精确到秒，便于区分同一天多次构建）。"""
    return datetime.now().strftime("%Y%m%d_%H%M%S")


async def build_for_provider(
    provider: str,
    cards: list[dict],
    *,
    switch: bool = True,
    in_place: bool = False,
) -> str:
    """
    为单个 provider 建索引。

    Args:
        provider: local / glm
        cards: 卡片列表
        switch: 构建成功后是否把指针切到新集合
        in_place: True 时退回旧行为（写入当前默认集合，不版本化）

    Returns:
        目标集合名
    """
    if in_place:
        collection = default_collection_for(provider)
    else:
        collection = versioned_name(default_collection_for(provider), _new_version())

    store = ChromaVectorStore(collection_name=collection)
    embed = EmbeddingService.for_provider(provider)

    # 一卡多视角：每张卡产出 qa / summary / detail 三类视图。
    views = [v for c in cards for v in build_views(c)]
    print(f"🔢 [{provider}] {len(cards)} 张卡 → {len(views)} 个视图向量 → {collection}")

    # 新集合是全新的：若同名已存在（极少见）先清空，避免残留孤儿视图。
    # 旧集合（其它版本名）绝不触碰。
    existing = await store.count()
    if existing:
        print(f"♻️  [{provider}] 集合 {collection} 已存在 {existing} 条，先清空")
        await store.clear()

    embeddings = await embed.embed_documents([v.text for v in views])
    await store.add_views(views, embeddings)

    count = await store.count()
    if count < len(cards):
        raise RuntimeError(
            f"[{provider}] 写入条数异常（views={count} < cards={len(cards)}）"
        )
    print(f"✅ [{provider}] 入库完成，集合 {collection} 现有 {count} 条")

    # 写索引清单：按集合名记录指纹（启动/健康检查按当前集合名读）
    fingerprint = compute_fingerprint(cards)
    manifest_path = Path(settings.CHROMA_PERSIST_DIR) / f"manifest_{collection}.json"
    write_manifest(manifest_path, provider, len(cards), fingerprint)
    print(f"📝 [{provider}] 索引清单 → {manifest_path} | fingerprint={fingerprint}")

    if switch and not in_place:
        set_active_collection(provider, collection)
        print(f"🔀 [{provider}] 指针已切到 {collection}（在线服务将热切换）")
    return collection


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
            await build_for_provider(
                provider, cards, switch=not args.no_switch, in_place=args.in_place,
            )
        except Exception as e:
            print(f"❌ [{provider}] 建库失败: {e}")
            if args.provider != "all":
                return 1

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="蓝绿构建卡片向量索引")
    parser.add_argument("--dir", type=str, default="data/cards", help="卡片目录")
    parser.add_argument(
        "--provider", choices=[*SUPPORTED_PROVIDERS, "all"], default="local",
        help="为哪个供应商建库（默认 local）",
    )
    parser.add_argument(
        "--no-switch", action="store_true",
        help="建新版本但不切指针（预建，稍后手动切）",
    )
    parser.add_argument(
        "--in-place", action="store_true",
        help="旧行为：写入当前默认集合，不版本化、不切指针（兼容用，不推荐）",
    )
    args = parser.parse_args()

    logger.remove()
    logger.add(sys.stderr, level="WARNING")

    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())

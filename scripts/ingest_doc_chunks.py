#!/usr/bin/env python3
"""P2-1 原始文档 chunk 兜底集合构建（独立蓝绿集合）。

把 data/manuals 下的原始 markdown（操作手册 / 客服 FAQ / 同城指引等）按
Markdown 标题切成带「标题路径」的 chunk，写入独立集合 sdt_doc_chunks__v<ts>
（不与 knowledge_base 混写），指针记录在 data/active_doc_chunks.json。

切块口径复用 src.rag.chunking（标题优先 + 超长按段落/句子切），
表格块不拦腰截断（src.services.doc_ingest 已验证过的口径）。

用法:
    uv run scripts/ingest_doc_chunks.py --provider local
    uv run scripts/ingest_doc_chunks.py --provider local --no-switch
    uv run scripts/ingest_doc_chunks.py --provider local --dry-run
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from loguru import logger

from src.config import settings

MANUALS_ROOT = Path("data/manuals")
POINTER_PATH = Path("data/active_doc_chunks.json")
MAX_CHUNK_CHARS = 2000
MIN_CHUNK_CHARS = 8


def _iter_manual_files(root: Path) -> list[Path]:
    """收集所有手册 markdown（跳过原始下载件 _raw 目录与隐藏文件）。"""
    files = []
    for p in sorted(root.rglob("*.md")):
        if p.name.startswith("."):
            continue
        if "_raw" in p.parts:
            continue
        files.append(p)
    return files


def _doc_name(path: Path) -> str:
    """资料显示名：取文件名去扩展名。"""
    return path.stem


def _chunk_manual(path: Path, doc_name: str) -> list[dict]:
    """把一份手册切成 chunk dict（text/title_path/doc_name/section）。"""
    from src.rag.chunking import chunk_text

    text = path.read_text(encoding="utf-8")
    chunks = chunk_text(text, max_chars=MAX_CHUNK_CHARS, overlap=0)
    out: list[dict] = []
    for i, ch in enumerate(chunks):
        body = (ch.text or "").strip()
        if len(body) < MIN_CHUNK_CHARS:
            continue
        title_path = (ch.title or "").strip()
        out.append({
            "chunk_id": f"doc::{doc_name}::{i}",
            "doc_name": doc_name,
            "section": title_path,
            "text": body,
            "source_path": str(path),
        })
    return out


def _build_views(chunks: list[dict]) -> list:
    """chunk dict → CardView（复用向量库多视角写入接口）。"""
    from src.domain.models import CardView

    views = []
    for ch in chunks:
        section = ch["section"]
        title = f"{ch['doc_name']} › {section}" if section else ch["doc_name"]
        views.append(CardView(
            vector_id=ch["chunk_id"],
            card_id=ch["chunk_id"],
            view="detail",
            text=f"[原始资料] {title}\n{ch['text']}",
            chunk_index=0,
            chunk_title=section,
            metadata={
                "card_id": ch["chunk_id"],
                "type": "manual",
                "module": "原始资料",
                "title": title,
                "page_name": "原始资料",
                "page_path": "",
                "source_file": ch["source_path"],
                "doc_name": ch["doc_name"],
                "section": section,
                "view": "detail",
                "chunk_index": 0,
                "chunk_title": section,
                "tags": "",
                "error_signatures": "",
                "expires_at": "",
            },
        ))
    return views


def _versioned_name(base: str, version: str) -> str:
    from src.rag.kb_pointer import versioned_name

    return versioned_name(base, version)


def _read_pointer() -> dict:
    if not POINTER_PATH.exists():
        return {}
    try:
        data = json.loads(POINTER_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _set_pointer(provider: str, collection: str) -> None:
    POINTER_PATH.parent.mkdir(parents=True, exist_ok=True)
    data = _read_pointer()
    data[provider] = collection
    tmp = POINTER_PATH.with_suffix(POINTER_PATH.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, POINTER_PATH)


async def run(provider: str, switch: bool, dry_run: bool) -> int:
    files = _iter_manual_files(MANUALS_ROOT)
    if not files:
        print(f"❌ 未找到手册 markdown: {MANUALS_ROOT}")
        return 1

    all_chunks: list[dict] = []
    for p in files:
        name = _doc_name(p)
        chs = _chunk_manual(p, name)
        all_chunks.extend(chs)
        print(f"  · {name}: {len(chs)} 块")

    print(f"共 {len(files)} 份资料 → {len(all_chunks)} 个 chunk")
    if dry_run:
        for ch in all_chunks[:10]:
            print(f"    [{ch['chunk_id']}] {ch['section'][:40]} | {len(ch['text'])}字")
        return 0

    from src.rag.embedding import EmbeddingService
    from src.rag.vectorstore import ChromaVectorStore

    version = datetime.now().strftime("%Y%m%d_%H%M%S")
    collection = _versioned_name(
        settings.RAG_DOC_CHUNK_COLLECTION, version
    )
    store = ChromaVectorStore(collection_name=collection)
    embed = EmbeddingService.for_provider(provider)
    views = _build_views(all_chunks)
    embeddings = await embed.embed_documents([v.text for v in views])
    await store.add_views(views, embeddings)
    count = await store.count()
    print(f"✅ [{provider}] doc chunks 入库完成 | collection={collection} | count={count}")

    if switch:
        _set_pointer(provider, collection)
        print(f"🔀 [{provider}] doc chunk 指针已切到 {collection}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="构建原始文档 chunk 兜底集合")
    parser.add_argument("--provider", choices=["local", "glm"], default="local")
    parser.add_argument("--no-switch", action="store_true", help="只建不切指针")
    parser.add_argument("--dry-run", action="store_true", help="只切块不写库")
    args = parser.parse_args()

    logger.remove()
    logger.add(sys.stderr, level="WARNING")
    return asyncio.run(run(args.provider, switch=not args.no_switch, dry_run=args.dry_run))


if __name__ == "__main__":
    sys.exit(main())

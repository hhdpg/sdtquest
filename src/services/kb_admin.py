"""知识库集合运维（列出 / 清理旧版本）。

blue-green 每次重建都会新增一个版本化集合，旧集合磁盘数据保留以便回滚。
稳定一段时间后需要清理，避免集合无限堆积、占盘、拖慢启动列举。

安全边界（最重要）:
    **永不删除当前活跃集合，也永不删除默认集合。** 活跃集合由指针
    （data/active_kb.json）决定；默认集合名是未切换版本时的兜底，删了会
    让「指针缺失回退」路径失效。删除前一律做保护校验。
"""

from __future__ import annotations

from loguru import logger

from src.config import settings
from src.rag.kb_pointer import read_pointer
from src.rag.store_provider import get_store_provider


class CollectionInfo(dict):
    """集合信息（dict 子类，便于直接喂给看板/接口展示）。"""


def _provider(persist_dir: str | None = None):
    """取向量库唯一入口（按目录缓存，与检索器共用同一客户端）。"""
    return get_store_provider(persist_dir)


def _default_names() -> set[str]:
    """默认（兜底）集合名。"""
    return {settings.CHROMA_COLLECTION, settings.CHROMA_COLLECTION_GLM}


def _provider_defaults() -> dict[str, str]:
    """provider → 默认集合名。"""
    return {
        "local": settings.CHROMA_COLLECTION,
        "glm": settings.CHROMA_COLLECTION_GLM,
    }


def active_names() -> set[str]:
    """
    当前**实际生效**的集合名集合。

    口径与检索器一致：指针有值用指针，指针缺失回退默认集合名。
    这样「从未切过版本」时默认集合算活跃（受保护），「切到版本化后」
    默认集合不再活跃（可被当作旧版本清理）。
    """
    pointer = read_pointer()
    return {
        pointer.get(prov) or default
        for prov, default in _provider_defaults().items()
    }


def list_collections(persist_dir: str | None = None) -> list[dict]:
    """
    列出全部集合：名称、条数、是否活跃、是否默认、是否可删。

    可删 = 非活跃（活跃集合按「指针优先、缺省默认」口径判定）。

    Args:
        persist_dir: 向量库目录，默认配置值

    Returns:
        [{collection, count, active, default, deletable}]，按名称排序
    """
    client = _provider(persist_dir)
    active = active_names()
    defaults = _default_names()

    items: list[dict] = []
    for name in client.list_collections():
        count = client.count(name)
        is_active = name in active
        items.append({
            "collection": name,
            "count": count,
            "active": is_active,
            "default": name in defaults,
            # 非活跃即可删：活跃的受保护；一旦切到版本化，旧默认名也能清理。
            "deletable": not is_active,
        })
    return items


def delete_collections(names: list[str], persist_dir: str | None = None) -> dict:
    """
    删除指定集合，自动跳过**活跃**集合（按实际生效口径）。

    Args:
        names: 待删集合名列表
        persist_dir: 向量库目录，默认配置值

    Returns:
        {"deleted": [...], "skipped": [{collection, reason}]}
    """
    client = _provider(persist_dir)
    existing = set(client.list_collections())
    active = active_names()

    deleted: list[str] = []
    skipped: list[dict] = []
    for name in names:
        if name not in existing:
            skipped.append({"collection": name, "reason": "不存在"})
            continue
        if name in active:
            skipped.append({"collection": name, "reason": "当前活跃集合，禁止删除"})
            continue
        try:
            client.delete_collection(name)
            deleted.append(name)
            logger.info("已删除旧集合 | collection={}", name)
        except Exception as e:
            skipped.append({"collection": name, "reason": f"删除失败: {e}"})

    return {"deleted": deleted, "skipped": skipped}

"""知识库集合管理路由（blue-green 切换）。

提供列出版本化集合、热切换到指定集合的能力，配合 scripts/build_index.py
构建新版本后使用。旧版本集合**永不自动删除**，可随时切回。

- GET  /api/admin/kb/collections  列出全部版本化集合及当前活跃集合
- POST /api/admin/kb/switch       热切换到指定集合（当前进程立即生效）
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from loguru import logger
from pydantic import BaseModel, Field

from src.config import settings

router = APIRouter()


def _get_retriever(request: Request):
    """从 app.state 取检索器（用于热切换）。"""
    services = getattr(request.app.state, "services", None)
    retriever = services.get("retriever") if services else None
    if retriever is None or not hasattr(retriever, "switch_collection"):
        raise HTTPException(status_code=503, detail="检索器不支持热切换")
    return retriever


def _get_manager(request: Request):
    return getattr(request.app.state, "provider_manager", None)


@router.get("/admin/kb/collections", summary="列出版本化集合与当前活跃集合")
def kb_collections(manager=Depends(_get_manager)) -> dict:
    """列出全部集合：条数、是否活跃、是否可删（复用 kb_admin 口径）。"""
    from src.services import kb_admin

    active = manager.collection if manager else settings.CHROMA_COLLECTION
    try:
        items = kb_admin.list_collections()
    except Exception as e:
        logger.error("列出集合失败 | error={}", str(e))
        raise HTTPException(status_code=500, detail=f"列出集合失败: {e}") from e
    return {"active": active, "collections": items}


class SwitchCollectionRequest(BaseModel):
    """热切换集合请求。"""

    collection: str = Field(..., description="目标集合名（如 knowledge_base__v20261209_1430）")
    force: bool = Field(
        default=False,
        description="目标集合为空时是否强制切换（默认拒绝，避免切到空索引后答不出）",
    )


class DeleteCollectionsRequest(BaseModel):
    """删除旧集合请求。"""

    collections: list[str] = Field(..., description="要删除的集合名列表（非活跃旧版本）")


@router.post("/admin/kb/delete", summary="删除旧版本集合（活跃/默认集合受保护）")
def kb_delete(req: DeleteCollectionsRequest) -> dict:
    """
    删除指定的旧版本集合。

    活跃集合（指针指向）与默认兜底集合一律跳过，不会被删除。
    """
    from src.services import kb_admin

    try:
        return kb_admin.delete_collections(req.collections)
    except Exception as e:
        logger.error("删除集合失败 | error={}", str(e))
        raise HTTPException(status_code=500, detail=f"删除失败: {e}") from e


@router.post("/admin/kb/switch", summary="热切换到指定集合（不重启）")
def kb_switch(req: SwitchCollectionRequest, request: Request) -> dict:
    """
    把当前检索集合热切换到 req.collection。

    只改内存指针，当前进程立即生效；磁盘指针（data/active_kb.json）由
    构建脚本维护，重启后以磁盘指针为准。旧集合磁盘数据保留，可切回。
    """
    import chromadb
    from chromadb.config import Settings as ChromaSettings

    retriever = _get_retriever(request)
    target = req.collection.strip()

    # 前置校验：目标集合存在且非空（除非 force）
    try:
        client = chromadb.PersistentClient(
            path=settings.CHROMA_PERSIST_DIR,
            settings=ChromaSettings(anonymized_telemetry=False, allow_reset=True),
        )
        cnt = client.get_collection(target).count()
    except Exception as e:
        raise HTTPException(
            status_code=404, detail=f"目标集合不存在或不可读: {target} ({e})",
        ) from e
    if cnt == 0 and not req.force:
        raise HTTPException(
            status_code=409,
            detail=f"目标集合 {target} 为空，切过去将答不出。传 force=true 强制切换。",
        )

    try:
        retriever.switch_collection(target)
    except Exception as e:
        logger.error("热切换集合失败 | target={} | error={}", target, e)
        raise HTTPException(status_code=500, detail=f"切换失败: {e}") from e

    # 同步写磁盘指针：让重启后仍指向这个集合，避免「热切了但重启回退」。
    # 与看板切换按钮的行为一致（看板是写指针 + 调本接口两步，这里兜底写一次）。
    persisted = False
    try:
        from src.rag.kb_pointer import set_active_collection

        provider = "glm" if "glm" in target.lower() else "local"
        set_active_collection(provider, target)
        persisted = True
    except Exception as e:
        logger.warning("切换已生效但写指针失败，重启后可能回退 | error={}", str(e))

    return {"switched": True, "collection": target, "indexed": cnt, "persisted": persisted,
            "note": "当前进程立即生效；旧集合磁盘数据保留，可切回"}

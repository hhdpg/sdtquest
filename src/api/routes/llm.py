"""LLM 供应商管理路由模块。

提供运行时的供应商查看与切换能力：
- GET  /api/llm/status     查看当前 provider、模型与索引条数
- GET  /api/llm/providers  列出支持的 provider
- GET  /api/llm/presets    列出场景预设及其当前可用性与目标集合
- POST /api/llm/switch     切换 provider，或按 preset 一次性切「对话+embedding」

注意：切换只影响当前进程，重启后以 .env 的 LLM_PROVIDER / EMBEDDING_PROVIDER
为准。切换后若目标 embedding 索引为空，问答会因检索不到知识而降级，建议切换前
先执行 scripts/build_index.py --provider <name>。
"""

from fastapi import APIRouter, Depends, HTTPException, Request
from loguru import logger
from pydantic import BaseModel, Field, model_validator

from src.config import settings
from src.llm.factory import PRESETS, SUPPORTED_PROVIDERS, LLMProviderManager

router = APIRouter()


def get_provider_manager(request: Request) -> LLMProviderManager:
    """从 app.state 获取供应商管理器"""
    manager = getattr(request.app.state, "provider_manager", None)
    if manager is None:
        raise RuntimeError("LLMProviderManager 未初始化")
    return manager


class SwitchRequest(BaseModel):
    """切换请求：provider 与 preset 二选一。"""

    provider: str | None = Field(default=None, description="目标 provider：local 或 glm")
    preset: str | None = Field(default=None, description="场景预设：省心 / 高质 / 兜底")
    force: bool = Field(
        default=False,
        description="目标索引为空时是否强制切换（默认拒绝，避免切换后检索不到知识）",
    )

    @model_validator(mode="after")
    def _exactly_one(self) -> "SwitchRequest":
        if bool(self.provider) == bool(self.preset):
            raise ValueError("provider 与 preset 必须且只能提供一个")
        return self


@router.get("/llm/status", summary="查看当前 LLM 供应商状态")
async def llm_status(
    manager: LLMProviderManager = Depends(get_provider_manager),
) -> dict:
    """返回当前生效的 provider、模型和索引条数。"""
    return manager.describe()


@router.get("/llm/providers", summary="列出支持的 LLM 供应商")
async def llm_providers() -> dict:
    """返回支持的 provider 列表及各自说明。"""
    return {
        "supported": list(SUPPORTED_PROVIDERS),
        "detail": {
            "local": "本地 Ollama（bge-m3 向量，1024 维）",
            "glm": "智谱开放平台（embedding-3 向量，维度可配）",
        },
    }


@router.get("/llm/presets", summary="列出场景预设及其当前可用性")
async def llm_presets(
    manager: LLMProviderManager = Depends(get_provider_manager),
) -> dict:
    """
    返回场景预设：每个预设一次性确定「对话 provider + embedding provider」。

    暴露两个正交开关（对话模型 / embedding 模型）会让人误以为「切了对话
    模型就等于换了整套检索」，所以产品上收成三个可理解的选择。这里同时
    给出每个预设的当前可用性：目标 embedding 集合是否已建、GLM key 是否
    配置——切换前就能看到「切过去有没有答案」，而不是切完发现检索为空。
    """
    from src.rag.store_provider import get_store_provider

    items = []
    for name, spec in PRESETS.items():
        collection = manager.collection_of(spec["embedding_provider"])
        try:
            indexed = get_store_provider().count(collection)
        except Exception as e:
            logger.warning(
                "探测预设索引条数失败 | preset={} | collection={} | error={}",
                name, collection, e,
            )
            indexed = -1

        blockers: list[str] = []
        if indexed == 0:
            blockers.append(
                f"集合 {collection} 为空，请先执行 "
                f"scripts/build_index.py --provider {spec['embedding_provider']}"
            )
        if spec["provider"] == "glm" and not settings.GLM_API_KEY:
            blockers.append("GLM_API_KEY 未配置")

        items.append({
            "name": name,
            "provider": spec["provider"],
            "embedding_provider": spec["embedding_provider"],
            "collection": collection,
            "indexed": indexed,
            "available": not blockers,
            "blockers": blockers,
            "active": name == manager.current_preset,
        })
    return {
        "current": manager.current_preset,
        "presets": items,
    }


@router.post("/llm/switch", summary="运行时切换供应商或场景预设")
async def llm_switch(
    req: SwitchRequest,
    manager: LLMProviderManager = Depends(get_provider_manager),
) -> dict:
    """
    运行时切换 LLM 供应商。

    - 传 `provider`：只换对话模型，embedding 保持不变（原行为）。
    - 传 `preset`：「省心 / 高质 / 兜底」一次性把对话与 embedding 一起切到
      该场景，避免用户以为「切了模型」却仍在用另一套向量量纲。

    两种方式都无需重启。切换只影响当前进程，重启后以 .env 为准。
    """
    # 目标状态：对话 provider + embedding provider（按预设或沿用当前）
    if req.preset:
        spec = PRESETS.get(req.preset)
        if spec is None:
            raise HTTPException(
                status_code=400,
                detail=f"未知场景 preset={req.preset}，可选: {', '.join(PRESETS)}",
            )
        target_chat = spec["provider"]
        target_emb = spec["embedding_provider"]
    else:
        target_chat = (req.provider or "").lower().strip()
        if target_chat not in SUPPORTED_PROVIDERS:
            raise HTTPException(
                status_code=400,
                detail=f"不支持的 provider: {target_chat}，"
                       f"可选: {', '.join(SUPPORTED_PROVIDERS)}",
            )
        target_emb = manager.embedding_provider

    # 前置校验 1：目标对话 provider 可用（GLM 需 API Key）。先探测不改变状态。
    try:
        bundle = manager.get_bundle(target_chat)
    except Exception as e:
        logger.error("准备 provider 失败 | target={} | error={}", target_chat, e)
        raise HTTPException(
            status_code=400,
            detail=f"无法初始化 provider {target_chat}: {e}. "
                   f"智谱需先在 .env 配置 GLM_API_KEY",
        ) from e

    # 前置校验 2：目标 embedding 集合非空。检索用的向量集合由 embedding
    # provider 决定，与对话 provider 解耦，所以要校验 target_emb 的集合
    # （预设可能把 embedding 一起切走，不能只看当前 collection）。
    try:
        from src.rag.store_provider import get_store_provider

        emb_collection = manager.collection_of(target_emb)
        count = get_store_provider().count(emb_collection)
    except Exception as e:
        logger.warning(
            "探测索引条数失败 | collection={} | error={}",
            getattr(manager, "collection", "?"), e,
        )
        emb_collection = manager.collection_of(target_emb)
        count = -1

    if count == 0 and not req.force:
        raise HTTPException(
            status_code=409,
            detail=(
                f"检索向量集合 {emb_collection} 为空，问答检索不到任何知识。"
                f"请先执行 scripts/build_index.py --provider {target_emb} 建库，"
                f"或传 force=true 强制切换。"
            ),
        )

    old_chat = manager.current
    old_emb = manager.embedding_provider
    try:
        if req.preset:
            manager.switch_preset(req.preset)
        else:
            manager.switch(target_chat)
    except Exception as e:
        logger.error("切换失败 | target={} | error={}", req.preset or target_chat, e)
        raise HTTPException(status_code=500, detail=f"切换失败: {e}") from e

    logger.info(
        "provider 切换成功 | chat {} -> {} | embedding {} -> {}",
        old_chat, manager.current, old_emb, manager.embedding_provider,
    )
    return {
        "switched": True,
        "preset": manager.current_preset,
        "from": old_chat,
        "to": manager.current,
        "embedding_from": old_emb,
        "embedding_to": manager.embedding_provider,
        "model": bundle.model,
        "embedding_provider": manager.embedding_provider,
        "collection": manager.collection,
        "indexed": count,
        "note": "preset 会同时切换对话与 embedding；provider 只切对话模型",
    }

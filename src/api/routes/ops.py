"""运营面板接口（内置 /ops 控制台）。

四个视图共用这一套接口：
- 总览：GET  /api/ops/overview
- 问答明细：GET /api/ops/questions、GET /api/ops/questions/{id}
- 知识运营：GET/POST /api/ops/review、GET/POST /api/ops/kb
- 运行指标：GET /api/ops/metrics、GET /api/ops/health

安全边界：
    写操作（补卡通过/拒绝、重建索引、集合切换/删除）默认只允许本机来源，
    防止面板误暴露到公网被改知识库。经网关暴露时由网关鉴权，并置
    OPS_ALLOW_REMOTE_WRITE=true。
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from loguru import logger
from pydantic import BaseModel, Field

from src.config import settings

router = APIRouter()

_PROJECT_ROOT = Path(__file__).resolve().parents[3]

# ── 重建索引进度（进程内状态，供后台任务与轮询接口共享） ──
# 重建是分钟级操作：不能占着 HTTP 请求、更不能阻塞事件循环（机器人、/health、
# /metrics 都在同一个循环上）。这里把「状态」与「执行」拆开——路由只启动任务
# 并立即返回，前端轮询 /ops/kb/rebuild/status 看进度。
_REBUILD: dict[str, Any] = {
    "running": False,
    "started_at": "",
    "finished_at": "",
    "ok": None,
    "message": "未运行",
    "built": [],
    "failed": [],
    "switched": [],
    "skipped": [],
}
# 必须持有引用：asyncio 只弱引用任务，不保存会被 GC 回收导致中途取消。
_rebuild_task: asyncio.Task | None = None


def _configured_skip_providers() -> set[str]:
    """
    读取配置里「永久跳过重建」的 embedding provider（REBUILD_SKIP_PROVIDERS）。

    与运行时跳过（429 后在 app.state 里记一次、重启即失）分开：
    这里来自 .env，重启后仍生效，用于「某路 embedding 长期不可用」的场景。

    Returns:
        跳过的 provider 名集合（非法值忽略并告警）
    """
    raw = (settings.REBUILD_SKIP_PROVIDERS or "").strip()
    if not raw:
        return set()
    allowed = {"local", "glm"}
    chosen = {p.strip().lower() for p in raw.split(",") if p.strip()}
    invalid = chosen - allowed
    if invalid:
        logger.warning(
            "REBUILD_SKIP_PROVIDERS 含未知 provider，已忽略 | invalid={}",
            ",".join(sorted(invalid)),
        )
    return chosen & allowed


# ── 访问控制 ────────────────────────────────────────
def _is_local_request(request: Request) -> bool:
    """
    判断请求是否来自本机（回环地址）。

    只看 TCP 对端地址，不信任 X-Forwarded-For（可伪造）；经反向代理访问时
    对端是代理 IP，需要显式开启 OPS_ALLOW_REMOTE_WRITE 并在网关侧鉴权。
    """
    host = request.client.host if request.client else ""
    if not host:
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        # IPv6 形态的 localhost 或主机名兜底
        return host in ("localhost", "::1")


def _require_write(request: Request) -> None:
    """写操作守卫：非本机且未显式放行时拒绝。"""
    if settings.OPS_ALLOW_REMOTE_WRITE or _is_local_request(request):
        return
    raise HTTPException(
        status_code=403,
        detail="运营面板写操作仅限本机访问；远程使用请由网关鉴权后置 OPS_ALLOW_REMOTE_WRITE=true",
    )


def _operator(request: Request) -> str:
    """操作人标识：配置优先，否则取系统用户名，便于审核记录追溯。"""
    if settings.OPS_OPERATOR:
        return settings.OPS_OPERATOR
    try:
        return socket.gethostname().split(".")[0] or "ops"
    except Exception:
        return "ops"


# ── 总览 ────────────────────────────────────────────
@router.get("/ops/overview", summary="运营面板总览")
async def ops_overview(days: int = Query(default=7, ge=1, le=90)) -> dict[str, Any]:
    """KPI、趋势、分类分布、高频问题、未命中分型与环比。"""
    from src.services import ops_data

    return ops_data.fetch_overview(days=days)


@router.get("/ops/health", summary="面板健康摘要")
async def ops_health(request: Request) -> dict[str, Any]:
    """服务/组件健康与索引一致性（复用 /health/detailed 的计算口径）。"""
    from src.api.routes.health import detailed_health_check

    detail = await detailed_health_check(request)
    llm_status: dict[str, Any] = {}
    manager = getattr(request.app.state, "provider_manager", None)
    if manager is not None:
        try:
            llm_status = manager.describe()
        except Exception as e:
            logger.warning("读取 LLM 状态失败 | error={}", str(e))
    return {"health": detail, "llm": llm_status}


# ── 问答明细 ────────────────────────────────────────
@router.get("/ops/questions", summary="问答明细列表")
async def ops_questions(
    days: int = Query(default=7, ge=1, le=90),
    status: str | None = Query(default=None, description="success/no_match/error/timeout"),
    reason: str | None = Query(default=None, description="未命中分型"),
    keyword: str | None = Query(default=None, max_length=100),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> dict[str, Any]:
    """分页查询问答明细，支持状态/分型/关键字筛选。"""
    from src.services import ops_data

    return ops_data.fetch_questions(
        days=days, status=status, reason=reason,
        keyword=ops_data.sanitize_keyword(keyword),
        page=page, page_size=page_size,
    )


@router.get("/ops/questions/{record_id}", summary="单条问答诊断详情")
async def ops_question_detail(record_id: str) -> dict[str, Any]:
    """答案、来源、检索各阶段候选、Prompt 与接地命中。"""
    from src.services import ops_data

    detail = ops_data.fetch_question_detail(record_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="记录不存在")
    return detail


# ── 知识运营：文档导入（#24）─────────────────────────
class ImportParseRequest(BaseModel):
    """文档解析请求（JSON + base64，避免引入 multipart 依赖）。"""

    filename: str = Field(..., max_length=200, description="原文件名（决定格式）")
    content_b64: str = Field(..., description="文件字节的 base64 编码")


class ImportDraftRequest(BaseModel):
    """按选中的节生成待审草稿。"""

    upload_id: str = Field(..., min_length=8, max_length=64, description="解析会话 ID")
    indices: list[int] = Field(default_factory=list, description="要生成的节序号（空=全部）")
    module: str = Field(default="", max_length=40, description="业务模块（可空→_drafts）")
    owner: str = Field(default="", max_length=40, description="负责人（可空）")


def _doc_ingest():
    """延迟导入，避免 API 启动期加载 pypdf/pandoc 相关逻辑。"""
    from src.services import doc_ingest

    return doc_ingest


@router.post("/ops/import/parse", summary="解析上传文档为分节预览")
def ops_import_parse(req: ImportParseRequest, request: Request) -> dict[str, Any]:
    """
    解析 upload 文档并返回分节预览（不写 data/cards、不生成草稿）。

    大文件用 JSON+base64 传输：当前依赖集没有 python-multipart，
    引入 multipart 会让 CI 的 `uv sync --frozen` 与部署镜像多一层风险。
    """
    _require_write(request)
    import base64
    import binascii

    di = _doc_ingest()
    try:
        data = base64.b64decode(req.content_b64, validate=True)
    except (binascii.Error, ValueError) as e:
        raise HTTPException(status_code=400, detail=f"文件内容不是合法 base64：{e}") from e
    try:
        parsed = di.parse_document(
            req.filename, data, max_mb=settings.DOC_INGEST_MAX_MB,
            keep_dir=settings.DOC_INGEST_DIR,
        )
    except di.DocIngestError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    # 顺带清理过期会话（7 天），避免上传目录无限膨胀
    try:
        di.purge_old(settings.DOC_INGEST_DIR)
    except Exception as e:
        logger.debug("上传目录清理跳过 | error={}", str(e))

    payload = parsed.to_dict()
    for s in payload["sections"]:
        # 预览在服务端算一次，前端不必存全文
        s["preview"] = di.Section(**s).preview()
    return {
        "ok": True,
        "upload_id": parsed.upload_id,
        "filename": parsed.filename,
        "char_count": parsed.char_count,
        "sections": payload["sections"],
        "warnings": parsed.warnings,
    }


@router.post("/ops/import/drafts", summary="把选中的节生成待审草稿")
def ops_import_drafts(req: ImportDraftRequest, request: Request) -> dict[str, Any]:
    """
    将解析会话里选中的节转成骨架草稿，写入审核队列（origin=import）。

    草稿的 one_liner/body 仍是占位符 + 文档原文，业务结论由人工在审核页补全；
    这是全项目「模型不许编业务事实」边界的延续。
    """
    _require_write(request)
    di = _doc_ingest()
    from src.infrastructure.review_queue import ReviewQueue

    parsed = di.load_parsed(req.upload_id, keep_dir=settings.DOC_INGEST_DIR)
    if parsed is None:
        raise HTTPException(status_code=404, detail="解析会话不存在或已过期，请重新上传")

    wanted = set(req.indices or [])
    sections = [s for s in parsed.sections if not wanted or s.index in wanted]
    if not sections:
        raise HTTPException(status_code=400, detail="没有可生成的节（检查 indices）")

    queue = ReviewQueue(settings.REVIEW_QUEUE_DB_PATH)
    from src.services.card_form import dump_card_yaml, guess_card_id
    from src.infrastructure.review_queue import fingerprint

    # 先算出全部 card_id，让同一手册的各节互相关联：
    # 孤立卡会被 validate_cards 判失败，且检索时无法串联上下文。
    card_ids = []
    for s in sections:
        title = di.section_leaf_title(s)[:40]
        card_ids.append(guess_card_id(
            title, module=req.module, card_type=s.suggested_type,
        ))

    created, skipped = 0, 0
    for s, cid in zip(sections, card_ids):
        card = di.build_draft(
            s, filename=parsed.filename, module=req.module, owner=req.owner,
            related=card_ids,
        )
        # 指纹用「文件#节路径」：不同手册同名章节（如「注意事项」）不应互相去重
        seed = f"{parsed.filename}#{s.title}"
        draft_id = f"draft-{fingerprint(seed)}"
        ok = queue.add(
            draft_id=draft_id,
            # question 用叶标题而非「文件 > 路径」：审核页会用 question 生成
            # anchors，路径会被误当成问法，也会让草稿列表难读。
            question=di.section_leaf_title(s),
            yaml_content=dump_card_yaml(card),
            mode="new",
            origin="import",
            fp_seed=seed,
        )
        if ok:
            created += 1
        else:
            skipped += 1
    logger.info(
        "文档导入生成草稿 | file={} | created={} | skipped={}",
        parsed.filename, created, skipped,
    )
    return {
        "ok": True,
        "created": created,
        "skipped": skipped,
        "message": f"已生成 {created} 条待审草稿"
                   + (f"，{skipped} 条已存在跳过" if skipped else ""),
    }


# ── 知识运营：补卡审核 ───────────────────────────────
class DraftAction(BaseModel):
    """补卡草稿的保存/通过/拒绝请求。"""

    action: str = Field(..., description="save / approve / reject")
    form: dict[str, Any] = Field(default_factory=dict, description="表单值（save/approve）")
    reviewer: str = Field(default="", description="审核人（空则用面板操作人）")
    merge_target: str = Field(default="", description="并入的目标卡 card_id（amend）")
    target_mode: str = Field(default="", description="approve 时的处置：new=判定新建卡；空=沿用草稿")
    answer_mode: str = Field(default="keep", description="keep=只并问法 / replace=替换老卡答案")
    reason: str = Field(default="", description="拒绝原因")


@router.get("/ops/review", summary="补卡待审队列")
async def ops_review(limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
    """待审草稿（含已解析的表单初值）+ 统计 + 最近处理记录。"""
    from src.services import ops_data

    return ops_data.fetch_review_queue(limit=limit)


@router.get("/ops/cards/{card_id}", summary="单张卡片的审核上下文")
async def ops_card_context(
    card_id: str, draft_id: str = Query(default=""),
) -> dict[str, Any]:
    """
    指定卡的详情与问法差集（审核页切换「并入目标卡」时局部刷新用）。

    Args:
        card_id: 目标卡 ID
        draft_id: 草稿 ID，用于算「本次要并入的问法」
    """
    from src.services import ops_data

    return ops_data.fetch_card_context(card_id, draft_id=draft_id)


@router.post("/ops/review/{draft_id}", summary="补卡草稿操作")
def ops_review_action(
    draft_id: str, req: DraftAction, request: Request,
) -> dict[str, Any]:
    """
    对一条补卡草稿执行保存/通过/拒绝。

    - save：把表单写回草稿 YAML，不落库；
    - approve：校验通过后写 data/cards 并标记已通过（amend 时并入老卡）；
    - reject：标记拒绝并记录原因，夜跑不再重复生成。
    """
    _require_write(request)
    from src.infrastructure.review_queue import ReviewQueue
    from src.services import card_form
    from src.services.review_actions import ReviewActions

    queue = ReviewQueue(settings.REVIEW_QUEUE_DB_PATH)
    actions = ReviewActions(queue, cards_dir=str(_PROJECT_ROOT / "data/cards"))
    draft = queue.get(draft_id)
    if draft is None:
        raise HTTPException(status_code=404, detail="草稿不存在")
    reviewer = req.reviewer or _operator(request)

    if req.action == "reject":
        ok = actions.reject(draft_id, reviewer=reviewer, reason=req.reason)
        if not ok:
            raise HTTPException(status_code=500, detail="拒绝失败")
        return {"ok": True, "message": "已拒绝，同一问题夜跑不再生成"}

    try:
        base = actions.parse(draft)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"草稿解析失败：{e}") from e

    form = dict(req.form or {})
    form.setdefault("_question", draft.get("question", ""))
    if req.action == "approve" and req.target_mode == "new" and not req.merge_target:
        # 「判定为另一件事」= 补新卡，不是并入：草稿骨架里的 card_id 被草稿
        # 生成写成了老卡 id，沿用它新建会撞已有文件。丢掉 card_id/related，
        # 让 card_form 按问题重新生成一个可读 id。
        base = {k: v for k, v in base.items() if k not in ("card_id", "related")}
        form.pop("card_id", None)
    yaml_text = card_form.form_to_yaml(form, base_card=base)

    if req.action == "save":
        passed = actions.save_edit(draft_id, yaml_text)
        return {"ok": passed, "message": "已保存草稿" if passed else "保存失败"}

    if req.action != "approve":
        raise HTTPException(status_code=400, detail=f"未知操作：{req.action}")

    # 通过：校验 →（amend 时定向并入老卡）→ 标记已通过
    keep_only = bool(req.merge_target) and req.answer_mode == "keep"
    if not keep_only:
        errs = card_form.validate_form(form)
        if errs:
            return {"ok": False, "errors": errs, "message": "校验未通过"}
    actions.save_edit(draft_id, yaml_text)
    # merge_target 显式给出时定向并入；显式传 new 表示「判定为另一件事」，新建卡。
    # 两者都为空时沿用草稿原有 mode，兼容旧前端。
    if req.merge_target:
        try:
            queue.set_mode(draft_id, "amend", req.merge_target)
        except Exception as e:
            logger.warning("设置并入目标失败 | draft={} | error={}", draft_id, e)
    elif req.target_mode == "new":
        queue.set_mode(draft_id, "new", "")
    ok, msg = actions.approve(draft_id, reviewer=reviewer, answer_mode=req.answer_mode)
    return {"ok": ok, "message": msg}


# ── 知识运营：集合与索引 ─────────────────────────────
async def _refresh_index_status(app) -> dict[str, Any]:
    """
    重算索引一致性并刷新 app.state。

    索引状态在启动时只算一次；重建/切换集合后必须重算，否则 /health 与面板
    会一直显示旧的「降级」结论，运维无法确认重建是否真的生效。
    """
    try:
        from src.main import _check_index_consistency

        status = await _check_index_consistency()
        app.state.index_status = status
        return status
    except Exception as e:
        logger.warning("索引一致性重算失败 | error={}", str(e))
        return {}


@router.get("/ops/kb", summary="知识库集合与索引状态")
async def ops_kb(request: Request) -> dict[str, Any]:
    """blue-green 集合列表、指针与当前 embedding provider。"""
    from src.services import ops_data

    snap = ops_data.fetch_collections()
    # 以运行期 manager 为准（预设可能在运行期切换 embedding provider），
    # 回退到静态配置，避免面板把「实际在用的集合」标错。
    manager = getattr(request.app.state, "provider_manager", None)
    snap["embedding_provider"] = (
        getattr(manager, "embedding_provider", None)
        or settings.EMBEDDING_PROVIDER or settings.LLM_PROVIDER
    ).lower().strip()
    return snap


class KbSwitchRequest(BaseModel):
    """集合切换请求。"""

    collection: str = Field(..., description="目标集合名")
    force: bool = Field(default=False, description="目标集合为空时是否强制切换")


class KbDeleteRequest(BaseModel):
    """旧集合删除请求。"""

    collections: list[str] = Field(..., description="待删除的旧版本集合名")


@router.post("/ops/kb/switch", summary="热切换活跃集合")
async def ops_kb_switch(req: KbSwitchRequest, request: Request) -> dict[str, Any]:
    """
    把在线服务切到指定集合（立即生效，不重启）。

    前置校验目标集合存在且非空；同时写磁盘指针，重启后仍生效；
    切换后重算索引一致性，让健康检查反映新集合的真实状态。
    """
    _require_write(request)
    from src.rag.kb_pointer import set_active_collection
    from src.rag.store_provider import get_store_provider

    target = req.collection.strip()
    provider_store = get_store_provider()
    if not provider_store.collection_exists(target):
        raise HTTPException(status_code=404, detail=f"集合不存在或不可读：{target}")
    cnt = provider_store.count(target)
    if cnt == 0 and not req.force:
        raise HTTPException(status_code=409, detail=f"集合 {target} 为空，切过去将答不出")

    retriever = None
    services = getattr(request.app.state, "services", None)
    if isinstance(services, dict):
        retriever = services.get("retriever")
    if retriever is None or not hasattr(retriever, "switch_collection"):
        raise HTTPException(status_code=503, detail="检索器不支持热切换")
    try:
        retriever.switch_collection(target)
    except Exception as e:
        logger.error("热切换集合失败 | target={} | error={}", target, e)
        raise HTTPException(status_code=500, detail=f"切换失败：{e}") from e

    provider = "glm" if "glm" in target.lower() else "local"
    persisted = True
    try:
        set_active_collection(provider, target)
    except Exception as e:
        persisted = False
        logger.warning("切换已生效但写指针失败 | error={}", str(e))
    await _refresh_index_status(request.app)
    return {"ok": True, "collection": target, "indexed": cnt, "persisted": persisted}


@router.post("/ops/kb/delete", summary="删除旧版本集合")
def ops_kb_delete(req: KbDeleteRequest, request: Request) -> dict[str, Any]:
    """
    删除旧版本集合（活跃集合与默认兜底集合受保护）。

    删除后重算索引一致性，避免删掉的集合仍被健康检查当作当前集合。
    """
    _require_write(request)
    from src.services import kb_admin

    try:
        result = kb_admin.delete_collections(req.collections)
    except Exception as e:
        logger.error("删除集合失败 | error={}", str(e))
        raise HTTPException(status_code=500, detail=f"删除失败：{e}") from e
    return result


def _drop_empty_versioned(provider: str) -> None:
    """
    清理某 provider 建库失败后留下的「空版本化集合」。

    建库脚本先建新集合再写向量；embedding 中途失败（如 429）会留下一个
    0 条的空集合。删掉它，避免每次失败在集合列表里堆垃圾。只删「本 provider
    前缀 + __v 版本名 + 0 条」的集合，绝不碰活跃/默认集合。
    """
    try:
        from src.rag.store_provider import get_store_provider

        provider_store = get_store_provider()
        prefix = f"{settings.CHROMA_COLLECTION_GLM if provider == 'glm' else settings.CHROMA_COLLECTION}__v"
        for name in provider_store.list_collections():
            if not name.startswith(prefix):
                continue
            try:
                if provider_store.count(name) == 0:
                    provider_store.delete_collection(name)
                    logger.info("已清理建库失败留下的空集合 | collection={}", name)
            except Exception:
                continue
    except Exception as e:
        logger.warning("清理空集合跳过 | provider={} | error={}", provider, str(e))


@router.post("/ops/kb/rebuild", summary="蓝绿重建索引（后台任务）")
async def ops_kb_rebuild(request: Request) -> dict[str, Any]:
    """
    启动后台重建索引并立即返回；前端轮询 /ops/kb/rebuild/status 看结果。

    为什么不在请求里同步执行：建库要几十秒到十几分钟，阻塞等待会占满
    前端请求（易被网关超时）且此前用同步 subprocess 直接卡死事件循环，
    连带机器人、/health、/metrics 一起停摆。改为 create_task + 异步子进程后
    整个过程中事件循环保持空闲。

    每个 embedding provider 单独构建：一个失败（如 GLM 限流）不影响另一个成功。
    """
    global _rebuild_task
    _require_write(request)
    if _REBUILD["running"]:
        raise HTTPException(status_code=409, detail="已有重建任务在运行，请等待完成")
    # 跳过集 = 配置（重启后仍生效） ∪ 运行时（本进程内 429 自动记住）
    configured_skip = _configured_skip_providers()
    runtime_skip = getattr(request.app.state, "ops_rebuild_skip_providers", None) or set()
    skipped = sorted(configured_skip | set(runtime_skip))
    providers = [p for p in ("local", "glm") if p not in skipped]
    if not providers:
        hint = (
            "所有 provider 都在 REBUILD_SKIP_PROVIDERS / 运行时跳过集中；"
            "请检查 .env 的 REBUILD_SKIP_PROVIDERS"
            if configured_skip else ""
        )
        raise HTTPException(
            status_code=409,
            detail=(f"没有可重建的 embedding provider（已跳过 {', '.join(skipped)}）"
                    + (f"。{hint}" if hint else "")),
        )

    # 先置位再调度任务：create_task 只是把协程排进队列，任务体要到下一次
    # 事件循环调度才执行。若等任务体里再置 running，连点两次仍会起两个任务。
    _REBUILD.update(
        running=True,
        started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        finished_at="",
        ok=None,
        message="构建中",
        built=[],
        failed=[],
        switched=[],
        skipped=skipped,
    )
    # 传 app 而不是 request：响应返回后 request 生命周期结束，后台任务不能再碰它。
    try:
        _rebuild_task = asyncio.create_task(
            _run_rebuild(request.app, providers), name="ops-kb-rebuild",
        )
    except RuntimeError as e:
        # 极端情况（无运行中的事件循环）不要把状态卡在「构建中」
        _REBUILD.update(running=False, ok=False, message=f"启动重建失败：{e}")
        raise HTTPException(status_code=500, detail=f"启动重建失败：{e}") from e
    return {"ok": True, "started": True, "providers": providers,
            "skipped": skipped, "message": "重建已开始"}


@router.get("/ops/kb/rebuild/status", summary="重建索引进度")
async def ops_kb_rebuild_status() -> dict[str, Any]:
    """返回后台重建任务的状态快照（前端 2 秒轮询一次）。"""
    return dict(_REBUILD)


async def _run_rebuild(app, providers: list[str]) -> None:
    """
    后台执行蓝绿重建（不阻塞事件循环）。

    子进程用 create_subprocess_exec 异步等待；chroma 的同步清理放线程池。
    任何异常都收敛到 _REBUILD，前端据 ok/message 提示，不会让任务静默消失。

    Args:
        app: FastAPI 应用（取 services/retriever 与回写 index_status）
        providers: 要构建的 embedding provider 列表
    """
    # 状态（running/started_at/…) 已由路由在调度前置位，这里只接线引用。
    built: list[str] = _REBUILD["built"]
    failed: list[dict[str, str]] = _REBUILD["failed"]
    switched: list[str] = _REBUILD["switched"]

    try:
        for provider in providers:
            proc = await asyncio.create_subprocess_exec(
                "uv", "run", "scripts/build_index.py", "--provider", provider,
                cwd=str(_PROJECT_ROOT),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                out, err = await asyncio.wait_for(proc.communicate(), timeout=900)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                failed.append({"provider": provider, "error": "超时（>15 分钟）"})
                continue
            if proc.returncode != 0:
                detail = (err or out or b"").decode("utf-8", "ignore")[-600:].strip()
                failed.append({
                    "provider": provider,
                    "error": detail or f"exit={proc.returncode}",
                })
                logger.error("重建索引失败 | provider={} | stderr={}", provider, detail)
                # chroma 删除是同步 I/O，放线程池避免卡事件循环
                await asyncio.to_thread(_drop_empty_versioned, provider)
            else:
                built.append(provider)

        if built:
            # 构建脚本每次都会切指针；这里把（本进程参与的）集合热切换过去
            from src.rag.kb_pointer import read_pointer

            services = getattr(app.state, "services", None)
            retriever = services.get("retriever") if isinstance(services, dict) else None
            for coll in read_pointer().values():
                if retriever is not None and hasattr(retriever, "switch_collection"):
                    try:
                        retriever.switch_collection(coll)
                        switched.append(coll)
                    except Exception as e:
                        logger.warning("重建后热切换失败 | coll={} | error={}", coll, e)
            # 重算索引一致性并刷新 app.state，/health 与面板无需重启即看到新状态
            await _refresh_index_status(app)
            _REBUILD["ok"] = True
            _REBUILD["message"] = "索引已重建并切换"
        else:
            _REBUILD["ok"] = False
            _REBUILD["message"] = "重建失败"

        # 429/限流 的 provider 记下来（仅限本进程），下次重建在本进程内跳过，
        # 避免每次都白等一遍。进程重启后靠 .env 的 REBUILD_SKIP_PROVIDERS 兜底。
        runtime_skip = getattr(app.state, "ops_rebuild_skip_providers", None) or set()
        for f in failed:
            if "429" in f["error"] or "限流" in f["error"]:
                runtime_skip.add(f["provider"])
                logger.warning(
                    "provider 因限流/余额不足被本进程跳过重建 | provider={} | "
                    "如需长期跳过请加入 .env 的 REBUILD_SKIP_PROVIDERS={}",
                    f["provider"],
                    ",".join(sorted(runtime_skip)),
                )
        app.state.ops_rebuild_skip_providers = runtime_skip
    except Exception as e:
        logger.exception("重建任务异常 | error={}", e)
        _REBUILD["ok"] = False
        _REBUILD["message"] = f"重建异常：{e}"
    finally:
        _REBUILD["running"] = False
        _REBUILD["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")



# ── 运行指标 ────────────────────────────────────────
@router.get("/ops/metrics", summary="运行指标快照")
async def ops_metrics() -> dict[str, Any]:
    """进程内指标（按中文释义分组）+ p95 + 索引健康。"""
    from src.services import ops_data

    return ops_data.fetch_metrics_snapshot()


# ── 知识运营：字段健康（#25）────────────────────────
@router.get("/ops/kb/health", summary="知识字段填充率与生效状态")
async def ops_kb_health() -> dict[str, Any]:
    """逐字段填写率，并标明是否真正接入检索/Prompt（区分未生效与低填充）。"""
    from src.services import ops_data

    return ops_data.fetch_field_health()


# ── 知识运营：反馈评测样本（#27）────────────────────
@router.get("/ops/eval-cases", summary="反馈回流评测样本")
async def ops_eval_cases(limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
    """样本统计 + 最近列表（needs_gold / labeled / excluded）。"""
    from src.services import ops_data

    return ops_data.fetch_eval_cases(limit=limit)


class EvalCaseExcludeRequest(BaseModel):
    """把一条样本排除出评测集。"""

    reason: str = Field(default="", max_length=200, description="排除原因")


@router.post("/ops/eval-cases/{case_id}/exclude", summary="排除一条评测样本")
async def ops_eval_case_exclude(
    case_id: str, req: EvalCaseExcludeRequest, request: Request,
) -> dict[str, Any]:
    """
    按 case_id 把样本排除出评测集（如人工判定问题不该有答案）。

    样本以 record_id 为主键关联，前端拿到的是 case_id，这里先查出来再改写。
    """
    _require_write(request)
    from src.services.eval_cases import FeedbackEvalStore

    store = FeedbackEvalStore(settings.REVIEW_QUEUE_DB_PATH)
    row = next((c for c in store.list_cases(limit=1000) if c["case_id"] == case_id), None)
    if row is None:
        raise HTTPException(status_code=404, detail="样本不存在")
    ok = store.exclude(
        row["record_id"], reason=req.reason or "人工排除", reviewer=_operator(request),
    )
    return {"ok": ok, "message": "已排除" if ok else "排除失败"}

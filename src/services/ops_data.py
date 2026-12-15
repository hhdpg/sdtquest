"""运营面板数据层（内置 /ops 控制台）。

为什么单独一层：
    与 dashboard_data 一样，取数逻辑与页面分离，便于单测。区别在于面板是
    **应用内页面**，可以读进程内指标注册表、直接调用服务实例，不再靠抓
    /metrics 与独立 Streamlit 进程。

两类数据源：
    · 业务数据：QUESTION_SOURCE=mysql 读 qa_bot_record；否则只读 SQLite
      question_records（mode=ro，不抢主服务写锁）。
    · 运行指标：src.shared.metrics 的进程内快照，毫秒级、无网络往返。

约定：
    所有函数不抛业务异常——库不存在、表结构旧、字段缺失都返回空结构，
    由页面显示「无数据」，而不是整页 500。
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from loguru import logger

from src.config import settings
from src.services.dashboard_data import (
    _resolve_db_path,
    _ro_connect,
    fetch_business_data,
    parse_prometheus_text,
    p95_from_histogram,
)

# 未命中分型的中文口径（与 qa_service 写入值一一对应）
NO_MATCH_LABELS: dict[str, str] = {
    "gap": "检索无结果（真缺知识）",
    "refusal": "命中知识却拒答",
    "low_relevance": "候选不准未确认",
    "clarify": "缺上下文需澄清",
    "unknown": "旧记录未分型",
}

# 问题分类的中文口径
CATEGORY_LABELS: dict[str, str] = {
    "operation_guide": "操作指南",
    "process_inquiry": "流程咨询",
    "anomaly_troubleshoot": "异常排查",
    "general": "其他",
}

STATUS_LABELS: dict[str, str] = {
    "success": "已解答",
    "no_match": "未命中",
    "error": "出错",
    "timeout": "超时",
}

# 详情里 prompt_text 的返回上限：诊断要看喂了什么，但不必整段回传
_PROMPT_PREVIEW_CHARS = 6000


# ── 数据源判定 ──────────────────────────────────────
def _use_mysql() -> bool:
    """读源是否为 MySQL（与 dashboard_data 同口径）。"""
    return (settings.QUESTION_SOURCE or "sqlite").strip().lower() == "mysql"


def _mysql_repo():
    """构造 MySQL 仓储（按需导入，未启用时不引入 pymysql 依赖）。"""
    from src.infrastructure.repositories.mysql_question_repo import (
        MySQLQuestionRepository,
    )

    return MySQLQuestionRepository()


def _cutoff_sqlite(days: int) -> str:
    """SQLite 时间下界（ISO 带 T，与写入格式一致，字典序即时间序）。"""
    return (datetime.now() - timedelta(days=days)).isoformat()


def _cutoff_mysql(days: int) -> str:
    """MySQL 时间下界（DATETIME 字符串）。"""
    return (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


# ── 概览 ────────────────────────────────────────────
def fetch_overview(days: int = 7) -> dict[str, Any]:
    """
    面板总览：KPI、趋势、分类、高频、未命中、反馈与环比。

    Args:
        days: 统计最近 N 天

    Returns:
        业务聚合 + 上一周期对比；数据不可用时 available=False
    """
    biz = fetch_business_data(days=days)
    out: dict[str, Any] = {
        "available": biz.get("available", False),
        "days": days,
        "summary": biz["summary"],
        "by_day": biz["by_day"],
        "categories": biz["categories"],
        "top_questions": biz["top_questions"],
        "unanswered": biz["unanswered"],
        "no_match_reason": biz["no_match_reason"],
        "feedback": biz["feedback"],
        "previous": _fetch_previous_period(days),
    }
    return out


def _fetch_previous_period(days: int) -> dict[str, Any]:
    """
    上一周期的关键指标，用于 KPI 环比。

    取 [2N, N) 天窗口的总量/成功率，页面据此显示涨跌。失败返回空。
    """
    empty = {"total": 0, "success_rate": 0.0, "no_match": 0, "available": False}
    try:
        if _use_mysql():
            repo = _mysql_repo()
            end = _cutoff_mysql(days)
            start = _cutoff_mysql(days * 2)
            rows = repo._query(
                f"SELECT COUNT(*) AS n FROM `{repo.table}` "
                "WHERE created_at >= %s AND created_at < %s AND is_synthetic = 0",
                (start, end),
            )
            total = rows[0]["n"] if rows else 0
            ok_rows = repo._query(
                f"SELECT COUNT(*) AS n FROM `{repo.table}` "
                "WHERE created_at >= %s AND created_at < %s AND is_synthetic = 0 "
                "AND status = 'success'",
                (start, end),
            )
            ok = ok_rows[0]["n"] if ok_rows else 0
        else:
            conn = _ro_connect(str(_resolve_db_path(settings.ANALYTICS_DB_PATH)))
            if conn is None:
                return empty
            try:
                start = _cutoff_sqlite(days * 2)
                end = _cutoff_sqlite(days)
                base = "created_at >= ? AND created_at < ? AND is_synthetic = 0"
                total = conn.execute(
                    f"SELECT COUNT(*) FROM question_records WHERE {base}",
                    (start, end),
                ).fetchone()[0]
                ok = conn.execute(
                    f"SELECT COUNT(*) FROM question_records WHERE {base} "
                    "AND status = 'success'",
                    (start, end),
                ).fetchone()[0]
                nm = conn.execute(
                    f"SELECT COUNT(*) FROM question_records WHERE {base} "
                    "AND status = 'no_match'",
                    (start, end),
                ).fetchone()[0]
            finally:
                conn.close()
            return {
                "total": total,
                "success_rate": round(ok / total, 3) if total else 0.0,
                "no_match": nm,
                "available": True,
            }
        return {
            "total": total,
            "success_rate": round(ok / total, 3) if total else 0.0,
            "no_match": 0,
            "available": True,
        }
    except Exception as e:
        logger.warning("环比数据读取失败 | error={}", str(e))
        return empty


# ── 问答明细 ────────────────────────────────────────
def fetch_questions(
    days: int = 7,
    status: str | None = None,
    reason: str | None = None,
    keyword: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    """
    分页查询问答明细（支持状态/分型/关键字筛选）。

    Args:
        days: 查询最近 N 天
        status: success / no_match / error / timeout；空表示全部
        reason: 未命中分型（仅 status=no_match 时有意义）
        keyword: 问题关键字（包含匹配）
        page: 页码，从 1 开始
        page_size: 每页条数（上限 100）

    Returns:
        {items, total, page, page_size, available}
    """
    page = max(1, int(page))
    page_size = min(100, max(1, int(page_size)))
    offset = (page - 1) * page_size

    empty = {"items": [], "total": 0, "page": page, "page_size": page_size,
             "available": False}
    try:
        if _use_mysql():
            return _questions_mysql(days, status, reason, keyword, page, page_size, offset)
        return _questions_sqlite(days, status, reason, keyword, page, page_size, offset)
    except Exception as e:
        logger.error("问答明细查询失败 | error={}", str(e))
        return empty


def _questions_sqlite(
    days: int, status: str | None, reason: str | None, keyword: str | None,
    page: int, page_size: int, offset: int,
) -> dict[str, Any]:
    """SQLite 明细查询（只读连接）。"""
    conn = _ro_connect(str(_resolve_db_path(settings.ANALYTICS_DB_PATH)))
    if conn is None:
        return {"items": [], "total": 0, "page": page, "page_size": page_size,
                "available": False}
    try:
        where = ["created_at >= ?", "is_synthetic = 0"]
        params: list[Any] = [_cutoff_sqlite(days)]
        if status:
            where.append("status = ?")
            params.append(status)
        if reason:
            where.append("COALESCE(no_match_reason,'unknown') = ?")
            params.append(reason)
        if keyword:
            where.append("question LIKE ?")
            params.append(f"%{keyword}%")
        clause = " AND ".join(where)

        total = conn.execute(
            f"SELECT COUNT(*) FROM question_records WHERE {clause}", params
        ).fetchone()[0]
        rows = conn.execute(
            "SELECT id, question, answer, status, category, confidence, sources, "
            "created_at, no_match_reason, feedback, feedback_reason, retrieval_trace "
            f"FROM question_records WHERE {clause} "
            "ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (*params, page_size, offset),
        ).fetchall()
        items = [
            _shape_row(
                record_id=r["id"],
                question=r["question"],
                answer=r["answer"],
                status=r["status"],
                category=r["category"],
                confidence=r["confidence"],
                sources=r["sources"],
                created_at=r["created_at"],
                reason=r["no_match_reason"],
                feedback=r["feedback"],
                feedback_reason=r["feedback_reason"],
                trace=r["retrieval_trace"],
            )
            for r in rows
        ]
        return {"items": items, "total": total, "page": page,
                "page_size": page_size, "available": True}
    finally:
        conn.close()


def _questions_mysql(
    days: int, status: str | None, reason: str | None, keyword: str | None,
    page: int, page_size: int, offset: int,
) -> dict[str, Any]:
    """MySQL 明细查询（qa_bot_record）。"""
    repo = _mysql_repo()
    where = ["created_at >= %s", "is_synthetic = 0"]
    params: list[Any] = [_cutoff_mysql(days)]
    if status:
        where.append("status = %s")
        params.append(status)
    if reason:
        where.append("COALESCE(no_match_reason,'unknown') = %s")
        params.append(reason)
    if keyword:
        where.append("question LIKE %s")
        params.append(f"%{keyword}%")
    clause = " AND ".join(where)

    total_rows = repo._query(
        f"SELECT COUNT(*) AS n FROM `{repo.table}` WHERE {clause}", tuple(params)
    )
    total = total_rows[0]["n"] if total_rows else 0
    rows = repo._query(
        "SELECT record_id, question, answer, status, category, confidence, sources, "
        f"created_at, no_match_reason, feedback, feedback_reason, retrieval_trace "
        f"FROM `{repo.table}` WHERE {clause} "
        "ORDER BY created_at DESC LIMIT %s OFFSET %s",
        (*params, page_size, offset),
    )
    items = [
        _shape_row(
            record_id=r["record_id"],
            question=r["question"],
            answer=r["answer"],
            status=r["status"],
            category=r["category"],
            confidence=r["confidence"],
            sources=r["sources"],
            created_at=str(r["created_at"]),
            reason=r["no_match_reason"],
            feedback=r["feedback"],
            feedback_reason=r["feedback_reason"],
            trace=r["retrieval_trace"],
        )
        for r in rows
    ]
    return {"items": items, "total": total, "page": page,
            "page_size": page_size, "available": True}


def _shape_row(
    *, record_id: str, question: str, answer: str, status: str, category: str,
    confidence: float, sources: Any, created_at: str, reason: str | None,
    feedback: str | None, feedback_reason: str | None, trace: Any,
) -> dict[str, Any]:
    """把一行记录整理成面板列表项（解析 JSON 字段，补中文标签）。"""
    src_list = _as_list(sources)
    return {
        "id": record_id,
        "question": question or "",
        "answer": (answer or "")[:400],
        "status": status or "",
        "status_label": STATUS_LABELS.get(status or "", status or ""),
        "category": category or "",
        "category_label": CATEGORY_LABELS.get(category or "", category or ""),
        "confidence": round(float(confidence or 0.0), 3),
        "sources": src_list[:8],
        "created_at": created_at,
        "no_match_reason": reason or "",
        "no_match_label": NO_MATCH_LABELS.get(reason or "unknown", reason or ""),
        "feedback": feedback or "",
        "feedback_reason": feedback_reason or "",
        "grounding_flagged": _grounding_count(trace),
    }


def _as_list(raw: Any) -> list[str]:
    """JSON 字符串/列表统一成字符串列表；容错解析失败。"""
    if isinstance(raw, list):
        return [str(x) for x in raw]
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return [str(x) for x in parsed] if isinstance(parsed, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


def _grounding_count(trace: Any) -> int:
    """取接地校验命中的条目数（trace 里 grounding_unsupported）。"""
    if isinstance(trace, str):
        try:
            trace = json.loads(trace)
        except (json.JSONDecodeError, TypeError):
            return 0
    if not isinstance(trace, dict):
        return 0
    items = trace.get("grounding_unsupported")
    return len(items) if isinstance(items, list) else 0


def fetch_question_detail(record_id: str) -> dict[str, Any] | None:
    """
    单条问答的完整诊断：答案、来源、检索各阶段候选、Prompt、接地命中。

    Args:
        record_id: 记录 ID

    Returns:
        详情 dict；不存在返回 None
    """
    try:
        if _use_mysql():
            repo = _mysql_repo()
            rows = repo._query(
                f"SELECT * FROM `{repo.table}` WHERE record_id = %s",
                (record_id,),
            )
        else:
            conn = _ro_connect(str(_resolve_db_path(settings.ANALYTICS_DB_PATH)))
            if conn is None:
                return None
            try:
                conn.row_factory = sqlite3.Row
                rows = [dict(r) for r in conn.execute(
                    "SELECT * FROM question_records WHERE id = ?", (record_id,)
                ).fetchall()]
            finally:
                conn.close()
    except Exception as e:
        logger.error("问答详情读取失败 | id={} | error={}", record_id, str(e))
        return None

    if not rows:
        return None
    r = rows[0]
    trace = r.get("retrieval_trace")
    if isinstance(trace, str):
        try:
            trace = json.loads(trace)
        except (json.JSONDecodeError, TypeError):
            trace = {}
    trace = trace if isinstance(trace, dict) else {}

    prompt = str(r.get("prompt_text") or "")
    # 兼容旧记录：历史行把 Prompt 塞在 retrieval_trace.prompt_text 里，
    # 新记录则用独立列。两处都查，保证老数据仍可排查。
    if not prompt:
        prompt = str(trace.get("prompt_text") or "")
    return {
        "id": r.get("id") or r.get("record_id"),
        "question": r.get("question") or "",
        "answer": r.get("answer") or "",
        "status": r.get("status") or "",
        "status_label": STATUS_LABELS.get(r.get("status") or "", r.get("status") or ""),
        "category_label": CATEGORY_LABELS.get(
            r.get("category") or "", r.get("category") or ""
        ),
        "confidence": float(r.get("confidence") or 0.0),
        "created_at": str(r.get("created_at") or ""),
        "no_match_reason": r.get("no_match_reason") or "",
        "no_match_label": NO_MATCH_LABELS.get(
            r.get("no_match_reason") or "unknown", r.get("no_match_reason") or ""
        ),
        "sources": _as_list(r.get("sources")),
        "feedback": r.get("feedback") or "",
        "feedback_reason": r.get("feedback_reason") or "",
        "trace": {
            "search_query": trace.get("search_query") or trace.get("query") or "",
            "dense": _top_candidates(trace.get("dense")),
            "sparse": _top_candidates(trace.get("sparse")),
            "rrf": [str(x) for x in (trace.get("rrf") or [])][:15],
            "rerank": _top_candidates(trace.get("rerank")),
            "prompt_cards": [str(x) for x in (trace.get("prompt_cards") or [])],
            "prompt_truncated": bool(trace.get("prompt_truncated")),
            "relevance_source": trace.get("relevance_source") or "",
            "reference_links": [
                {"name": str(link.get("name") or ""), "url": str(link.get("url") or "")}
                for link in (trace.get("reference_links") or [])
                if isinstance(link, dict)
            ],
            "grounding_unsupported": [
                str(x) for x in (trace.get("grounding_unsupported") or [])
            ],
            "prompt_preview": prompt[:_PROMPT_PREVIEW_CHARS],
            "prompt_total_chars": len(prompt),
        },
    }


def _top_candidates(raw: Any, limit: int = 10) -> list[dict[str, Any]]:
    """把 trace 里的 [[id, score], ...] 整理成 [{card_id, score}]。"""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw[:limit]:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            out.append({
                "card_id": str(item[0]),
                "score": round(float(item[1]), 4),
                "extra": round(float(item[2]), 4)
                if len(item) > 2 and isinstance(item[2], (int, float)) else None,
            })
        elif isinstance(item, str):
            out.append({"card_id": item, "score": 0.0, "extra": None})
    return out


# ── 补卡审核 ────────────────────────────────────────
_CARDS_DIR = Path(__file__).resolve().parents[2] / "data" / "cards"
# 卡池加载约 0.1~0.2s，审核页每条草稿都要查老卡与候选。
# 按目录复用实例，内部签名（数量+mtime）变更时会自行重载。
_LOOKUPS: dict[str, Any] = {}


def _card_lookup(cards_dir: str | Path):
    """取（并缓存）指定卡目录的 CardLookup 实例。"""
    from src.services.card_lookup import CardLookup

    key = str(Path(cards_dir).resolve())
    if key not in _LOOKUPS:
        _LOOKUPS[key] = CardLookup(cards_dir)
    return _LOOKUPS[key]


def _term_diff(target: dict, base: dict | None) -> tuple[list[str], list[str]]:
    """
    算出草稿里老卡还没有的问法（并入后实际新增的内容）。

    Args:
        target: 老卡（含 anchors/question_patterns）
        base: 草稿 YAML 解析结果

    Returns:
        (新增 anchors, 新增 question_patterns)
    """
    have = set(target.get("anchors") or []) | set(target.get("question_patterns") or [])
    anchors = [str(a) for a in ((base or {}).get("anchors") or []) if str(a).strip()]
    patterns = [str(p) for p in ((base or {}).get("question_patterns") or []) if str(p).strip()]
    return (
        [a for a in dict.fromkeys(anchors) if a not in have],
        [p for p in dict.fromkeys(patterns) if p not in have],
    )


def fetch_card_context(
    card_id: str, draft_id: str = "", cards_dir: str | Path | None = None,
) -> dict[str, Any]:
    """
    取单张卡的审核上下文（切换「并入目标卡」后前端据此局部刷新）。

    与 fetch_review_queue 里的 context 同结构，差别只在目标卡由调用方指定：
    · target：该卡标题/答案/正文/已有问法；
    · new_anchors / new_patterns：给出 draft_id 时，草稿相对该卡的新增问法；
    · similar：以草稿问题为准的候选列表（未给 draft_id 时为空）。

    Args:
        card_id: 目标卡 ID
        draft_id: 草稿 ID（可选，用于算问法差集与候选）
        cards_dir: 卡池根目录（缺省取项目 data/cards）

    Returns:
        {target, similar, new_anchors, new_patterns, warning}
    """
    from src.infrastructure.review_queue import ReviewQueue

    out: dict[str, Any] = {
        "target": None, "similar": [], "new_anchors": [], "new_patterns": [], "warning": "",
    }
    cid = (card_id or "").strip()
    if not cid:
        return out

    base: dict | None = None
    question = ""
    if draft_id:
        try:
            from src.services.review_actions import ReviewActions

            queue = ReviewQueue(settings.REVIEW_QUEUE_DB_PATH)
            draft = queue.get(draft_id)
            if draft:
                question = str(draft.get("question") or "")
                base = ReviewActions(queue).parse(draft)
        except Exception as e:
            logger.warning("读取草稿失败 | draft={} | error={}", draft_id, e)

    try:
        lookup = _card_lookup(cards_dir or _CARDS_DIR)
        target = lookup.get_by_id(cid)
        if target is None:
            out["warning"] = f"卡池中找不到 {cid}"
        else:
            out["target"] = target
            out["new_anchors"], out["new_patterns"] = _term_diff(target, base)
        if question:
            out["similar"] = lookup.find(question, top_k=3)
    except Exception as e:
        logger.warning("目标卡上下文读取失败 | card={} | error={}", cid, e)
    return out


def _review_card_context(
    draft: dict, base: dict | None, cards_dir: str | Path | None = None,
) -> dict[str, Any]:
    """
    给「建议并入老卡」的草稿补齐老卡现状与问法增量。

    审核人判 keep / replace 必须同时看到两边的答案，否则只能凭 card_id 猜。
    这里把老卡原文和「草稿新增的问法」一起给出：
    · target：老卡当前标题/答案/正文/已有问法；
    · new_anchors / new_patterns：草稿里老卡还没有的问法（并入后实际新增什么）；
    · similar：查重候选（含分数），用于页面上更换并入目标。

    Args:
        draft: 草稿行（含 mode/similar_card/question）
        base: 草稿 YAML 解析结果（可能为 None）
        cards_dir: 卡池根目录（缺省取项目 data/cards）

    Returns:
        {target, similar, new_anchors, new_patterns, warning}
    """
    out: dict[str, Any] = {
        "target": None, "similar": [], "new_anchors": [], "new_patterns": [], "warning": "",
    }
    if draft.get("mode") != "amend":
        return out
    target_id = str(draft.get("similar_card") or "").strip()
    if not target_id:
        return out
    try:
        lookup = _card_lookup(cards_dir or _CARDS_DIR)
        target = lookup.get_by_id(target_id)
        if target is None:
            out["warning"] = f"卡池中找不到老卡 {target_id}，通过时会落到 _amend 建议文件"
        else:
            out["target"] = target
            out["new_anchors"], out["new_patterns"] = _term_diff(target, base)
        # 查重候选：允许审核人把草稿改投另一张更合适的卡
        out["similar"] = lookup.find(str(draft.get("question") or ""), top_k=3)
    except Exception as e:
        logger.warning("老卡上下文读取失败 | draft={} | error={}",
                       draft.get("draft_id"), e)
    return out


def fetch_review_queue(limit: int = 50) -> dict[str, Any]:
    """
    读取补卡待审队列（统计 + 待审草稿 + 已处理最近记录）。

    草稿的 YAML 在这里就解析成表单初值，页面直接渲染中文表单，
    前端不需要懂 YAML。

    Args:
        limit: 待审草稿上限

    Returns:
        {stats, pending, recent, available}
    """
    from src.infrastructure.review_queue import ReviewQueue
    from src.services import card_form

    empty = {"stats": {"pending": 0, "approved": 0, "rejected": 0},
             "pending": [], "recent": [], "available": False}
    try:
        queue = ReviewQueue(settings.REVIEW_QUEUE_DB_PATH)
        stats = queue.stats()
        pending = queue.list_pending(limit=limit)
        recent = queue._query(
            "SELECT draft_id, question, status, reviewer, reviewed_at, mode "
            "FROM card_drafts WHERE status IN ('approved','rejected') "
            "ORDER BY reviewed_at DESC LIMIT 10", (),
        )
    except Exception as e:
        logger.error("审核队列读取失败 | error={}", str(e))
        return empty

    items = []
    for d in pending:
        item = {
            "draft_id": d["draft_id"],
            "question": d["question"],
            "count": int(d.get("count") or 1),
            "mode": d.get("mode") or "new",
            "mode_label": "改老卡" if d.get("mode") == "amend" else "补新卡",
            "similar_card": d.get("similar_card") or "",
            "created_at": d.get("created_at") or "",
        }
        # 草稿 YAML → 表单初值；解析失败给空表单，不让一条坏草稿拖垮列表
        base: dict | None = None
        try:
            from src.services.review_actions import ReviewActions

            base = ReviewActions(queue).parse(d)
            form = card_form.card_to_form(base)
            form["_question"] = base.get("_question") or d["question"]
            form["card_id"] = str(base.get("card_id") or "")
            item["form"] = form
        except Exception:
            item["form"] = {
                "kind": card_form.SIMPLE, "title": d["question"], "one_liner": "",
                "body": "", "question_patterns": "", "module": "", "source_ref": "",
                "owner": "", "expires_at": "", "card_id_hint": "", "_question": d["question"],
                "card_id": "",
            }
        # 老卡现状 + 问法增量（amend 才有；审核人据此判 keep / replace）
        item["context"] = _review_card_context(d, base)
        items.append(item)

    return {"stats": stats, "pending": items, "recent": recent, "available": True}


# ── 运行指标 ────────────────────────────────────────
_GROUP_ORDER = ["index", "retrieval", "qa", "rerank", "infra"]


def _series_key(name: str, labels: dict[str, str]) -> str:
    """序列唯一键：名 + 稳定序列化的标签串（无标签则裸名）。"""
    if not labels:
        return name
    return name + "{" + ",".join(f'{k}="{v}"' for k, v in sorted(labels.items())) + "}"


def fetch_metrics_snapshot() -> dict[str, Any]:
    """
    进程内指标快照（按 metric_defs 的中文释义分组）。

    直接读 src.shared.metrics，不再抓 /metrics；同进程必可达。

    Returns:
        {p95: {...}, groups: [{key,title,rows}], index: {...}, available}
    """
    from src.services.metric_defs import GROUPS, explain
    from src.shared.metrics import render_prometheus

    try:
        metrics = parse_prometheus_text(render_prometheus())
    except Exception as e:
        logger.error("指标快照读取失败 | error={}", str(e))
        return {"p95": {}, "groups": [], "index": {}, "available": False}

    counters: dict[str, float] = {}
    histograms: dict[str, dict] = {}
    gauges: dict[str, float] = {}
    for s in metrics:
        name = s["name"]
        # 直方图按「基础名 + 除 le 外的标签」归组：同名的 _sum/_count 正好
        # 用同一套标签，键自然对齐；不同 mode/provider 的桶也不会被混算。
        if name.endswith("_bucket"):
            base = name[: -len("_bucket")]
            group = _series_key(base, {k: v for k, v in s["labels"].items() if k != "le"})
            histograms.setdefault(group, {"buckets": []})["buckets"].append(
                {"le": s["labels"].get("le", ""), "count": s["value"]}
            )
        elif name.endswith("_sum") or name.endswith("_count"):
            base, kind = name.rsplit("_", 1)
            histograms.setdefault(_series_key(base, s["labels"]), {"buckets": []})[kind] = s["value"]
        else:
            key = _series_key(name, s["labels"])
            if name.endswith("_total"):
                counters[key] = s["value"]
            else:
                gauges[key] = s["value"]

    def _p95(base: str) -> float:
        """同名直方图可能有多条（如 rerank 按 mode 分），取观测数最多那条。"""
        cands = [(k, h) for k, h in histograms.items() if k == base or k.startswith(base + "{")]
        if not cands:
            return 0.0
        _, hist = max(cands, key=lambda kv: kv[1].get("count") or 0)
        return p95_from_histogram(hist)

    p95 = {
        "qa": _p95("sdt_qa_seconds"),
        "retrieval": _p95("sdt_retrieval_seconds"),
        "rerank": _p95("sdt_rerank_seconds"),
    }

    groups: list[dict[str, Any]] = []
    for group_key in _GROUP_ORDER:
        rows: list[dict[str, Any]] = []
        for raw_name, value in counters.items():
            meta = explain(raw_name)
            if not meta or meta["group"] != group_key:
                continue
            detail = "—"
            if "{" in raw_name:
                detail = raw_name[raw_name.index("{") + 1: raw_name.rindex("}")]
            rows.append({
                "metric": raw_name.split("{")[0],
                "label": meta["label"],
                "detail": detail or "—",
                "value": value,
                "desc": meta["desc"],
                "expect": meta["expect"],
            })
        for hname in ("sdt_qa_seconds", "sdt_retrieval_seconds", "sdt_rerank_seconds"):
            meta = explain(hname)
            if not meta or meta["group"] != group_key:
                continue
            val = _p95(hname)
            if val:
                rows.append({
                    "metric": hname, "label": meta["label"], "detail": "p95",
                    "value": round(val, 3), "desc": meta["desc"],
                    "expect": meta["expect"],
                })
        if rows:
            groups.append({"key": group_key, "title": GROUPS.get(group_key, group_key),
                           "rows": rows})

    # 索引健康单独抽出来给总览用（gauge 按 provider 带标签，取当前 embedding provider）
    def _gauge_by_provider(prefix: str) -> dict[str, float]:
        out: dict[str, float] = {}
        for k, v in gauges.items():
            if k.startswith(prefix):
                m = re.search(r'provider="([^"]*)"', k)
                if m:
                    out[m.group(1)] = v
        return out

    cur = (settings.EMBEDDING_PROVIDER or settings.LLM_PROVIDER).lower().strip()
    index = {
        "cards": int(_gauge_by_provider("sdt_index_cards").get(cur, 0)),
        "vectors": int(_gauge_by_provider("sdt_index_vectors").get(cur, 0)),
        "consistent": int(_gauge_by_provider("sdt_index_consistent").get(cur, 0)),
        "provider": cur,
    }

    return {"p95": p95, "groups": groups, "index": index, "available": True}


# ── 集合管理（给运维视图用）────────────────────────
def fetch_collections() -> dict[str, Any]:
    """列出 blue-green 集合及其活跃状态（复用 kb_admin 口径）。"""
    from src.services import kb_admin
    from src.rag.kb_pointer import read_pointer

    try:
        items = kb_admin.list_collections()
    except Exception as e:
        logger.error("集合列表读取失败 | error={}", str(e))
        return {"items": [], "pointer": {}, "available": False}
    return {"items": items, "pointer": read_pointer(), "available": True}


# 供页面过滤输入的长度上限，防止异常大 payload
MAX_KEYWORD_LEN = 100


def sanitize_keyword(keyword: str | None) -> str | None:
    """清理关键字：去空白、限长、剔除控制字符。"""
    if not keyword:
        return None
    cleaned = re.sub(r"[\x00-\x1f]", "", keyword).strip()
    return cleaned[:MAX_KEYWORD_LEN] or None


# ── 知识字段健康（#25）────────────────────────────
def fetch_field_health(cards_dir: str | Path | None = None) -> dict[str, Any]:
    """
    字段填充率与生效状态（面板「知识运营」页展示，只读）。

    Args:
        cards_dir: 卡片目录（缺省 data/cards）

    Returns:
        {fields: [...], orphans: [...], total, available}
    """
    from src.rag.card_loader import load_cards
    from src.services.card_validation import field_usage_report, orphan_cards

    root = Path(cards_dir or _CARDS_DIR)
    try:
        cards = load_cards(root)
    except Exception as e:
        logger.warning("字段健康读取失败 | error={}", str(e))
        return {"fields": [], "orphans": [], "total": 0, "available": False}
    # field_usage_report 要 (path, card) 形态；这里没有文件路径，用占位
    pairs = [(root / str(c.get("card_id", "")), c) for c in cards]
    return {
        "fields": field_usage_report(pairs),
        "orphans": orphan_cards(pairs)[:20],
        "total": len(cards),
        "available": True,
    }


# ── 反馈评测样本（#27）────────────────────────────
def fetch_eval_cases(limit: int = 50) -> dict[str, Any]:
    """
    反馈回流评测样本的统计与列表（只读）。

    Args:
        limit: 返回的最大样本条数

    Returns:
        {stats, cases, available}
    """
    from src.services.eval_cases import get_eval_store

    try:
        store = get_eval_store()
        return {
            "stats": store.stats(),
            "cases": store.list_cases(limit=limit),
            "available": True,
        }
    except Exception as e:
        logger.warning("评测样本读取失败 | error={}", str(e))
        return {"stats": {}, "cases": [], "available": False}

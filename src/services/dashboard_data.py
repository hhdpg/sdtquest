"""运营看板数据层（业务数据 + 运行指标）。

为什么单独一层：
    Streamlit 页面只负责渲染，取数逻辑放这里，才能脱离 streamlit 单测。

两类数据来源不同：
    · 业务数据：SQLite question_records。看板必须用**只读连接**，否则会与
      主服务抢写锁（SQLite 写锁是文件级）。这里直接开 `mode=ro` URI 连接，
      不经主服务的 DatabaseManager 单例，彻底隔离。
    · 运行指标：抓应用 `GET /metrics`（Prometheus 文本），解析成指标名→样本。

容错：
    数据库文件不存在、服务未启动、指标端点不可达，都返回空结果而非抛错——
    看板要能先打开、再显示「无数据」。
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import httpx
from loguru import logger

from src.config import settings

# Prometheus 文本行：metric_name{label="v",...} value
_METRIC_RE = re.compile(
    r'^(?P<name>[a-zA-Z_][a-zA-Z0-9_]*)(?:\{(?P<labels>[^}]*)\})?\s+(?P<value>[-+0-9.eE]+)$'
)

# 项目根目录（src/services/dashboard_data.py → 上两级）。
# 业务库与模型配置都是相对路径，Streamlit 的 cwd 不一定是项目根，
# 这里锚定到项目根，避免「从别处启动 → 读不到库」。
_PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _resolve_db_path(db_path: str) -> Path:
    """
    把配置里的（可能相对的）数据库路径解析为绝对路径。

    相对路径按**项目根**解析，而不是 cwd——看板可能从任意目录启动。

    Args:
        db_path: 配置中的数据库路径

    Returns:
        绝对路径
    """
    p = Path(db_path)
    return p if p.is_absolute() else (_PROJECT_ROOT / p).resolve()


def _ro_connect(db_path: str) -> sqlite3.Connection | None:
    """
    以只读模式打开 SQLite，不参与主服务的写锁竞争。

    Args:
        db_path: 数据库路径

    Returns:
        只读连接；文件不存在时返回 None
    """
    p = Path(db_path)
    if not p.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=3.0)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error as e:
        logger.warning("看板只读连接失败 | db={} | error={}", db_path, str(e))
        return None


def fetch_business_data(days: int = 7, db_path: str | None = None) -> dict[str, Any]:
    """
    读取业务数据（跟随 QUESTION_SOURCE 读源）。

    - QUESTION_SOURCE=mysql：经 MySQLQuestionRepository 读 qa_bot_record。
    - 其它（默认 sqlite）：只读连接 SQLite question_records，不抢主服务写锁。

    Args:
        days: 统计最近 N 天
        db_path: SQLite 路径（仅 sqlite 源使用），默认取配置

    Returns:
        {summary, by_day, categories, top_questions, unanswered, no_match_reason,
         feedback, available}
    """
    # MySQL 读源：走仓储聚合，失败自动回退 SQLite
    if (settings.QUESTION_SOURCE or "sqlite").strip().lower() == "mysql":
        try:
            from src.infrastructure.repositories.mysql_question_repo import (
                MySQLQuestionRepository,
            )

            repo = MySQLQuestionRepository()
            return repo.dashboard_stats(days=days)
        except Exception as e:
            logger.warning("看板 MySQL 读源失败，回退 SQLite | error={}", str(e))

    path = _resolve_db_path(db_path or settings.ANALYTICS_DB_PATH)
    empty = {
        "summary": {"total": 0, "success": 0, "success_rate": 0.0,
                    "no_match": 0, "error": 0, "satisfaction": 0.0, "feedback_count": 0},
        "by_day": [], "categories": {}, "top_questions": [],
        "unanswered": [], "no_match_reason": {}, "feedback": {},
        "available": False,
    }
    conn = _ro_connect(str(path))
    if conn is None:
        return empty

    try:
        cutoff = f"datetime('now', '-{int(days)} days')"
        base = f"created_at >= {cutoff} AND is_synthetic = 0"

        total = conn.execute(
            f"SELECT COUNT(*) FROM question_records WHERE {base}"
        ).fetchone()[0]
        status_rows = conn.execute(
            f"SELECT status, COUNT(*) n FROM question_records WHERE {base} GROUP BY status"
        ).fetchall()
        by_status = {r["status"]: r["n"] for r in status_rows}
        success = by_status.get("success", 0)
        no_match = by_status.get("no_match", 0)
        error = by_status.get("error", 0)

        cat_rows = conn.execute(
            f"SELECT COALESCE(category,'general') c, COUNT(*) n FROM question_records "
            f"WHERE {base} GROUP BY c ORDER BY n DESC"
        ).fetchall()

        day_rows = conn.execute(
            f"SELECT substr(created_at,1,10) d, COUNT(*) n FROM question_records "
            f"WHERE {base} GROUP BY d ORDER BY d"
        ).fetchall()

        top_rows = conn.execute(
            f"SELECT question, COUNT(*) n FROM question_records WHERE {base} "
            f"GROUP BY question ORDER BY n DESC LIMIT 10"
        ).fetchall()

        un_rows = conn.execute(
            f"SELECT question, status, created_at FROM question_records "
            f"WHERE {base} AND status = 'no_match' ORDER BY created_at DESC LIMIT 20"
        ).fetchall()

        nm_rows = conn.execute(
            f"SELECT COALESCE(no_match_reason,'unknown') r, COUNT(*) n FROM question_records "
            f"WHERE {base} AND status = 'no_match' GROUP BY r"
        ).fetchall()

        fb_rows = conn.execute(
            f"SELECT feedback, COUNT(*) n FROM question_records "
            f"WHERE {base} AND feedback IS NOT NULL GROUP BY feedback"
        ).fetchall()
        feedback = {r["feedback"]: r["n"] for r in fb_rows}
        with_fb = sum(feedback.values())
        satisfaction = feedback.get("resolved", 0) / with_fb if with_fb else 0.0

        return {
            "summary": {
                "total": total,
                "success": success,
                "success_rate": round(success / total, 3) if total else 0.0,
                "no_match": no_match,
                "error": error,
                "satisfaction": round(satisfaction, 3),
                "feedback_count": with_fb,
            },
            "by_day": [{"day": r["d"], "count": r["n"]} for r in day_rows],
            "categories": {r["c"]: r["n"] for r in cat_rows},
            "top_questions": [{"question": r["question"], "count": r["n"]}
                              for r in top_rows],
            "unanswered": [{"question": r["question"], "created_at": r["created_at"]}
                           for r in un_rows],
            "no_match_reason": {r["r"]: r["n"] for r in nm_rows},
            "feedback": feedback,
            "available": True,
        }
    except sqlite3.Error as e:
        logger.error("看板业务数据读取失败 | error={}", str(e))
        return empty
    finally:
        conn.close()


def _parse_labels(raw: str | None) -> dict[str, str]:
    """
    解析 {k="v",k2="v2",le=0.25} 标签串。

    注意 Prometheus 的 ``le`` 桶边界是**不带引号**的数值（``le=0.25``、
    ``le=+Inf``），只匹配带引号的 ``k="v"`` 会把 le 全丢，直方图分位数
    便恒为 0。故这里同时接受带引号与不带引号两种取值。
    """
    if not raw:
        return {}
    out: dict[str, str] = {}
    for m in re.finditer(r'(\w+)=("([^"]*)"|[^,]+)', raw):
        out[m.group(1)] = m.group(3) if m.group(3) is not None else m.group(2)
    return out


def parse_prometheus_text(text: str) -> list[dict[str, Any]]:
    """
    解析 Prometheus 文本格式为样本列表。

    Args:
        text: /metrics 返回的文本

    Returns:
        [{name, labels, value}, ...]；注释行与无法解析的行跳过
    """
    samples: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = _METRIC_RE.match(line)
        if not m:
            continue
        try:
            value = float(m.group("value"))
        except ValueError:
            continue
        samples.append({
            "name": m.group("name"),
            "labels": _parse_labels(m.group("labels")),
            "value": value,
        })
    return samples


async def fetch_metrics(metrics_url: str, timeout: float = 3.0) -> dict[str, Any]:
    """
    抓取并解析运行指标。

    Args:
        metrics_url: 应用 /metrics 地址，如 http://127.0.0.1:8000/metrics
        timeout: 超时秒数

    Returns:
        {available, samples, counters, histograms, raw_text}；不可达时 available=False
    """
    empty = {"available": False, "samples": [], "counters": {},
             "histograms": {}, "raw_text": ""}
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(metrics_url)
            resp.raise_for_status()
            text = resp.text
    except Exception as e:
        logger.warning("看板指标抓取失败 | url={} | error={}", metrics_url, str(e))
        return empty

    samples = parse_prometheus_text(text)
    counters: dict[str, float] = {}
    histograms: dict[str, dict] = {}
    for s in samples:
        name = s["name"]
        if name.endswith("_bucket"):
            base = name[: -len("_bucket")]
            le = s["labels"].get("le", "")
            histograms.setdefault(base, {"buckets": []})["buckets"].append(
                {"le": le, "count": s["value"]}
            )
        elif name.endswith("_sum") or name.endswith("_count"):
            base = name.rsplit("_", 1)[0]
            histograms.setdefault(base, {"buckets": []})[name.rsplit("_", 1)[1]] = s["value"]
        elif not s["labels"]:
            counters[name] = s["value"]
        else:
            key = name + "{" + ",".join(f'{k}="{v}"' for k, v in sorted(s["labels"].items())) + "}"
            counters[key] = s["value"]

    return {
        "available": True,
        "samples": samples,
        "counters": counters,
        "histograms": histograms,
        "raw_text": text,
    }


def p95_from_histogram(hist: dict) -> float:
    """
    由 Prometheus 直方图桶估算 p95（线性插值）。

    Args:
        hist: {"buckets":[{"le":"0.5","count":3}, ...], "count":n}

    Returns:
        p95 秒；数据不足返回 0
    """
    buckets = []
    for b in hist.get("buckets", []):
        le = b["le"]
        if le in ("+Inf", "inf"):
            continue
        try:
            buckets.append((float(le), float(b["count"])))
        except ValueError:
            continue
    total = hist.get("count") or (buckets[-1][1] if buckets else 0)
    if not total or not buckets:
        return 0.0
    target = total * 0.95
    buckets.sort()
    prev_le, prev_c = 0.0, 0.0
    for le, c in buckets:
        if c >= target:
            if c == prev_c:
                return le
            return prev_le + (le - prev_le) * (target - prev_c) / (c - prev_c)
        prev_le, prev_c = le, c
    return buckets[-1][0]


def json_default(obj: Any) -> Any:
    """Streamlit/JSON 序列化兜底。"""
    if isinstance(obj, Path):
        return str(obj)
    return json.JSONEncoder().default(obj)

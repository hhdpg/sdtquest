"""反馈 → 评测样本回流（问题清单 #27）。

为什么要有这一层
----------------
现状闭环停在「负反馈 → 审核队列 → 人工补卡 → 重建索引」：用户点「没解决」
之后，问题本身没有被沉淀成**回归样本**，以后改阈值/排序参数依然只能靠
手工维护的 28 条真实集，很容易「改好一个、改坏另一个」还无人发现。

本模块把一手反馈（以及它演化出的草稿）落成评测样本：
    · 用户点「没用」→ needs_gold：库里没有正确卡，等草稿通过时补 gold；
    · 用户点「已解决」→ 直接用 trace.prompt_cards[0] 当 gold（免费正样本）；
    · 草稿通过 → 用落地卡（新建卡 / 并入目标卡）回填对应样本的 gold；
    · 草稿被拒 → 该问题判为「不该有卡/不该答」，样本标记 excluded。

为什么和 ReviewQueue 共用一个 SQLite 文件
----------------------------------------
两者是同一生命周期的事件（反馈 → 草稿 → 审核），独立库要处理「跨库写不
一致」；同库同库文件让「通过即回填」在一个事务语义内完成，也便于备份。
但表独立：评测样本是评测数据，不参与审核统计。

设计边界
--------
· 本模块只记录样本，不参与线上答题决策；`excluded` 的样本永远不进评测。
· 不改 `eval_real.py` 的门禁口径：反馈样本默认仅单列报告（样本少、弱标签），
  需要时用 `--gate-feedback` 才计入发布门禁。
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

# 样本状态
STATUS_NEEDS_GOLD = "needs_gold"   # 待人工/草稿回填 gold 卡
STATUS_LABELED = "labeled"         # 有 gold，可参与评测
STATUS_EXCLUDED = "excluded"       # 明确不进评测（被拒草稿 / 无法判定）

# 反馈方向
LABEL_NEGATIVE = "negative"
LABEL_POSITIVE = "positive"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS feedback_eval_cases (
    case_id     TEXT PRIMARY KEY,
    record_id   TEXT NOT NULL UNIQUE,
    question    TEXT NOT NULL,
    answer      TEXT DEFAULT '',
    label       TEXT NOT NULL,
    gold_card   TEXT DEFAULT '',
    status      TEXT NOT NULL,
    reason      TEXT DEFAULT '',
    note        TEXT DEFAULT '',
    reviewer    TEXT DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_eval_status ON feedback_eval_cases(status);
CREATE INDEX IF NOT EXISTS idx_eval_record ON feedback_eval_cases(record_id);
"""


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class FeedbackEvalStore:
    """反馈评测样本存储（与审核队列同库文件，独立表）。

    Attributes:
        db_path: SQLite 文件路径（默认与 ReviewQueue 相同）
    """

    def __init__(self, db_path: str | Path = "data/review_queue.db"):
        """
        初始化并建表。

        Args:
            db_path: 库文件路径
        """
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_schema()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _ensure_schema(self) -> None:
        try:
            with self._conn() as conn:
                conn.executescript(_SCHEMA)
        except sqlite3.Error as e:
            logger.error("评测样本表初始化失败 | path={} | error={}", self.db_path, e)
            raise

    # ── 写 ──────────────────────────────────────────────
    def capture(
        self,
        record_id: str,
        question: str,
        answer: str = "",
        feedback: str = "useless",
        reason: str = "",
        prompt_cards: list[str] | None = None,
    ) -> dict[str, Any] | None:
        """
        记录一次用户反馈对应的评测样本（幂等，按 record_id 唯一）。

        规则：
        · 已 labeled / excluded 的样本不再被后续 capture 降级（避免偶发重复
          点击把已标注样本冲回待标注）；
        · 「已解决」且能从 trace 取到首卡时直接 labeled（免费正样本）；
        · 其余进 needs_gold，等草稿通过时由 `assign_gold` 补上。

        Args:
            record_id: 问答记录 ID
            question: 用户问题
            answer: 机器人当时的回答
            feedback: resolved / useless
            reason: 用户选择的没解决原因
            prompt_cards: 实际进 Prompt 的卡 ID 列表（正样本 gold 来源）

        Returns:
            当前样本行（dict）；record_id 为空或写库失败返回 None
        """
        rid = (record_id or "").strip()
        if not rid:
            return None
        label = LABEL_POSITIVE if feedback == "resolved" else LABEL_NEGATIVE
        gold = ""
        if label == LABEL_POSITIVE and prompt_cards:
            gold = str(prompt_cards[0])
        status = STATUS_LABELED if gold else STATUS_NEEDS_GOLD
        now = _now()

        try:
            with self._conn() as conn:
                existing = conn.execute(
                    "SELECT status, gold_card FROM feedback_eval_cases WHERE record_id=?",
                    (rid,),
                ).fetchone()
                if existing and existing["status"] in (STATUS_LABELED, STATUS_EXCLUDED):
                    # 已是终态：只补原因，不改 label/gold/status
                    conn.execute(
                        "UPDATE feedback_eval_cases SET reason=?, updated_at=? "
                        "WHERE record_id=?",
                        (reason or "", now, rid),
                    )
                elif existing:
                    # needs_gold → 允许转 labeled（本次拿到 gold）或就地更新
                    conn.execute(
                        "UPDATE feedback_eval_cases SET question=?, answer=?, label=?, "
                        "gold_card=?, status=?, reason=?, updated_at=? WHERE record_id=?",
                        (
                            question, answer, label, gold,
                            STATUS_LABELED if gold else STATUS_NEEDS_GOLD,
                            reason or "", now, rid,
                        ),
                    )
                else:
                    conn.execute(
                        "INSERT INTO feedback_eval_cases "
                        "(case_id, record_id, question, answer, label, gold_card, status, "
                        " reason, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            f"fec-{uuid.uuid4().hex[:12]}", rid, question, answer,
                            label, gold, status, reason or "", now, now,
                        ),
                    )
        except sqlite3.Error as e:
            logger.error("评测样本写入失败 | record={} | error={}", rid[:8], e)
            return None
        return self.get_by_record(rid)

    def assign_gold(
        self, record_id: str, card_id: str, reviewer: str = "", note: str = "",
    ) -> bool:
        """
        给一条样本回填 gold 卡（草稿通过 / 人工标注）。

        已 excluded 的样本保持不变（除明确重新纳入，避免静默复活）。

        Args:
            record_id: 问答记录 ID
            card_id: 正确答案卡 ID
            reviewer: 标注人（可空）
            note: 备注（可空）

        Returns:
            True 表示已更新
        """
        rid = (record_id or "").strip()
        cid = (card_id or "").strip()
        if not rid or not cid:
            return False
        try:
            with self._conn() as conn:
                n = conn.execute(
                    "UPDATE feedback_eval_cases SET gold_card=?, status=?, reviewer=?, "
                    "note=?, updated_at=? WHERE record_id=? AND status!=?",
                    (cid, STATUS_LABELED, reviewer or "", note or "", _now(), rid,
                     STATUS_EXCLUDED),
                ).rowcount
            return n > 0
        except sqlite3.Error as e:
            logger.error("评测样本回填 gold 失败 | record={} | error={}", rid[:8], e)
            return False

    def exclude(self, record_id: str, reason: str = "", reviewer: str = "") -> bool:
        """
        把一条样本排除出评测集（被拒草稿 / 无法判定）。

        Args:
            record_id: 问答记录 ID
            reason: 排除原因
            reviewer: 操作人（可空）

        Returns:
            True 表示已更新
        """
        rid = (record_id or "").strip()
        if not rid:
            return False
        try:
            with self._conn() as conn:
                n = conn.execute(
                    "UPDATE feedback_eval_cases SET status=?, reason=?, reviewer=?, "
                    "updated_at=? WHERE record_id=?",
                    (STATUS_EXCLUDED, reason or "", reviewer or "", _now(), rid),
                ).rowcount
            return n > 0
        except sqlite3.Error as e:
            logger.error("评测样本排除失败 | record={} | error={}", rid[:8], e)
            return False

    # ── 读 ──────────────────────────────────────────────
    def get_by_record(self, record_id: str) -> dict[str, Any] | None:
        rows = self._query(
            "SELECT * FROM feedback_eval_cases WHERE record_id=?", (record_id,),
        )
        return rows[0] if rows else None

    def list_cases(self, status: str = "", limit: int = 100) -> list[dict[str, Any]]:
        """
        列出样本（可按状态过滤，按更新时间倒序）。

        Args:
            status: needs_gold / labeled / excluded；空表示全部
            limit: 上限

        Returns:
            样本 dict 列表
        """
        if status:
            return self._query(
                "SELECT * FROM feedback_eval_cases WHERE status=? "
                "ORDER BY updated_at DESC LIMIT ?", (status, limit),
            )
        return self._query(
            "SELECT * FROM feedback_eval_cases ORDER BY updated_at DESC LIMIT ?", (limit,),
        )

    def stats(self) -> dict[str, int]:
        """
        各状态样本数。

        Returns:
            {"needs_gold": n, "labeled": n, "excluded": n, "total": n}
        """
        out = {STATUS_NEEDS_GOLD: 0, STATUS_LABELED: 0, STATUS_EXCLUDED: 0}
        for r in self._query(
            "SELECT status, COUNT(*) AS n FROM feedback_eval_cases GROUP BY status", (),
        ):
            out[r["status"]] = r["n"]
        out["total"] = sum(out.values())
        return out

    def load_labeled(self) -> list[dict[str, str]]:
        """
        取可直接进评测的样本（labeled 且有 gold 卡）。

        Returns:
            [{question, gold_card, label}]，供 eval_real 合并
        """
        rows = self._query(
            "SELECT question, gold_card, label FROM feedback_eval_cases "
            "WHERE status=? AND gold_card!='' ORDER BY created_at",
            (STATUS_LABELED,),
        )
        return [
            {
                "question": str(r["question"] or ""),
                "gold_card": str(r["gold_card"] or ""),
                "label": str(r["label"] or ""),
            }
            for r in rows
            if str(r["question"] or "").strip()
        ]

    def _query(self, sql: str, params: tuple) -> list[dict[str, Any]]:
        try:
            with self._conn() as conn:
                rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.Error as e:
            logger.error("评测样本查询失败 | sql={} | error={}", sql[:60], e)
            return []


def get_eval_store(db_path: str | Path | None = None) -> FeedbackEvalStore:
    """
    取评测样本存储（缺省用 settings 里的审核队列库路径）。

    Args:
        db_path: 显式库路径（测试用）

    Returns:
        FeedbackEvalStore
    """
    if db_path is None:
        from src.config import settings

        db_path = settings.REVIEW_QUEUE_DB_PATH
    return FeedbackEvalStore(db_path)

"""补卡草稿审核队列（独立 SQLite）。

为什么不复用 question_records：
    question_records 是只读的分析库（看板用 mode=ro 连它，避免抢写锁）。
    审核队列要高频率写入、还要存可变的大字段（YAML 正文），混进去会污染
    指标、也与「只读分析库」的定位冲突。故单独一个库文件。

表 card_drafts 的生命周期：
    pending → （看板编辑）→ approved / rejected
    · approved：草稿已写进 data/cards，等待重建索引
    · rejected：填了原因，按 fingerprint 记住，夜跑不再重复生成同一问题

fingerprint 的作用：
    同一簇问题每天都会被洞察到。用 question 的稳定指纹去重，避免审核
    队列被同一个未解决问题每天刷屏。
"""

import hashlib
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

# 草稿状态
STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
# 已处理（终态）：夜跑遇到这些指纹不再重复生成
_HANDLED = (STATUS_APPROVED, STATUS_REJECTED)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS card_drafts (
    draft_id      TEXT PRIMARY KEY,
    question      TEXT NOT NULL,
    count         INTEGER DEFAULT 1,
    mode          TEXT DEFAULT 'new',
    similar_card  TEXT DEFAULT '',
    yaml_content  TEXT NOT NULL,
    status        TEXT DEFAULT 'pending',
    reviewer      TEXT DEFAULT '',
    reviewed_at   TEXT DEFAULT '',
    reject_reason TEXT DEFAULT '',
    fingerprint   TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    origin        TEXT DEFAULT 'gap',
    record_id     TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_drafts_status ON card_drafts(status);
CREATE INDEX IF NOT EXISTS idx_drafts_fp ON card_drafts(fingerprint);
"""

# 后加的列：建表时已有就跳过（SQLite 不支持 ADD COLUMN IF NOT EXISTS）。
# origin：草稿来源 gap（未命中夜跑）/ feedback（用户点没用）/ import（文档导入）；
# record_id：触发它的问答记录 ID，草稿通过时据此回填评测样本的 gold 卡。
_EXTRA_COLUMNS = (
    ("origin", "TEXT DEFAULT 'gap'"),
    ("record_id", "TEXT DEFAULT ''"),
)



def fingerprint(question: str) -> str:
    """
    对问题生成稳定指纹（用于去重）。

    归一化：去空白、去尾部问号，避免「怎么下单？」与「怎么下单」被当成两条。

    Args:
        question: 用户问题

    Returns:
        16 位 sha256 前缀
    """
    norm = (question or "").strip().rstrip("？?。.").replace(" ", "")
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


class ReviewQueue:
    """补卡草稿审核队列。

    Attributes:
        db_path: SQLite 文件路径
    """

    def __init__(self, db_path: str | Path = "data/review_queue.db"):
        """
        初始化审核队列并建表。

        Args:
            db_path: 队列库文件路径（默认独立于分析库）
        """
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_schema()

    def _conn(self) -> sqlite3.Connection:
        """开一个短连接（每次操作即开即关，避免长事务占锁）。"""
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        # 面板（API 线程）与夜跑/反馈回调会同时写，WAL 下读写互不阻塞。
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _ensure_schema(self) -> None:
        """建表 + 幂等补列（幂等）。"""
        try:
            with self._conn() as conn:
                conn.executescript(_SCHEMA)
                cols = {r[1] for r in conn.execute("PRAGMA table_info(card_drafts)")}
                for name, ddl in _EXTRA_COLUMNS:
                    if name not in cols:
                        conn.execute(f"ALTER TABLE card_drafts ADD COLUMN {name} {ddl}")
                        logger.info("审核队列表已补列 | column={}", name)
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_drafts_origin ON card_drafts(origin)"
                )
        except sqlite3.Error as e:
            logger.error("审核队列表初始化失败 | path={} | error={}", self.db_path, e)
            raise

    # ── 写 ──────────────────────────────────────────────
    def add(
        self,
        draft_id: str,
        question: str,
        yaml_content: str,
        count: int = 1,
        mode: str = "new",
        similar_card: str = "",
        origin: str = "gap",
        record_id: str = "",
        fp_seed: str = "",
    ) -> bool:
        """
        新增一条待审草稿。

        指纹已存在（无论 pending 还是已处理）时不再插入，避免夜跑重复生成。

        Args:
            draft_id: 草稿唯一 ID
            question: 触发该草稿的问题
            yaml_content: 骨架 YAML 正文
            count: 该问题近期被问次数
            mode: new（补新卡）/ amend（改老卡）
            similar_card: 相似卡 card_id（可为空）
            origin: 来源 gap / feedback / import
            record_id: 触发它的问答记录 ID（草稿通过时回填评测 gold）
            fp_seed: 指纹种子（导入用「文件+节路径」，避免不同手册同名章节撞车）

        Returns:
            True 表示已插入；False 表示指纹重复已跳过
        """
        fp = fingerprint(fp_seed or question)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            with self._conn() as conn:
                cur = conn.execute(
                    "SELECT 1 FROM card_drafts WHERE fingerprint = ? LIMIT 1", (fp,),
                )
                if cur.fetchone():
                    return False
                conn.execute(
                    "INSERT INTO card_drafts "
                    "(draft_id, question, count, mode, similar_card, yaml_content, "
                    " status, fingerprint, created_at, origin, record_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        draft_id, question, count, mode, similar_card,
                        yaml_content, STATUS_PENDING, fp, now, origin, record_id,
                    ),
                )
            return True
        except sqlite3.Error as e:
            logger.error("草稿入库失败 | draft={} | error={}", draft_id, e)
            return False

    def set_status(
        self,
        draft_id: str,
        status: str,
        reviewer: str = "",
        reject_reason: str = "",
    ) -> bool:
        """
        更新草稿状态（通过 / 拒绝）。

        Args:
            draft_id: 草稿 ID
            status: approved / rejected
            reviewer: 审核人标识
            reject_reason: 拒绝原因（status=rejected 时填）

        Returns:
            True 表示已更新
        """
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            with self._conn() as conn:
                n = conn.execute(
                    "UPDATE card_drafts SET status=?, reviewer=?, reviewed_at=?, "
                    "reject_reason=? WHERE draft_id=?",
                    (status, reviewer, now, reject_reason, draft_id),
                ).rowcount
            return n > 0
        except sqlite3.Error as e:
            logger.error("草稿状态更新失败 | draft={} | error={}", draft_id, e)
            return False

    def update_yaml(self, draft_id: str, yaml_content: str) -> bool:
        """
        保存看板上的编辑（仅 pending 草稿可改）。

        Args:
            draft_id: 草稿 ID
            yaml_content: 编辑后的 YAML

        Returns:
            True 表示已更新
        """
        try:
            with self._conn() as conn:
                n = conn.execute(
                    "UPDATE card_drafts SET yaml_content=? WHERE draft_id=? AND status=?",
                    (yaml_content, draft_id, STATUS_PENDING),
                ).rowcount
            return n > 0
        except sqlite3.Error as e:
            logger.error("草稿编辑保存失败 | draft={} | error={}", draft_id, e)
            return False

    def merge_terms(
        self, draft_id: str, extra_anchors: list[str], extra_count: int = 1,
    ) -> bool:
        """
        把新问法并进一条已存在的待审草稿（相似问题合并，不新建草稿）。

        只累加问法与频次，不改草稿正文（正文本就还是骨架）。同时把新问法
        补进 yaml_content 的 anchors，保证看板预填时能看到全部问法。

        Args:
            draft_id: 目标草稿 ID
            extra_anchors: 要并入的问法
            extra_count: 该问题新增的被问次数

        Returns:
            True 表示已合并
        """
        row = self.get(draft_id)
        if row is None or row["status"] != STATUS_PENDING:
            return False
        try:
            import yaml

            # 合并 yaml 里的 anchors（去重）
            text = "\n".join(
                line for line in (row.get("yaml_content") or "").splitlines()
                if not line.lstrip().startswith("#")
            )
            data = yaml.safe_load(text) or {}
            anchors = list(data.get("anchors") or [])
            for a in extra_anchors:
                a = str(a).strip()
                if a and a not in anchors:
                    anchors.append(a)
            data["anchors"] = anchors
            new_yaml = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)

            with self._conn() as conn:
                conn.execute(
                    "UPDATE card_drafts SET yaml_content=?, count=count+? "
                    "WHERE draft_id=? AND status=?",
                    (new_yaml, int(extra_count), draft_id, STATUS_PENDING),
                )
            return True
        except Exception as e:
            logger.warning("草稿合并失败 | draft={} | error={}", draft_id, e)
            return False

    def set_mode(self, draft_id: str, mode: str, similar_card: str = "") -> bool:
        """
        设置草稿的处理方式（new 新建 / amend 并入某张老卡）。

        看板查重后据此把草稿定向到「并入老卡」，再走 approve。

        Args:
            draft_id: 草稿 ID
            mode: new / amend
            similar_card: amend 时并入的目标卡 card_id

        Returns:
            True 表示已更新
        """
        try:
            with self._conn() as conn:
                n = conn.execute(
                    "UPDATE card_drafts SET mode=?, similar_card=? "
                    "WHERE draft_id=? AND status=?",
                    (mode, similar_card, draft_id, STATUS_PENDING),
                ).rowcount
            return n > 0
        except sqlite3.Error as e:
            logger.error("草稿处理方式设置失败 | draft={} | error={}", draft_id, e)
            return False

    # ── 读 ──────────────────────────────────────────────
    def list_pending(self, limit: int = 100) -> list[dict[str, Any]]:
        """
        列出待审草稿（按被问次数降序，先审高频）。

        Args:
            limit: 最大条数

        Returns:
            草稿 dict 列表
        """
        return self._query(
            "SELECT * FROM card_drafts WHERE status=? "
            "ORDER BY count DESC, created_at DESC LIMIT ?",
            (STATUS_PENDING, limit),
        )

    def get(self, draft_id: str) -> dict[str, Any] | None:
        """
        按 ID 取草稿。

        Args:
            draft_id: 草稿 ID

        Returns:
            草稿 dict 或 None
        """
        rows = self._query("SELECT * FROM card_drafts WHERE draft_id=?", (draft_id,))
        return rows[0] if rows else None

    def is_handled(self, question: str) -> bool:
        """
        该问题是否已有终态草稿（通过/拒绝），夜跑据此跳过重复生成。

        Args:
            question: 问题原文

        Returns:
            True 表示已处理过
        """
        fp = fingerprint(question)
        rows = self._query(
            "SELECT 1 FROM card_drafts WHERE fingerprint=? AND status IN (?, ?) LIMIT 1",
            (fp, *_HANDLED),
        )
        return bool(rows)

    def stats(self) -> dict[str, int]:
        """
        各状态草稿数量。

        Returns:
            {"pending": n, "approved": n, "rejected": n}
        """
        rows = self._query(
            "SELECT status, COUNT(*) AS n FROM card_drafts GROUP BY status", (),
        )
        out = {STATUS_PENDING: 0, STATUS_APPROVED: 0, STATUS_REJECTED: 0}
        for r in rows:
            out[r["status"]] = r["n"]
        return out

    def _query(self, sql: str, params: tuple) -> list[dict[str, Any]]:
        """执行只读查询，返回 dict 列表；出错返回空列表。"""
        try:
            with self._conn() as conn:
                rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.Error as e:
            logger.error("草稿查询失败 | sql={} | error={}", sql[:60], e)
            return []

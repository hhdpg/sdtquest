"""问答审核库写入（MySQL + 本地补推队列）。

**为什么用 MySQL**：审核数据是「多服务写、后端审核页读」的共享数据，必须
存中心库。SQLite 是单机文件，多副本/容器化后各写各的、审核页读不到。

**可靠性设计**（关键）：
- MySQL 是审核数据的**唯一真相源**，审核页只读它。
- 写 MySQL 失败（网络抖动/短暂不可用）时，把记录塞进本地 outbox
  （轻量 SQLite 缓冲），后台定时补推；补推成功即删除。
- outbox 只是「尚未送达的快递」，**不是第二真相源**——绝不让审核页去读它。

写入全部短超时，任何异常只记日志，绝不阻断问答主链路。

两种写操作：
- op="record"    ：问答落库，按 record_id 整行 INSERT ... ON DUPLICATE KEY UPDATE
- op="feedback"  ：反馈回填，按 record_id 定向 UPDATE（不覆盖问答列）
"""

import json
import queue
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from loguru import logger

from src.config import settings


_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS `{table}` (
    `id`               BIGINT AUTO_INCREMENT PRIMARY KEY,
    `record_id`        VARCHAR(64)  NOT NULL COMMENT '问答记录业务ID(uuid)',
    `question`         TEXT         NOT NULL COMMENT '用户问题',
    `answer`           TEXT                  COMMENT '最终回答',
    `status`           VARCHAR(32)           COMMENT 'success/no_match/error',
    `category`         VARCHAR(32)           COMMENT '问题分类',
    `confidence`       DOUBLE                COMMENT '检索确认强度',
    `sources`          TEXT                  COMMENT '命中卡ID列表(JSON)',
    `prompt_cards`     TEXT                  COMMENT '实际进Prompt的卡ID(JSON)',
    `prompt_text`      MEDIUMTEXT            COMMENT '发给LLM的完整Prompt',
    `feedback`         VARCHAR(16)           COMMENT 'resolved/useless',
    `feedback_reason`  VARCHAR(128)          COMMENT '没解决原因',
    `no_match_reason`  VARCHAR(32)           COMMENT '未命中分型 refusal/gap/low_relevance',
    `retrieval_trace`  MEDIUMTEXT            COMMENT '分阶段检索 trace(JSON)',
    `user_id`          VARCHAR(128)          COMMENT '发送人',
    `conversation_id`  VARCHAR(128)          COMMENT '会话/群ID',
    `is_synthetic`     TINYINT DEFAULT 0     COMMENT '是否合成/测试数据',
    `feedback_at`      DATETIME              COMMENT '反馈时间',
    `created_at`       DATETIME     NOT NULL COMMENT '问答时间',
    UNIQUE KEY `uk_record_id` (`record_id`),
    KEY `idx_created_at` (`created_at`),
    KEY `idx_feedback` (`feedback`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

# 问答整行字段
_QA_COLS = (
    "record_id", "question", "answer", "status", "category", "confidence",
    "sources", "prompt_cards", "prompt_text", "no_match_reason", "retrieval_trace",
    "user_id", "conversation_id", "is_synthetic", "created_at",
)
# 反馈回填字段
_FB_COLS = ("feedback", "feedback_reason", "feedback_at")


def _conn():
    """建立 MySQL 连接（每次新建，短生命周期，避免连接池跨线程问题）。"""
    import pymysql

    return pymysql.connect(
        host=settings.MYSQL_HOST,
        port=settings.MYSQL_PORT,
        user=settings.MYSQL_USER,
        password=settings.MYSQL_PASSWORD,
        database=settings.MYSQL_DATABASE,
        charset="utf8mb4",
        connect_timeout=settings.MYSQL_CONNECT_TIMEOUT,
        read_timeout=settings.MYSQL_CONNECT_TIMEOUT,
        write_timeout=settings.MYSQL_CONNECT_TIMEOUT,
        autocommit=True,
    )


class Outbox:
    """本地补推队列（轻量 SQLite 缓冲，仅暂存未送达 MySQL 的记录）。"""

    def __init__(self, path: str):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._conn() as c:
            c.execute(
                "CREATE TABLE IF NOT EXISTS outbox "
                "(id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL, "
                "created_at REAL NOT NULL)"
            )

    def _conn(self):
        return sqlite3.connect(self.path, check_same_thread=False)

    def add(self, payload: dict[str, Any]) -> None:
        """暂存一条待补推记录。"""
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO outbox (payload, created_at) VALUES (?, ?)",
                (json.dumps(payload, ensure_ascii=False), time.time()),
            )

    def pending(self, limit: int = 100) -> list[tuple[int, dict]]:
        """取待补推记录。"""
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT id, payload FROM outbox ORDER BY id LIMIT ?", (limit,)
            ).fetchall()
        return [(rid, json.loads(p)) for rid, p in rows]

    def remove(self, ids: list[int]) -> None:
        """删除已补推成功的记录。"""
        if not ids:
            return
        with self._lock, self._conn() as c:
            c.executemany("DELETE FROM outbox WHERE id = ?", [(i,) for i in ids])

    def count(self) -> int:
        with self._lock, self._conn() as c:
            return c.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]


class MySQLRecordStore:
    """问答审核数据写入器（MySQL 唯一真相 + 本地补推）。

    写入走**后台单线程 + 有界队列**：调用方只入队立即返回，真正的
    MySQL 建连/写入在独立线程执行。原因：pymysql 是阻塞的，且本机到
    SIT 库建连要 ~5s，若在事件循环里同步建连会卡死整个机器人。
    写失败的记录由 worker 放进 outbox，定时任务补推。
    """

    def __init__(self):
        self.table = settings.MYSQL_RECORD_TABLE
        self._outbox: Outbox | None = None
        self._queue: "queue.Queue[dict[str, Any]] | None" = None
        self._worker: threading.Thread | None = None
        self._worker_lock = threading.Lock()
        if self.enabled:
            self._outbox = Outbox(settings.MYSQL_OUTBOX_PATH)
            self._start_worker()
            self._ensure_table()

    @property
    def enabled(self) -> bool:
        """
        是否启用审核写入。

        动态读 settings（而非构造时定死）：测试用 monkeypatch 关闭后，
        已存在的全局单例也会立即失效，避免测试写真实库。
        """
        return bool(
            settings.MYSQL_ENABLED
            and settings.MYSQL_HOST
            and settings.MYSQL_DATABASE
        )

    def _start_worker(self) -> None:
        """启动后台写入线程（幂等）。"""
        with self._worker_lock:
            if self._worker is not None and self._worker.is_alive():
                return
            self._queue = queue.Queue(maxsize=2000)
            self._worker = threading.Thread(
                target=self._worker_loop, name="qa-audit-writer", daemon=True
            )
            self._worker.start()

    def _worker_loop(self) -> None:
        """后台线程：串行消费写入队列。"""
        conn = None
        while True:
            payload = self._queue.get()
            try:
                conn = self._write_with_conn(payload, conn)
            except Exception as e:
                # 连 _conn() 都失败（库不可达）→ 进 outbox，绝不丢
                logger.debug("审核写入线程异常 | error={}", str(e))
                conn = None
                try:
                    self._outbox.add(payload)
                except Exception:
                    logger.warning("outbox 写入也失败，丢弃审核记录 | op={}",
                                   payload.get("op"))
            finally:
                self._queue.task_done()

    def _write_with_conn(self, payload: dict[str, Any], conn):
        """用复用连接写入；连接失效则重建一次。返回可复用的连接。"""
        if conn is None or not self._conn_alive(conn):
            conn = _conn()
        if self._try_write(payload, conn):
            return conn
        # 一次重试（可能是连接被服务端断开）
        try:
            conn.close()
        except Exception:
            pass
        conn = _conn()
        if not self._try_write(payload, conn):
            self._outbox.add(payload)
            logger.warning(
                "MySQL 写入失败，已进补推队列 | op={} | pending={}",
                payload.get("op"), self._outbox.count(),
            )
        return conn

    @staticmethod
    def _conn_alive(conn) -> bool:
        """轻量探活（ping 不重建）。"""
        try:
            conn.ping(reconnect=False)
            return True
        except Exception:
            return False

    def _ensure_table(self) -> None:
        try:
            c = _conn()
            with c.cursor() as cur:
                cur.execute(_TABLE_DDL.format(table=self.table))
                # 老表补列：CREATE IF NOT EXISTS 不会给已存在的表加新列，
                # 这里按 information_schema 判断后 ALTER，幂等。
                cur.execute(
                    "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s",
                    (self.table,),
                )
                existing = {r[0] for r in cur.fetchall()}
                add_cols = {
                    "no_match_reason": "ADD COLUMN `no_match_reason` VARCHAR(32)",
                    "retrieval_trace": "ADD COLUMN `retrieval_trace` MEDIUMTEXT",
                }
                for col, ddl in add_cols.items():
                    if col not in existing:
                        cur.execute(f"ALTER TABLE `{self.table}` {ddl}")
                        logger.info("审核表补列 | table={} | column={}", self.table, col)
            c.close()
            logger.info("问答审核表已就绪 | table={}", self.table)
        except Exception as e:
            logger.warning("问答审核表初始化失败（写入时再补推） | error={}", str(e))

    # ── 对外写入（只入队，立即返回）────────────────────
    def save_question(self, payload: dict[str, Any]) -> None:
        """写一条问答记录（按 record_id 幂等 upsert）。异步入队，失败进补推。"""
        self._submit({"op": "record", "data": payload})

    def save_feedback(self, record_id: str, feedback: str,
                      reason: str = "", feedback_at: str = "") -> None:
        """回填反馈（定向 UPDATE，不动问答列）。异步入队，失败进补推。"""
        self._submit({"op": "feedback", "data": {
            "record_id": record_id,
            "feedback": feedback,
            "feedback_reason": reason or None,
            "feedback_at": feedback_at or None,
        }})

    def _submit(self, payload: dict[str, Any]) -> None:
        if not self.enabled:
            return
        # 延迟初始化（测试场景构造后才开启，或进程重启）
        if self._queue is None or self._outbox is None:
            self._outbox = Outbox(settings.MYSQL_OUTBOX_PATH)
            self._start_worker()
        try:
            self._queue.put_nowait(payload)
        except queue.Full:
            # 队列满（MySQL 长时间不可用）：直接落 outbox，不阻塞调用方
            self._outbox.add(payload)
            logger.warning("审核写入队列满，直接进补推 | op={}", payload.get("op"))

    def drain(self, timeout: float = 10.0) -> bool:
        """等待当前队列中的写入全部处理完（测试/关闭时用）。"""
        if self._queue is None:
            return True
        start = time.time()
        while time.time() - start < timeout:
            if self._queue.empty():
                return True
            time.sleep(0.02)
        return self._queue.empty()

    # ── 实际写入（复用传入连接）──────────────────────
    def _try_write(self, payload: dict[str, Any], conn) -> bool:
        """按 op 分派写入，成功返回 True。"""
        op = payload.get("op")
        data = payload.get("data") or {}
        try:
            if op == "record":
                return self._insert_record(data, conn)
            if op == "feedback":
                return self._update_feedback(data, conn)
            logger.warning("未知审核写操作 | op={}", op)
            return True  # 无法处理视为已处理，避免死循环补推
        except Exception as e:
            logger.debug("MySQL 写入异常 | op={} | error={}", op, str(e))
            return False

    def _insert_record(self, d: dict[str, Any], conn) -> bool:
        values = [d.get(c) for c in _QA_COLS]
        placeholders = ", ".join(["%s"] * len(_QA_COLS))
        col_sql = ", ".join(f"`{c}`" for c in _QA_COLS)
        # 重复时只更新问答列（不动 feedback，避免覆盖已回填的反馈）
        update_sql = ", ".join(
            f"`{c}`=VALUES(`{c}`)" for c in _QA_COLS if c != "record_id"
        )
        sql = (
            f"INSERT INTO `{self.table}` ({col_sql}) VALUES ({placeholders}) "
            f"ON DUPLICATE KEY UPDATE {update_sql}"
        )
        with conn.cursor() as cur:
            cur.execute(sql, values)
        return True

    def _update_feedback(self, d: dict[str, Any], conn) -> bool:
        """定向更新反馈列；记录不存在则返回 True（问答行尚未落库，不重试）。"""
        sql = (
            f"UPDATE `{self.table}` SET "
            + ", ".join(f"`{c}`=%s" for c in _FB_COLS)
            + " WHERE `record_id`=%s"
        )
        values = [d.get(c) for c in _FB_COLS] + [d.get("record_id")]
        with conn.cursor() as cur:
            affected = cur.execute(sql, values)
        if affected == 0:
            # 理论上问答行已先落库；若没有（极端乱序），补推也无效，放弃。
            logger.info("反馈更新未命中记录（问答行可能未落） | record={}",
                        str(d.get("record_id", ""))[:8])
        return True

    # ── 补推（定时任务线程调用）──────────────────────
    def flush_outbox(self) -> int:
        """把 outbox 里的记录补推到 MySQL，返回成功条数。"""
        if not self.enabled:
            return 0
        if self._outbox is None:
            self._outbox = Outbox(settings.MYSQL_OUTBOX_PATH)
        rows = self._outbox.pending()
        if not rows:
            return 0
        conn = None
        done_ids: list[int] = []
        try:
            for rid, payload in rows:
                try:
                    if conn is None or not self._conn_alive(conn):
                        conn = _conn()
                    ok = self._try_write(payload, conn)
                except Exception:
                    conn = None
                    ok = False
                if ok:
                    done_ids.append(rid)
                else:
                    break  # MySQL 仍不可用，停止本轮，避免堆积重试
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        self._outbox.remove(done_ids)
        if done_ids:
            logger.info("补推完成 | ok={} | 剩余={}", len(done_ids), self._outbox.count())
        return len(done_ids)


# 全局单例
_store: MySQLRecordStore | None = None


def get_record_store() -> MySQLRecordStore:
    """获取全局审核库写入器。"""
    global _store
    if _store is None:
        _store = MySQLRecordStore()
    return _store

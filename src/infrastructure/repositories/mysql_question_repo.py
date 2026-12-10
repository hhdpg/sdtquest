"""MySQL 版问答仓储（qa_bot_record）。

与 SQLiteQuestionRepository 实现同一套 Query 接口，读源可切换。

为什么用短连接而非连接池：
    读路径（日报/看板/洞察）调用频率低，短连接 + 短超时最简单，也不会
    跨线程复用连接；写入路径本就由 qa_audit_store 的异步队列负责。

⚠️ 同步接口说明：
    这个仓储的方法与 SQLite 版一样是**同步**的（Protocol 要求）。MySQL 网络
    往返比本地 SQLite 慢，调用方若在事件循环里直接用会有毫秒级阻塞。当前读
    路径（日报定时任务、看板按需、洞察）频率低、耗时可接受；若将来读放大，
    应改为 `asyncio.to_thread` 包装。

字段映射（与 qa_bot_record 对齐）：
    record_id ↔ id（记录业务 UUID）
    user_id   ↔ sender_id
    created_at 为 DATETIME，转回 datetime 对象
"""

from __future__ import annotations

import json
import queue
import threading
from datetime import datetime, timedelta
from typing import Any

from loguru import logger

from src.config import settings
from src.domain.enums import AnswerStatus, QuestionCategory
from src.domain.models import Answer, Question

# ── 连接池 ──
# 每次新建连接要付 TCP+认证握手（到远程库实测 5~7 秒），绝不能每查询一次。
# 这里维护一个固定大小的全局连接池，供所有线程（含 asyncio.to_thread 的
# 工作线程）复用；取用有上限地等待归还，而非池空就新建——否则并发升高时
# 会同时发起大量握手，反而雪崩（压测实测：并发 20 时 P95 飙到 13s）。
_POOL_SIZE = int(getattr(settings, "MYSQL_POOL_SIZE", 8) or 8)
_POOL_ACQUIRE_TIMEOUT = float(getattr(settings, "MYSQL_POOL_TIMEOUT", 10) or 10)
_pool: "queue.Queue" = queue.Queue(maxsize=_POOL_SIZE)
_pool_lock = threading.Lock()
_pool_created = 0  # 已创建连接数（含借用中），用于限制并发建连总量


def _new_conn():
    """新建 MySQL 连接（utf8mb4，短超时，DictCursor）。"""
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
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
    )


class _Conn:
    """
    连接池借用上下文。

    借出规则：池有则复用；池空且未达上限则新建；已满则**有上限地等待归还**。
    用后归还；异常连接的归还由调用方通过「归还前 ping」兜底。
    """

    def __enter__(self):
        global _pool_created
        # 1) 优先取池内空闲连接
        try:
            self.conn = _pool.get_nowait()
            self.conn.ping(reconnect=True)
            self._new = False
            return self.conn
        except queue.Empty:
            pass
        except Exception:
            # 空闲连接失效，丢弃
            try:
                self.conn.close()
            except Exception:
                pass
        # 2) 未达上限 → 新建（持有锁保证总数不超过 _POOL_SIZE）
        with _pool_lock:
            if _pool_created < _POOL_SIZE:
                _pool_created += 1
                self._new = True
                self.conn = _new_conn()
                return self.conn
        # 3) 达上限 → 等待别的请求归还（绝不临时建连：建连 5s 是毒药，
        # 排队等一次 0.07s 的查询归还远优于新建一条 5s 的连接）
        self._overflow = False
        try:
            self.conn = _pool.get(timeout=_POOL_ACQUIRE_TIMEOUT)
        except queue.Empty:
            # 极端情况等不到：明确失败，交由上层回退（统计接口返回空）。
            raise TimeoutError(
                f"连接池等待超时（{_POOL_ACQUIRE_TIMEOUT}s，池={_POOL_SIZE}）"
            )
        try:
            self.conn.ping(reconnect=True)
            self._new = False
        except Exception:
            # 归还的连接已失效：这一条必须重建（偶发，可接受）
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = _new_conn()
            self._new = True
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        global _pool_created
        # __enter__ 抛异常（如池等待超时）时不会走到这里，故 self.conn 必存在
        if exc_type is not None:
            # 异常：连接状态未知，丢弃并释放名额（若是新建的）
            try:
                self.conn.close()
            except Exception:
                pass
            if getattr(self, "_new", False):
                with _pool_lock:
                    _pool_created = max(0, _pool_created - 1)
            return False
        try:
            _pool.put_nowait(self.conn)
        except queue.Full:
            try:
                self.conn.close()
            except Exception:
                pass
            with _pool_lock:
                _pool_created = max(0, _pool_created - 1)
        return False


def _conn():
    """建立一条独立连接（写/补推等需要专属连接时用，自行 close）。"""
    return _new_conn()


def warmup(count: int = 3) -> None:
    """
    预热：并行预先建立多条连接入池（启动时调用）。

    为什么需要多条：日报/看板会并发查询（如 get_summary 同时发 3 个查询），
    只预热 1 条时其余会当场建连，首个请求仍要等数秒。并行建 count 条，
    与常见并发查询数对齐。

    Args:
        count: 预热连接数（不超过池容量）
    """
    with _pool_lock:
        need = min(count, _POOL_SIZE) - _pool.qsize()
        if need <= 0:
            return
    results: list = []
    lock = threading.Lock()

    def _one():
        try:
            c = _new_conn()
            with lock:
                results.append(c)
        except Exception as e:
            logger.warning("MySQL 预热连接失败 | error={}", str(e))

    threads = [threading.Thread(target=_one, daemon=True) for _ in range(need)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=settings.MYSQL_CONNECT_TIMEOUT + 5)
    for c in results:
        try:
            _pool.put_nowait(c)
        except queue.Full:
            try:
                c.close()
            except Exception:
                pass
    # 同步「已创建」计数，避免 _Conn 借出时重复建连
    global _pool_created
    with _pool_lock:
        _pool_created = max(_pool_created, _pool.qsize())
    logger.info("MySQL 连接池预热完成 | 就绪={}", len(results))


class MySQLQuestionRepository:
    """问答记录仓储（MySQL / qa_bot_record）。"""

    def __init__(self, table: str | None = None):
        """
        初始化。

        Args:
            table: 表名，默认取 MYSQL_RECORD_TABLE
        """
        self.table = table or settings.MYSQL_RECORD_TABLE
        logger.info("MySQLQuestionRepository 初始化 | table={}", self.table)

    # ── 内部 ──────────────────────────────────────
    def _query(self, sql: str, params: tuple = ()) -> list[dict]:
        """执行只读查询，异常返回空列表（不打断上层统计）。走连接池。"""
        try:
            with _Conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(sql, params)
                    return cur.fetchall()
        except Exception as e:
            logger.error("MySQL 查询失败 | sql={} | error={}", sql[:60], str(e))
            return []

    def _execute_write(self, sql: str, params: tuple = ()) -> int:
        """执行写操作，返回影响行数；失败返回 -1。走连接池。"""
        try:
            with _Conn() as conn:
                with conn.cursor() as cur:
                    return cur.execute(sql, params)
        except Exception as e:
            logger.error("MySQL 写入失败 | error={}", str(e))
            return -1

    def _row_to_question_answer(self, row: dict) -> tuple[Question, Answer] | None:
        """qa_bot_record 行 → (Question, Answer)。"""
        try:
            sources = json.loads(row["sources"]) if row.get("sources") else []
            category = QuestionCategory.GENERAL
            if row.get("category"):
                try:
                    category = QuestionCategory(row["category"])
                except ValueError:
                    pass
            status = AnswerStatus.SUCCESS
            if row.get("status"):
                try:
                    status = AnswerStatus(row["status"])
                except ValueError:
                    pass
            created = row.get("created_at")
            if not isinstance(created, datetime):
                created = datetime.fromisoformat(str(created)) if created else datetime.now()

            rid = row.get("record_id") or ""
            q = Question(
                id=rid, text=row.get("question") or "",
                sender_id=row.get("user_id") or "",
                # conversation_id 在 Question 模型里要求非空；MySQL 列可为 NULL，
                # 用 record_id 兜底，避免读取历史/异常数据时整行被丢弃。
                conversation_id=row.get("conversation_id") or f"rec-{rid}",
                category=category, created_at=created,
            )
            trace: dict = {}
            if row.get("retrieval_trace"):
                try:
                    parsed = json.loads(row["retrieval_trace"])
                    trace = parsed if isinstance(parsed, dict) else {}
                except (json.JSONDecodeError, TypeError):
                    trace = {}
            a = Answer(
                id=rid, question_id=rid, text=row.get("answer") or "",
                sources=sources, confidence=row.get("confidence") or 0.0,
                category=category, status=status, created_at=created,
                no_match_reason=row.get("no_match_reason") or "",
                retrieval_trace=trace,
            )
            return q, a
        except Exception as e:
            logger.error("MySQL 行转换失败 | error={}", str(e))
            return None

    # ── 写入 ──────────────────────────────────────
    def save(self, question: Question, answer: Answer) -> None:
        """
        保存问答记录（按 record_id 幂等 upsert）。

        注意：正常问答链路的 MySQL 写入走 qa_audit_store 异步队列；
        这里保留同步实现以便历史补推/测试，以及在拆掉双写时可直接用。

        Args:
            question: 问题对象
            answer: 回答对象
        """
        sql = (
            f"INSERT INTO `{self.table}` "
            "(record_id, question, answer, status, category, confidence, sources, "
            "prompt_text, no_match_reason, retrieval_trace, user_id, conversation_id, "
            "is_synthetic, created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON DUPLICATE KEY UPDATE "
            "question=VALUES(question), answer=VALUES(answer), "
            "status=VALUES(status), category=VALUES(category), "
            "confidence=VALUES(confidence), sources=VALUES(sources), "
            "prompt_text=VALUES(prompt_text), "
            "no_match_reason=VALUES(no_match_reason), "
            "retrieval_trace=VALUES(retrieval_trace)"
        )
        params = (
            answer.id, question.text, answer.text,
            answer.status.value,
            answer.category.value if answer.category else None,
            answer.confidence,
            json.dumps(answer.sources, ensure_ascii=False),
            answer.prompt_text or None,
            answer.no_match_reason or None,
            json.dumps(answer.retrieval_trace, ensure_ascii=False)
            if answer.retrieval_trace else None,
            question.sender_id, question.conversation_id,
            0, answer.created_at.strftime("%Y-%m-%d %H:%M:%S"),
        )
        self._execute_write(sql, params)

    def set_feedback(self, answer_id: str, feedback: str, reason: str = "") -> bool:
        """按 record_id 更新反馈。"""
        if reason:
            sql = (f"UPDATE `{self.table}` SET feedback=%s, feedback_reason=%s "
                   "WHERE record_id=%s")
            n = self._execute_write(sql, (feedback, reason, answer_id))
        else:
            sql = f"UPDATE `{self.table}` SET feedback=%s WHERE record_id=%s"
            n = self._execute_write(sql, (feedback, answer_id))
        return n > 0

    def count_by_day(self, days: int = 7) -> list[dict[str, Any]]:
        """按天统计问答量（看板趋势用）。"""
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        rows = self._query(
            f"SELECT DATE(created_at) AS d, COUNT(*) AS n FROM `{self.table}` "
            "WHERE created_at >= %s AND is_synthetic = 0 GROUP BY DATE(created_at) ORDER BY d",
            (cutoff,),
        )
        return [{"day": str(r["d"]), "count": r["n"]} for r in rows]

    def dashboard_stats(self, days: int = 7) -> dict[str, Any]:
        """看板所需聚合数据（一次取齐）。"""
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        p = (cutoff,)
        base = "created_at >= %s AND is_synthetic = 0"
        try:
            total_rows = self._query(
                f"SELECT COUNT(*) AS n FROM `{self.table}` WHERE {base}", p)
            total = total_rows[0]["n"] if total_rows else 0
            by_status = {r["status"]: r["n"] for r in self._query(
                f"SELECT status, COUNT(*) AS n FROM `{self.table}` WHERE {base} "
                "GROUP BY status", p)}
            categories = {r["c"]: r["n"] for r in self._query(
                f"SELECT COALESCE(category,'general') c, COUNT(*) AS n "
                f"FROM `{self.table}` WHERE {base} GROUP BY c ORDER BY n DESC", p)}
            by_day = [{"day": str(r["d"]), "count": r["n"]} for r in self._query(
                f"SELECT DATE(created_at) d, COUNT(*) AS n FROM `{self.table}` "
                f"WHERE {base} GROUP BY d ORDER BY d", p)]
            top_questions = [{"question": r["question"], "count": r["n"]}
                             for r in self._query(
                f"SELECT question, COUNT(*) AS n FROM `{self.table}` WHERE {base} "
                "GROUP BY question ORDER BY n DESC LIMIT 10", p)]
            unanswered = [{"question": r["question"], "created_at": str(r["created_at"])}
                          for r in self._query(
                f"SELECT question, created_at FROM `{self.table}` "
                f"WHERE {base} AND status = 'no_match' "
                "ORDER BY created_at DESC LIMIT 20", p)]
            no_match_reason = {r["r"]: r["n"] for r in self._query(
                f"SELECT COALESCE(no_match_reason,'unknown') r, COUNT(*) AS n "
                f"FROM `{self.table}` WHERE {base} AND status = 'no_match' "
                "GROUP BY r", p)}
            feedback = {r["feedback"]: r["n"] for r in self._query(
                f"SELECT feedback, COUNT(*) AS n FROM `{self.table}` "
                f"WHERE {base} AND feedback IS NOT NULL GROUP BY feedback", p)}
            avg_rows = self._query(
                f"SELECT AVG(confidence) AS a FROM `{self.table}` WHERE {base}", p)
            avg_conf = avg_rows[0]["a"] if avg_rows else 0.0
            with_fb = sum(feedback.values())
            success = by_status.get("success", 0)
            return {
                "summary": {
                    "total": total,
                    "success": success,
                    "success_rate": round(success / total, 3) if total else 0.0,
                    "no_match": by_status.get("no_match", 0),
                    "error": by_status.get("error", 0),
                    "satisfaction": round(feedback.get("resolved", 0) / with_fb, 3)
                    if with_fb else 0.0,
                    "feedback_count": with_fb,
                    "avg_confidence": round(float(avg_conf or 0.0), 3),
                },
                "by_day": by_day,
                "categories": categories,
                "top_questions": top_questions,
                "unanswered": unanswered,
                "no_match_reason": no_match_reason,
                "feedback": feedback,
                "available": True,
            }
        except Exception as e:
            logger.error("MySQL 看板聚合失败 | error={}", str(e))
            return {
                "summary": {"total": 0, "success": 0, "success_rate": 0.0,
                            "no_match": 0, "error": 0, "satisfaction": 0.0,
                            "feedback_count": 0},
                "by_day": [], "categories": {}, "top_questions": [],
                "unanswered": [], "no_match_reason": {}, "feedback": {},
                "available": False,
            }

    def save_daily_summary(
        self, date_str: str, category: str,
        question_count: int, top_questions_json: str,
    ) -> None:
        """
        每日汇总写：MySQL 侧留空实现。

        daily_summary 是可重算的派生数据，看板/面板直接聚合 qa_bot_record
        即可，无需单独表。保留方法仅为接口兼容。
        """
        logger.debug("MySQL 仓储跳过 daily_summary 写入（派生数据，按需聚合）")

    # ── 读取 ──────────────────────────────────────
    def find_recent(self, days: int = 7, limit: int = 100) -> list[tuple[Question, Answer]]:
        """查询最近问答记录。"""
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        rows = self._query(
            f"SELECT * FROM `{self.table}` WHERE created_at >= %s AND is_synthetic = 0 "
            "ORDER BY created_at DESC LIMIT %s",
            (cutoff, limit),
        )
        out = []
        for r in rows:
            qa = self._row_to_question_answer(r)
            if qa:
                out.append(qa)
        return out

    def find_by_id(self, answer_id: str) -> tuple[Question, Answer] | None:
        """按 record_id 查询单条。"""
        rows = self._query(
            f"SELECT * FROM `{self.table}` WHERE record_id = %s", (answer_id,)
        )
        return self._row_to_question_answer(rows[0]) if rows else None

    def count_by_category(self, days: int = 7) -> dict[QuestionCategory, int]:
        """按分类统计。"""
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        rows = self._query(
            f"SELECT category, COUNT(*) AS n FROM `{self.table}` "
            "WHERE created_at >= %s AND is_synthetic = 0 GROUP BY category",
            (cutoff,),
        )
        result: dict[QuestionCategory, int] = {}
        for r in rows:
            try:
                result[QuestionCategory(r["category"])] = r["n"]
            except (ValueError, KeyError):
                logger.warning("未知分类 | value={}", r.get("category"))
        return result

    def find_unanswered(self, days: int = 7, limit: int = 50) -> list[Question]:
        """查询未回答（no_match / error）的问题。"""
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        rows = self._query(
            f"SELECT * FROM `{self.table}` WHERE created_at >= %s "
            "AND status IN (%s, %s) AND is_synthetic = 0 "
            "ORDER BY created_at DESC LIMIT %s",
            (cutoff, AnswerStatus.NO_MATCH.value, AnswerStatus.ERROR.value, limit),
        )
        out = []
        for r in rows:
            created = r.get("created_at")
            if not isinstance(created, datetime):
                created = datetime.fromisoformat(str(created))
            out.append(Question(
                id=r["record_id"], text=r["question"] or "",
                sender_id=r.get("user_id") or "",
                conversation_id=r.get("conversation_id") or f"rec-{r['record_id']}",
                created_at=created,
            ))
        return out

    def get_top_questions(self, days: int = 7, limit: int = 10) -> list[tuple[str, int]]:
        """高频问题。"""
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        rows = self._query(
            f"SELECT question, COUNT(*) AS n FROM `{self.table}` "
            "WHERE created_at >= %s AND is_synthetic = 0 "
            "GROUP BY question ORDER BY n DESC LIMIT %s",
            (cutoff, limit),
        )
        return [(r["question"], r["n"]) for r in rows]

    def count_all(self, days: int | None = None) -> int:
        """问答总数。"""
        if days:
            cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
            rows = self._query(
                f"SELECT COUNT(*) AS n FROM `{self.table}` "
                "WHERE created_at >= %s AND is_synthetic = 0", (cutoff,)
            )
        else:
            rows = self._query(
                f"SELECT COUNT(*) AS n FROM `{self.table}` WHERE is_synthetic = 0"
            )
        return rows[0]["n"] if rows else 0

    def find_latest_unresolved(self, sender_id: str, days: int = 3) -> str | None:
        """查某用户最近一条无反馈记录（供文字反馈定位）。"""
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        rows = self._query(
            f"SELECT record_id FROM `{self.table}` WHERE user_id = %s "
            "AND created_at >= %s AND feedback IS NULL "
            "AND status IN (%s, %s) ORDER BY created_at DESC LIMIT 1",
            (sender_id, cutoff,
             AnswerStatus.SUCCESS.value, AnswerStatus.NO_MATCH.value),
        )
        return rows[0]["record_id"] if rows else None

    def no_match_breakdown(self, days: int = 7) -> dict[str, int]:
        """未命中分型统计。"""
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        rows = self._query(
            f"SELECT COALESCE(no_match_reason, 'unknown') AS reason, COUNT(*) AS n "
            f"FROM `{self.table}` WHERE created_at >= %s AND status = %s "
            "AND is_synthetic = 0 GROUP BY reason",
            (cutoff, AnswerStatus.NO_MATCH.value),
        )
        return {r["reason"]: r["n"] for r in rows}

    def list_no_match(
        self, days: int = 7, limit: int = 200, reason: str | None = None,
    ) -> list[dict[str, Any]]:
        """列出未命中记录。"""
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        sql = (
            f"SELECT question, answer, no_match_reason, feedback, created_at "
            f"FROM `{self.table}` WHERE created_at >= %s AND status = %s "
            "AND is_synthetic = 0"
        )
        params: list = [cutoff, AnswerStatus.NO_MATCH.value]
        if reason:
            sql += " AND no_match_reason = %s"
            params.append(reason)
        sql += " ORDER BY created_at DESC LIMIT %s"
        params.append(limit)
        rows = self._query(sql, tuple(params))
        return [
            {"question": r["question"], "answer": r["answer"],
             "no_match_reason": r["no_match_reason"],
             "feedback": r["feedback"],
             "created_at": str(r["created_at"])}
            for r in rows
        ]

    def list_useless_feedback(self, days: int = 7, limit: int = 200) -> list[dict[str, Any]]:
        """列出「没用」反馈记录。"""
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        rows = self._query(
            f"SELECT question, answer, status, no_match_reason, feedback, created_at "
            f"FROM `{self.table}` WHERE created_at >= %s AND feedback = %s "
            "AND is_synthetic = 0 ORDER BY created_at DESC LIMIT %s",
            (cutoff, "useless", limit),
        )
        return [
            {"question": r["question"], "answer": r["answer"], "status": r["status"],
             "no_match_reason": r["no_match_reason"], "feedback": r["feedback"],
             "created_at": str(r["created_at"])}
            for r in rows
        ]

    def feedback_stats(self, days: int = 7) -> dict[str, int]:
        """反馈统计（满意度口径）。"""
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        rows = self._query(
            f"SELECT COALESCE(feedback, '') AS fb, COUNT(*) AS n "
            f"FROM `{self.table}` WHERE created_at >= %s AND is_synthetic = 0 "
            "GROUP BY fb",
            (cutoff,),
        )
        stats = {r["fb"]: r["n"] for r in rows}
        resolved = stats.get("resolved", 0)
        useless = stats.get("useless", 0)
        return {
            "resolved": resolved,
            "useless": useless,
            "with_feedback": resolved + useless,
            "total": sum(stats.values()),
        }

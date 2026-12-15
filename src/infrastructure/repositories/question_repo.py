"""问题仓储 SQLite 实现

实现 QuestionRepository 接口，负责问答记录的持久化。
"""

import json
import sqlite3
from datetime import datetime, timedelta

from loguru import logger

from src.domain.enums import AnswerStatus, QuestionCategory
from src.domain.models import Answer, Question
from src.infrastructure.database import DatabaseManager, get_db_manager


# 测试/种子数据的发送人标识：这些记录不计入统计、日报、洞察。
# seed_classifier 是分类器种子样本；api_debug 是 /api/chat 调试调用。
SYNTHETIC_SENDER_IDS: frozenset[str] = frozenset({"seed_classifier", "api_debug"})


def _empty_dashboard() -> dict:
    """看板聚合的空结构（表不存在/查询失败时用）。"""
    return {
        "summary": {"total": 0, "success": 0, "success_rate": 0.0,
                    "no_match": 0, "error": 0, "satisfaction": 0.0, "feedback_count": 0},
        "by_day": [], "categories": {}, "top_questions": [],
        "unanswered": [], "no_match_reason": {}, "feedback": {},
        "available": False,
    }


def _is_synthetic_sender(sender_id: str) -> int:
    """
    判断发送人是否为合成数据，返回入库用的 0/1 标记。

    Args:
        sender_id: 发送人 ID

    Returns:
        1 表示测试/种子数据，0 表示真实用户
    """
    return 1 if (sender_id or "").strip() in SYNTHETIC_SENDER_IDS else 0


class SQLiteQuestionRepository:
    """
    SQLite 问题仓储

    实现问答记录的 CRUD 操作。
    """

    def __init__(self, db_manager: DatabaseManager | None = None):
        """
        初始化问题仓储

        Args:
            db_manager: 数据库管理器，默认使用全局实例
        """
        self.db = db_manager or get_db_manager()
        logger.debug("SQLiteQuestionRepository 初始化")

    def save(self, question: Question, answer: Answer) -> None:
        """
        保存问答记录

        Args:
            question: 问题对象
            answer: 回答对象
        """
        try:
            sources_json = json.dumps(answer.sources, ensure_ascii=False)
            trace_json = (
                json.dumps(answer.retrieval_trace, ensure_ascii=False)
                if answer.retrieval_trace else None
            )

            self.db.execute(
                """
                INSERT OR REPLACE INTO question_records
                (id, question, answer, category, sender_id, conversation_id,
                 confidence, status, sources, no_match_reason, retrieval_trace,
                 prompt_text, is_synthetic, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    answer.id,
                    question.text,
                    answer.text,
                    answer.category.value,
                    question.sender_id,
                    question.conversation_id,
                    answer.confidence,
                    answer.status.value,
                    sources_json,
                    answer.no_match_reason or None,
                    trace_json,
                    answer.prompt_text or None,
                    _is_synthetic_sender(question.sender_id),
                    answer.created_at.isoformat(),
                ),
            )
            self.db.commit()
            logger.debug("问答记录已保存 | answer_id={}", answer.id)
        except Exception as e:
            logger.error("保存问答记录失败 | error={}", str(e))
            raise

    def find_by_id(self, answer_id: str) -> tuple[Question, Answer] | None:
        """
        根据回答 ID 查询记录

        Args:
            answer_id: 回答 ID

        Returns:
            (Question, Answer) 元组，未找到返回 None
        """
        try:
            cursor = self.db.execute(
                """
                SELECT * FROM question_records WHERE id = ?
                """,
                (answer_id,),
            )
            row = cursor.fetchone()
            if row is None:
                return None

            return self._row_to_question_answer(row)
        except Exception as e:
            logger.error("查询问答记录失败 | answer_id={} | error={}", answer_id, str(e))
            return None

    def find_recent(
        self,
        days: int = 7,
        limit: int = 100,
    ) -> list[tuple[Question, Answer]]:
        """
        查询最近的问答记录

        Args:
            days: 查询最近 N 天
            limit: 最大返回数量

        Returns:
            (Question, Answer) 元组列表
        """
        try:
            cutoff = datetime.now() - timedelta(days=days)

            cursor = self.db.execute(
                """
                SELECT * FROM question_records
                WHERE created_at >= ? AND is_synthetic = 0
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (cutoff.isoformat(), limit),
            )

            results = []
            for row in cursor.fetchall():
                qa = self._row_to_question_answer(row)
                if qa:
                    results.append(qa)

            logger.debug("查询最近问答记录 | days={} | count={}", days, len(results))
            return results
        except Exception as e:
            logger.error("查询最近问答记录失败 | error={}", str(e))
            return []

    def count_by_category(self, days: int = 7) -> dict[QuestionCategory, int]:
        """
        按分类统计问题数量

        Args:
            days: 统计最近 N 天

        Returns:
            分类到数量的映射
        """
        try:
            cutoff = datetime.now() - timedelta(days=days)

            cursor = self.db.execute(
                """
                SELECT category, COUNT(*) as count
                FROM question_records
                WHERE created_at >= ? AND is_synthetic = 0
                GROUP BY category
                """,
                (cutoff.isoformat(),),
            )

            result: dict[QuestionCategory, int] = {}
            for row in cursor.fetchall():
                cat_value = row["category"]
                try:
                    category = QuestionCategory(cat_value)
                    result[category] = row["count"]
                except ValueError:
                    logger.warning("未知的问题分类: {}", cat_value)

            logger.debug("分类统计完成 | days={} | result={}", days, result)
            return result
        except Exception as e:
            logger.error("分类统计失败 | error={}", str(e))
            return {}

    def find_unanswered(
        self,
        days: int = 7,
        limit: int = 50,
    ) -> list[Question]:
        """
        查询未回答的问题

        Args:
            days: 查询最近 N 天
            limit: 最大返回数量

        Returns:
            未回答的问题列表
        """
        try:
            cutoff = datetime.now() - timedelta(days=days)

            cursor = self.db.execute(
                """
                SELECT * FROM question_records
                WHERE created_at >= ? AND status IN (?, ?) AND is_synthetic = 0
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (
                    cutoff.isoformat(),
                    AnswerStatus.NO_MATCH.value,
                    AnswerStatus.ERROR.value,
                    limit,
                ),
            )

            results = []
            for row in cursor.fetchall():
                q = Question(
                    id=row["id"],
                    text=row["question"],
                    sender_id=row["sender_id"],
                    conversation_id=row["conversation_id"] or "",
                    created_at=datetime.fromisoformat(row["created_at"]),
                )
                results.append(q)

            logger.debug("查询未回答问题 | days={} | count={}", days, len(results))
            return results
        except Exception as e:
            logger.error("查询未回答问题失败 | error={}", str(e))
            return []

    def get_top_questions(
        self,
        days: int = 7,
        limit: int = 10,
    ) -> list[tuple[str, int]]:
        """
        获取高频问题

        Args:
            days: 统计最近 N 天
            limit: 返回数量

        Returns:
            (问题文本, 出现次数) 列表
        """
        try:
            cutoff = datetime.now() - timedelta(days=days)

            cursor = self.db.execute(
                """
                SELECT question, COUNT(*) as count
                FROM question_records
                WHERE created_at >= ? AND is_synthetic = 0
                GROUP BY question
                ORDER BY count DESC
                LIMIT ?
                """,
                (cutoff.isoformat(), limit),
            )

            results = [(row["question"], row["count"]) for row in cursor.fetchall()]
            logger.debug("获取高频问题 | days={} | count={}", days, len(results))
            return results
        except Exception as e:
            logger.error("获取高频问题失败 | error={}", str(e))
            return []

    def count_all(self, days: int | None = None) -> int:
        """
        统计问题总数

        Args:
            days: 统计最近 N 天，None 表示全部

        Returns:
            问题总数
        """
        try:
            if days:
                cutoff = datetime.now() - timedelta(days=days)
                cursor = self.db.execute(
                    "SELECT COUNT(*) FROM question_records "
                    "WHERE created_at >= ? AND is_synthetic = 0",
                    (cutoff.isoformat(),),
                )
            else:
                cursor = self.db.execute(
                    "SELECT COUNT(*) FROM question_records WHERE is_synthetic = 0"
                )

            return cursor.fetchone()[0]
        except Exception as e:
            logger.error("统计问题总数失败 | error={}", str(e))
            return 0

    def set_feedback(
        self, answer_id: str, feedback: str, reason: str = "",
    ) -> bool:
        """
        更新某条问答记录的反馈。

        Args:
            answer_id: 回答 ID（question_records 主键）
            feedback: resolved / useless
            reason: 未解决的具体原因（逗号分隔的多选标签，可空）

        Returns:
            True 表示更新到记录，False 表示未找到
        """
        try:
            if reason:
                cursor = self.db.execute(
                    "UPDATE question_records SET feedback = ?, feedback_reason = ? "
                    "WHERE id = ?",
                    (feedback, reason, answer_id),
                )
            else:
                cursor = self.db.execute(
                    "UPDATE question_records SET feedback = ? WHERE id = ?",
                    (feedback, answer_id),
                )
            self.db.commit()
            return cursor.rowcount > 0
        except Exception as e:
            logger.error("更新反馈失败 | answer_id={} | error={}", answer_id, str(e))
            return False

    def find_latest_unresolved(
        self, sender_id: str, days: int = 3,
    ) -> str | None:
        """
        查某用户最近一条尚无反馈的记录 ID（供「已解决 / 没用」反馈定位）。

        不限定 status：success 的回答同样可能「答非所问 / 太简陋」，
        用户回「没用」时必须能落到那条记录上，否则这类问题永远不可见。

        窗口取 3 天：用户常在隔天才想起给反馈，1 天太窄会让反馈落空
        （钉钉群消息在次日回看时才标「没用」很常见）。

        Args:
            sender_id: 提问人 ID
            days: 回溯天数

        Returns:
            记录 ID；没有则返回 None
        """
        try:
            cutoff = datetime.now() - timedelta(days=days)
            cursor = self.db.execute(
                """
                SELECT id FROM question_records
                WHERE sender_id = ? AND created_at >= ?
                  AND feedback IS NULL
                  AND status IN (?, ?)
                ORDER BY created_at DESC LIMIT 1
                """,
                (
                    sender_id,
                    cutoff.isoformat(),
                    AnswerStatus.SUCCESS.value,
                    AnswerStatus.NO_MATCH.value,
                ),
            )
            row = cursor.fetchone()
            return row["id"] if row else None
        except Exception as e:
            logger.error("查询最近未解决记录失败 | error={}", str(e))
            return None

    def no_match_breakdown(self, days: int = 7) -> dict[str, int]:
        """
        未命中分型统计（自我进化 L0）。

        Args:
            days: 统计最近 N 天

        Returns:
            {"refusal": 检索命中却拒答, "gap": 检索无结果, "unknown": 旧记录无分型}
        """
        try:
            cutoff = datetime.now() - timedelta(days=days)
            rows = self.db.execute(
                """
                SELECT COALESCE(no_match_reason, 'unknown') AS reason, COUNT(*) AS n
                FROM question_records
                WHERE created_at >= ? AND status = ? AND is_synthetic = 0
                GROUP BY reason
                """,
                (cutoff.isoformat(), AnswerStatus.NO_MATCH.value),
            ).fetchall()
            return {row["reason"]: row["n"] for row in rows}
        except Exception as e:
            logger.error("未命中分型统计失败 | error={}", str(e))
            return {}

    def list_no_match(
        self, days: int = 7, limit: int = 200, reason: str | None = None,
    ) -> list[dict]:
        """
        列出未命中记录（供夜间洞察报告聚合）。

        Args:
            days: 最近 N 天
            limit: 最大条数
            reason: 只取指定分型（refusal/gap），None 表示全部

        Returns:
            [{question, answer, no_match_reason, feedback, created_at}] 列表
        """
        try:
            cutoff = datetime.now() - timedelta(days=days)
            sql = (
                "SELECT question, answer, no_match_reason, feedback, created_at "
                "FROM question_records "
                "WHERE created_at >= ? AND status = ? AND is_synthetic = 0"
            )
            params: list = [cutoff.isoformat(), AnswerStatus.NO_MATCH.value]
            if reason:
                sql += " AND no_match_reason = ?"
                params.append(reason)
            sql += " ORDER BY created_at DESC LIMIT ?"
            params.append(limit)

            rows = self.db.execute(sql, tuple(params)).fetchall()
            return [
                {
                    "question": row["question"],
                    "answer": row["answer"],
                    "no_match_reason": row["no_match_reason"],
                    "feedback": row["feedback"],
                    "created_at": row["created_at"],
                }
                for row in rows
            ]
        except Exception as e:
            logger.error("列出未命中记录失败 | error={}", str(e))
            return []

    def list_useless_feedback(
        self, days: int = 7, limit: int = 200,
    ) -> list[dict]:
        """
        列出被标记为「没用」的记录（不限 status）。

        success 但被用户标「没用」是「简陋 / 答非所问」的唯一发现渠道，
        只看未命中的话，这类问题永远不会进洞察报告。

        Args:
            days: 最近 N 天
            limit: 最大条数

        Returns:
            [{question, answer, status, no_match_reason, feedback, created_at}]
        """
        try:
            cutoff = datetime.now() - timedelta(days=days)
            rows = self.db.execute(
                "SELECT question, answer, status, no_match_reason, feedback, created_at "
                "FROM question_records "
                "WHERE created_at >= ? AND feedback = ? AND is_synthetic = 0 "
                "ORDER BY created_at DESC LIMIT ?",
                (cutoff.isoformat(), "useless", limit),
            ).fetchall()
            return [
                {
                    "question": row["question"],
                    "answer": row["answer"],
                    "status": row["status"],
                    "no_match_reason": row["no_match_reason"],
                    "feedback": row["feedback"],
                    "created_at": row["created_at"],
                }
                for row in rows
            ]
        except Exception as e:
            logger.error("列出无用反馈记录失败 | error={}", str(e))
            return []

    def feedback_stats(self, days: int = 7) -> dict[str, int]:
        """
        统计真实用户反馈（已解决 / 没用 / 无反馈）。

        置信度只是检索侧信号，与正确率无关；用户反馈才是唯一接近真相的
        质量指标。日报以反馈为「真实满意度」口径，置信度仅作辅助。

        Args:
            days: 最近 N 天

        Returns:
            {"resolved": n, "useless": n, "with_feedback": n, "total": n}
        """
        try:
            cutoff = datetime.now() - timedelta(days=days)
            rows = self.db.execute(
                """
                SELECT COALESCE(feedback, '') AS fb, COUNT(*) AS n
                FROM question_records
                WHERE created_at >= ? AND is_synthetic = 0
                GROUP BY fb
                """,
                (cutoff.isoformat(),),
            ).fetchall()
            stats: dict[str, int] = {}
            total = 0
            for row in rows:
                stats[row["fb"]] = row["n"]
                total += row["n"]
            resolved = stats.get("resolved", 0)
            useless = stats.get("useless", 0)
            return {
                "resolved": resolved,
                "useless": useless,
                "with_feedback": resolved + useless,
                "total": total,
            }
        except Exception as e:
            logger.error("统计用户反馈失败 | error={}", str(e))
            return {"resolved": 0, "useless": 0, "with_feedback": 0, "total": 0}

    def count_by_day(self, days: int = 7) -> list[dict]:
        """
        按天统计问答量（看板趋势用）。

        Args:
            days: 统计最近 N 天

        Returns:
            [{"day": "YYYY-MM-DD", "count": n}, ...] 按日期升序
        """
        try:
            cutoff = datetime.now() - timedelta(days=days)
            rows = self.db.execute(
                "SELECT substr(created_at, 1, 10) AS d, COUNT(*) AS n "
                "FROM question_records WHERE created_at >= ? AND is_synthetic = 0 "
                "GROUP BY d ORDER BY d",
                (cutoff.isoformat(),),
            ).fetchall()
            return [{"day": r["d"], "count": r["n"]} for r in rows]
        except Exception as e:
            logger.error("按天统计失败 | error={}", str(e))
            return []

    def dashboard_stats(self, days: int = 7) -> dict:
        """
        看板所需的聚合数据（一次取齐，避免看板直连 SQL）。

        Args:
            days: 统计最近 N 天

        Returns:
            {summary, by_day, categories, top_questions, unanswered,
             no_match_reason, feedback}
        """
        try:
            cutoff = datetime.now() - timedelta(days=days)
            base = "created_at >= ? AND is_synthetic = 0"
            p = (cutoff.isoformat(),)

            total = self.db.execute(
                f"SELECT COUNT(*) FROM question_records WHERE {base}", p
            ).fetchone()[0]
            by_status = {
                r["status"]: r["n"] for r in self.db.execute(
                    f"SELECT status, COUNT(*) n FROM question_records WHERE {base} "
                    "GROUP BY status", p
                ).fetchall()
            }
            categories = {
                r["c"]: r["n"] for r in self.db.execute(
                    f"SELECT COALESCE(category,'general') c, COUNT(*) n "
                    f"FROM question_records WHERE {base} GROUP BY c ORDER BY n DESC", p
                ).fetchall()
            }
            by_day = [
                {"day": r["d"], "count": r["n"]} for r in self.db.execute(
                    f"SELECT substr(created_at,1,10) d, COUNT(*) n FROM question_records "
                    f"WHERE {base} GROUP BY d ORDER BY d", p
                ).fetchall()
            ]
            top_questions = [
                {"question": r["question"], "count": r["n"]}
                for r in self.db.execute(
                    f"SELECT question, COUNT(*) n FROM question_records WHERE {base} "
                    "GROUP BY question ORDER BY n DESC LIMIT 10", p
                ).fetchall()
            ]
            unanswered = [
                {"question": r["question"], "created_at": r["created_at"]}
                for r in self.db.execute(
                    f"SELECT question, created_at FROM question_records "
                    f"WHERE {base} AND status = 'no_match' "
                    "ORDER BY created_at DESC LIMIT 20", p
                ).fetchall()
            ]
            no_match_reason = {
                r["r"]: r["n"] for r in self.db.execute(
                    f"SELECT COALESCE(no_match_reason,'unknown') r, COUNT(*) n "
                    f"FROM question_records WHERE {base} AND status = 'no_match' "
                    "GROUP BY r", p
                ).fetchall()
            }
            feedback = {
                r["feedback"]: r["n"] for r in self.db.execute(
                    f"SELECT feedback, COUNT(*) n FROM question_records "
                    f"WHERE {base} AND feedback IS NOT NULL GROUP BY feedback", p
                ).fetchall()
            }
            avg_conf = self.db.execute(
                f"SELECT AVG(confidence) FROM question_records WHERE {base}", p
            ).fetchone()[0]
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
            logger.error("看板聚合失败 | error={}", str(e))
            return _empty_dashboard()

    def save_daily_summary(
        self,
        date_str: str,
        category: str,
        question_count: int,
        top_questions_json: str,
    ) -> None:
        """
        保存每日汇总数据到 daily_summary 表

        使用 UPSERT 确保幂等，相同 (date, category) 会覆盖原有记录。

        Args:
            date_str: 日期字符串 (YYYY-MM-DD)
            category: 问题分类枚举值
            question_count: 该分类的问题数量
            top_questions_json: 高频问题 JSON 字符串
        """
        try:
            self.db.execute(
                """
                INSERT INTO daily_summary
                (date, category, question_count, top_questions)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(date, category)
                DO UPDATE SET
                    question_count = excluded.question_count,
                    top_questions = excluded.top_questions
                """,
                (date_str, category, question_count, top_questions_json),
            )
            self.db.commit()
            logger.debug(
                "每日汇总已保存 | date={} | category={} | count={}",
                date_str, category, question_count,
            )
        except Exception as e:
            logger.error("保存每日汇总失败 | error={}", str(e))
            raise

    def _row_to_question_answer(
        self,
        row: sqlite3.Row,
    ) -> tuple[Question, Answer] | None:
        """
        将数据库行转换为 Question 和 Answer 对象

        Args:
            row: 数据库行

        Returns:
            (Question, Answer) 元组
        """
        try:
            sources = json.loads(row["sources"]) if row["sources"] else []

            # 解析分类
            category = QuestionCategory.GENERAL
            if row["category"]:
                try:
                    category = QuestionCategory(row["category"])
                except ValueError:
                    pass

            # 解析状态
            status = AnswerStatus.SUCCESS
            if row["status"]:
                try:
                    status = AnswerStatus(row["status"])
                except ValueError:
                    pass

            q = Question(
                id=row["id"],
                text=row["question"],
                sender_id=row["sender_id"],
                conversation_id=row["conversation_id"] or "",
                category=category,
                created_at=datetime.fromisoformat(row["created_at"]),
            )

            # retrieval_trace / no_match_reason：与 MySQL 仓储同口径解析。
            # 不解析会让「评测样本回填 gold（取 trace.prompt_cards）」在
            # SQLite 部署下永远拿不到卡——反馈回流形同虚设。
            trace: dict = {}
            try:
                raw_trace = row["retrieval_trace"]
            except (IndexError, KeyError):
                raw_trace = None
            if raw_trace:
                try:
                    parsed = json.loads(raw_trace)
                    trace = parsed if isinstance(parsed, dict) else {}
                except (json.JSONDecodeError, TypeError):
                    trace = {}

            def _opt(col: str) -> str:
                """旧库可能没有该列（row 是 Row 对象，取不到时返回空）。"""
                try:
                    return row[col] or ""
                except (IndexError, KeyError):
                    return ""

            a = Answer(
                id=row["id"],
                question_id=row["id"],
                text=row["answer"] or "",
                sources=sources,
                confidence=row["confidence"] or 0.0,
                category=category,
                status=status,
                created_at=datetime.fromisoformat(row["created_at"]),
                no_match_reason=_opt("no_match_reason"),
                retrieval_trace=trace,
                prompt_text=_opt("prompt_text"),
            )

            return q, a
        except Exception as e:
            logger.error("转换数据行失败 | error={}", str(e))
            return None

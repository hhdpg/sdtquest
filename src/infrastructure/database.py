"""SQLite 数据库管理模块

提供数据库连接管理、表初始化和索引创建功能。
采用单例模式确保全局只有一个数据库连接。
"""

import sqlite3
from pathlib import Path
from typing import Self

from loguru import logger

from src.config import settings


class DatabaseManager:
    """
    SQLite 数据库管理器

    单例模式，管理数据库连接和表初始化。

    Attributes:
        db_path: 数据库文件路径
        conn: 数据库连接
    """

    _instance: Self | None = None
    _initialized: bool = False

    def __new__(cls, db_path: str | None = None) -> Self:
        """单例模式"""
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self, db_path: str | None = None):
        """
        初始化数据库管理器

        Args:
            db_path: 数据库文件路径，默认从配置读取
        """
        if self._initialized:
            return

        self.db_path = db_path or settings.ANALYTICS_DB_PATH
        self.conn: sqlite3.Connection | None = None

        # 确保数据库目录存在
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

        self._initialized = True
        logger.info("DatabaseManager 初始化 | db_path={}", self.db_path)

    def get_connection(self) -> sqlite3.Connection:
        """
        获取数据库连接

        Returns:
            sqlite3.Connection 对象
        """
        if self.conn is None:
            self.conn = sqlite3.connect(
                self.db_path,
                check_same_thread=False,  # 允许多线程访问
            )
            # 设置行工厂，返回字典格式
            self.conn.row_factory = sqlite3.Row

            # ── 并发访问优化 ──
            # WAL 模式: 允许读写并发（多读 + 一写），避免默认 rollback journal
            # 模式下"读阻塞写、写阻塞读"的问题。适合问答记录与定时汇总并发写入场景。
            self.conn.execute("PRAGMA journal_mode=WAL")
            # busy_timeout: 遇到锁时等待指定毫秒数再报错，而非立即抛出
            # "database is locked"。5 秒对大多数并发场景足够。
            self.conn.execute("PRAGMA busy_timeout=5000")

            logger.debug("数据库连接已创建 | db_path={}", self.db_path)

        return self.conn

    def initialize_tables(self) -> None:
        """
        初始化数据库表

        创建问答记录表、每日汇总表和必要的索引。
        """
        conn = self.get_connection()

        # 问答记录表
        conn.execute("""
            CREATE TABLE IF NOT EXISTS question_records (
                id              TEXT PRIMARY KEY,
                question        TEXT NOT NULL,
                answer          TEXT,
                category        TEXT,
                sender_id       TEXT NOT NULL,
                conversation_id TEXT,
                confidence      REAL DEFAULT 0.0,
                status          TEXT NOT NULL,
                sources         TEXT,
                created_at      DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # 每日汇总表
        conn.execute("""
            CREATE TABLE IF NOT EXISTS daily_summary (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                date            DATE NOT NULL,
                category        TEXT NOT NULL,
                question_count  INTEGER DEFAULT 0,
                top_questions   TEXT,
                created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(date, category)
            )
        """)

        # 值班排班表
        # 全局只保留一行（CHECK id = 1）：members 为 JSON 名单，start_date 为
        # 轮转起点。轮转按 (today - start_date).days % len(members) 计算，
        # 不需要每天写库，重启也不会漂移。
        conn.execute("""
            CREATE TABLE IF NOT EXISTS duty_roster (
                id          INTEGER PRIMARY KEY CHECK (id = 1),
                members     TEXT NOT NULL,
                start_date  TEXT NOT NULL,
                updated_by  TEXT,
                updated_at  DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # 创建索引
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_questions_created_at
            ON question_records(created_at)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_questions_category
            ON question_records(category)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_questions_status
            ON question_records(status)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_questions_sender
            ON question_records(sender_id)
        """)

        # ── 自我进化相关列（老库平滑升级）──
        # no_match_reason: 未命中分型（refusal=检索命中却拒答 / gap=检索无结果）。
        # feedback: 用户对回答的反馈（resolved=已解决 / useless=没用）。
        # retrieval_trace: 分阶段检索记录（JSON），用于定位卡在哪一步被丢。
        # 用 ALTER 逐列补齐，已存在则跳过，保证旧数据库无需手动迁移。
        self._ensure_column(conn, "question_records", "no_match_reason", "TEXT")
        self._ensure_column(conn, "question_records", "feedback", "TEXT")
        # feedback_reason: 用户点「没解决」后选择的具体原因（多选用逗号分隔）。
        self._ensure_column(conn, "question_records", "feedback_reason", "TEXT")
        self._ensure_column(conn, "question_records", "retrieval_trace", "TEXT")
        # prompt_text: 实际发给 LLM 的完整 Prompt 正文，独立一列保存。
        # 以前塞在 retrieval_trace JSON 里，同一条记录存两遍；现只留这一列，
        # 排查时读 trace 里的 prompt_cards 定位，需要全文再取本列。
        self._ensure_column(conn, "question_records", "prompt_text", "TEXT")
        # is_synthetic: 1 表示测试/种子数据（seed_classifier / api_debug），
        # 统计、日报、洞察一律排除，避免污染真实指标。
        self._ensure_column(conn, "question_records", "is_synthetic", "INTEGER DEFAULT 0")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_questions_synthetic "
            "ON question_records(is_synthetic)"
        )
        # 回填历史数据：已有的种子/调试发送人记录标记为合成数据。
        # 幂等：已经标记过的不受影响，避免统计口径突变。
        conn.execute(
            "UPDATE question_records SET is_synthetic = 1 "
            "WHERE is_synthetic = 0 AND sender_id IN ('seed_classifier', 'api_debug')"
        )

        conn.commit()
        logger.info("数据库表初始化完成")

    @staticmethod
    def _ensure_column(
        conn: sqlite3.Connection, table: str, column: str, ddl_type: str
    ) -> None:
        """
        表缺少某列时补上（SQLite 不支持 ADD COLUMN IF NOT EXISTS）。

        Args:
            conn: 数据库连接
            table: 表名
            column: 列名
            ddl_type: 列类型
        """
        cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}")
            logger.info("数据库表已补列 | table={} | column={}", table, column)

    def execute(self, query: str, params: tuple = ()) -> sqlite3.Cursor:
        """
        执行 SQL 查询

        Args:
            query: SQL 查询语句
            params: 查询参数

        Returns:
            Cursor 对象
        """
        conn = self.get_connection()
        return conn.execute(query, params)

    def commit(self) -> None:
        """提交事务"""
        if self.conn:
            self.conn.commit()

    def close(self) -> None:
        """关闭数据库连接"""
        if self.conn:
            self.conn.close()
            self.conn = None
            logger.info("数据库连接已关闭")

    @classmethod
    def reset(cls) -> None:
        """重置单例（仅用于测试）"""
        if cls._instance and cls._instance.conn:
            cls._instance.conn.close()
        cls._instance = None
        cls._initialized = False


# 获取全局数据库管理器实例
def get_db_manager() -> DatabaseManager:
    """获取全局数据库管理器实例"""
    return DatabaseManager()

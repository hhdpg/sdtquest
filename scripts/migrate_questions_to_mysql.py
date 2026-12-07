#!/usr/bin/env python3
"""历史迁移：SQLite question_records → MySQL qa_bot_record。

幂等（按 record_id upsert），只迁真实数据（is_synthetic=0），含反馈列。
用于把本地单机历史补齐到共享库，之后即可把 QUESTION_SOURCE 切到 mysql。

用法:
    uv run scripts/migrate_questions_to_mysql.py           # 迁移
    uv run scripts/migrate_questions_to_mysql.py --dry-run # 只统计不写
"""

import argparse
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from loguru import logger

from src.config import settings

_UPSERT = (
    "INSERT INTO qa_bot_record "
    "(record_id,question,answer,status,category,confidence,sources,"
    "no_match_reason,retrieval_trace,user_id,conversation_id,is_synthetic,created_at) "
    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0,%s) "
    "ON DUPLICATE KEY UPDATE question=VALUES(question),answer=VALUES(answer),"
    "status=VALUES(status),category=VALUES(category),confidence=VALUES(confidence),"
    "sources=VALUES(sources),no_match_reason=VALUES(no_match_reason),"
    "retrieval_trace=VALUES(retrieval_trace),user_id=VALUES(user_id),"
    "conversation_id=VALUES(conversation_id),created_at=VALUES(created_at)"
)


def _sqlite_rows(db_path: str) -> list[sqlite3.Row]:
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    try:
        return c.execute(
            "SELECT * FROM question_records WHERE is_synthetic = 0"
        ).fetchall()
    finally:
        c.close()


def _normalize_created(raw) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw.split(".")[0].replace("T", " ")
    return str(raw)


def main() -> int:
    parser = argparse.ArgumentParser(description="SQLite 问答记录迁移到 MySQL")
    parser.add_argument("--db", default=settings.ANALYTICS_DB_PATH)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if not settings.MYSQL_ENABLED:
        logger.error("MYSQL_ENABLED=false，拒绝迁移")
        return 1

    rows = _sqlite_rows(args.db)
    logger.info("待迁移真实记录 | count={}", len(rows))
    if args.dry_run:
        return 0

    from src.infrastructure.repositories.mysql_question_repo import _conn

    conn = _conn()
    ok = skip = 0
    try:
        with conn.cursor() as cur:
            for r in rows:
                try:
                    cur.execute(_UPSERT, (
                        r["id"], r["question"], r["answer"], r["status"],
                        r["category"], r["confidence"], r["sources"],
                        r["no_match_reason"], r["retrieval_trace"],
                        r["sender_id"], r["conversation_id"],
                        _normalize_created(r["created_at"]),
                    ))
                    # 反馈需单独回填（不在主 upsert 列里，避免覆盖已回填反馈）
                    if r["feedback"]:
                        cur.execute(
                            "UPDATE qa_bot_record SET feedback=%s, feedback_reason=%s "
                            "WHERE record_id=%s",
                            (r["feedback"], r["feedback_reason"], r["id"]),
                        )
                    ok += 1
                except Exception as e:
                    skip += 1
                    logger.warning("跳过一条 | id={} | error={}",
                                   str(r["id"])[:8], str(e)[:60])
            cur.execute("SELECT COUNT(*) AS n FROM qa_bot_record")
            total = cur.fetchone()["n"]
    finally:
        conn.close()

    logger.info("迁移完成 | ok={} | skip={} | MySQL 总行数={}", ok, skip, total)
    return 0 if skip == 0 else 1


if __name__ == "__main__":
    sys.exit(main())

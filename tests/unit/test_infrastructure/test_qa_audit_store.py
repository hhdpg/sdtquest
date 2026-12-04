"""审核库写入 + 补推队列单元测试（不连真实 MySQL）。

写入是「后台线程 + 队列」异步模型；测试用 drain() 等待处理完。
"""

from unittest.mock import MagicMock, patch

import pytest

import src.infrastructure.qa_audit_store as mod


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(mod.settings, "MYSQL_ENABLED", True)
    monkeypatch.setattr(mod.settings, "MYSQL_HOST", "h")
    monkeypatch.setattr(mod.settings, "MYSQL_DATABASE", "d")
    monkeypatch.setattr(mod.settings, "MYSQL_OUTBOX_PATH", str(tmp_path / "o.db"))
    monkeypatch.setattr(mod.settings, "MYSQL_RECORD_TABLE", "qa_bot_record")
    s = mod.MySQLRecordStore()
    yield s
    # 关停 worker，避免线程泄漏到其他测试
    s._worker = None


def _fake_conn(execute_ret=1):
    cur = MagicMock()
    cur.execute = MagicMock(return_value=execute_ret)
    cur.__enter__ = MagicMock(return_value=cur)
    cur.__exit__ = MagicMock(return_value=False)
    conn = MagicMock()
    conn.cursor.return_value = cur
    conn.ping = MagicMock(return_value=None)
    conn.close = MagicMock()
    return conn, cur


class TestWrite:
    def test_save_question_ok(self, store):
        conn, cur = _fake_conn()
        with patch.object(mod, "_conn", return_value=conn):
            store.save_question({"record_id": "r1", "question": "q",
                                 "answer": "a", "created_at": "2026-01-01 00:00:00"})
            store.drain()
        assert store._outbox.count() == 0
        assert cur.execute.called
        sql = cur.execute.call_args.args[0]
        assert "INSERT INTO" in sql and "ON DUPLICATE KEY UPDATE" in sql

    def test_save_feedback_direct_update(self, store):
        conn, cur = _fake_conn(execute_ret=1)
        with patch.object(mod, "_conn", return_value=conn):
            store.save_feedback("r1", "useless", "内容不完整")
            store.drain()
        sql = cur.execute.call_args.args[0]
        assert sql.startswith("UPDATE") and "INSERT" not in sql
        assert store._outbox.count() == 0

    def test_write_failure_goes_outbox(self, store):
        def boom(*a, **k):
            raise RuntimeError("db down")
        with patch.object(mod, "_conn", boom):
            store.save_question({"record_id": "r2", "question": "q",
                                 "created_at": "2026-01-01 00:00:00"})
            store.drain()
        assert store._outbox.count() >= 1

    def test_non_blocking_submit(self, store):
        """submit 不阻塞：即使 MySQL 建连很慢，入队也立即返回。"""
        import time
        def slow_conn(*a, **k):
            time.sleep(0.5)
            raise RuntimeError("slow")
        with patch.object(mod, "_conn", slow_conn):
            t0 = time.time()
            store.save_question({"record_id": "r3", "question": "q",
                                 "created_at": "2026-01-01 00:00:00"})
            elapsed = time.time() - t0
        assert elapsed < 0.2  # 入队立即返回，不等建连
        store.drain(timeout=3)

    def test_disabled_noop(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mod.settings, "MYSQL_ENABLED", False)
        s = mod.MySQLRecordStore()
        s.save_question({"record_id": "x"})
        s.save_feedback("x", "useless")
        assert s.enabled is False


class TestOutboxFlush:
    def test_flush_retries_pending(self, store):
        def boom(*a, **k):
            raise RuntimeError("down")
        with patch.object(mod, "_conn", boom):
            store.save_question({"record_id": "r4", "question": "q",
                                 "created_at": "2026-01-01 00:00:00"})
            store.drain()
        assert store._outbox.count() >= 1

        conn, _ = _fake_conn()
        with patch.object(mod, "_conn", return_value=conn):
            n = store.flush_outbox()
        assert n >= 1
        assert store._outbox.count() == 0

    def test_flush_stops_when_still_down(self, store):
        def boom(*a, **k):
            raise RuntimeError("down")
        with patch.object(mod, "_conn", boom):
            store.save_question({"record_id": "r5", "question": "q",
                                 "created_at": "2026-01-01 00:00:00"})
            store.drain()
            n = store.flush_outbox()
        assert n == 0
        assert store._outbox.count() >= 1

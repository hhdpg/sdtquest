"""SQLite 问题仓储单元测试模块。

测试 SQLiteQuestionRepository 的 CRUD 操作。
"""

import json
from datetime import datetime

import pytest

from src.domain.enums import AnswerStatus, QuestionCategory
from src.domain.models import Answer, Question
from src.infrastructure.database import DatabaseManager
from src.infrastructure.repositories.question_repo import SQLiteQuestionRepository


@pytest.fixture
def db_and_repo(tmp_path):
    """创建数据库和仓储"""
    db_path = str(tmp_path / "test.db")
    # 重置单例以确保干净的测试环境
    DatabaseManager.reset()
    db = DatabaseManager(db_path=db_path)
    db.initialize_tables()
    repo = SQLiteQuestionRepository(db_manager=db)
    yield db, repo
    DatabaseManager.reset()


def make_question(
    qid: str = "q1",
    text: str = "测试问题",
    category: QuestionCategory = QuestionCategory.OPERATION_GUIDE,
    created_at: datetime | None = None,
) -> Question:
    """创建测试 Question"""
    return Question(
        id=qid,
        text=text,
        sender_id="user_test",
        conversation_id="conv_test",
        category=category,
        created_at=created_at or datetime.now(),
    )


def make_answer(
    aid: str = "q1",
    qid: str = "q1",
    status: AnswerStatus = AnswerStatus.SUCCESS,
    confidence: float = 0.8,
    category: QuestionCategory = QuestionCategory.OPERATION_GUIDE,
) -> Answer:
    """创建测试 Answer"""
    return Answer(
        id=aid,
        question_id=qid,
        text="这是回答",
        sources=["来源1"],
        confidence=confidence,
        status=status,
        category=category,
    )


class TestSQLiteQuestionRepoSave:
    """保存测试"""

    def test_save_success(self, db_and_repo):
        """测试成功保存"""
        db, repo = db_and_repo
        q = make_question()
        a = make_answer()

        repo.save(q, a)

        # 验证能查询到
        result = repo.find_by_id(a.id)
        assert result is not None
        saved_q, saved_a = result
        assert saved_q.text == "测试问题"
        assert saved_a.text == "这是回答"

    def test_save_multiple(self, db_and_repo):
        """测试保存多条"""
        db, repo = db_and_repo
        for i in range(3):
            repo.save(make_question(qid=f"q{i}"), make_answer(aid=f"q{i}", qid=f"q{i}"))

        records = repo.find_recent(days=1)
        assert len(records) == 3


class TestSQLiteQuestionRepoQuery:
    """查询测试"""

    def test_find_recent_empty(self, db_and_repo):
        """测试空库查询"""
        db, repo = db_and_repo
        records = repo.find_recent(days=7)
        assert records == []

    def test_find_recent_with_data(self, db_and_repo):
        """测试有数据时查询"""
        db, repo = db_and_repo
        repo.save(make_question(qid="q1"), make_answer(aid="q1"))
        records = repo.find_recent(days=1)
        assert len(records) == 1

    def test_find_unanswered(self, db_and_repo):
        """测试查询未回答问题"""
        db, repo = db_and_repo
        repo.save(make_question(qid="q1"), make_answer(aid="q1", status=AnswerStatus.SUCCESS))
        repo.save(make_question(qid="q2"), make_answer(aid="q2", status=AnswerStatus.NO_MATCH))
        repo.save(make_question(qid="q3"), make_answer(aid="q3", status=AnswerStatus.ERROR))

        unanswered = repo.find_unanswered(days=7)
        assert len(unanswered) == 2

    def test_count_by_category(self, db_and_repo):
        """测试按分类统计"""
        db, repo = db_and_repo
        repo.save(
            make_question(qid="q1", category=QuestionCategory.OPERATION_GUIDE),
            make_answer(aid="q1", category=QuestionCategory.OPERATION_GUIDE),
        )
        repo.save(
            make_question(qid="q2", category=QuestionCategory.OPERATION_GUIDE),
            make_answer(aid="q2", category=QuestionCategory.OPERATION_GUIDE),
        )
        repo.save(
            make_question(qid="q3", category=QuestionCategory.ANOMALY_TROUBLESHOOT),
            make_answer(aid="q3", category=QuestionCategory.ANOMALY_TROUBLESHOOT),
        )

        counts = repo.count_by_category(days=7)
        assert counts[QuestionCategory.OPERATION_GUIDE] == 2
        assert counts[QuestionCategory.ANOMALY_TROUBLESHOOT] == 1

    def test_get_top_questions(self, db_and_repo):
        """测试高频问题"""
        db, repo = db_and_repo
        # 保存相同问题多次
        for i in range(3):
            repo.save(make_question(qid=f"q{i}", text="相同问题"), make_answer(aid=f"q{i}"))
        repo.save(make_question(qid="q3", text="不同问题"), make_answer(aid="q3"))

        top = repo.get_top_questions(days=7, limit=5)
        assert len(top) == 2
        assert top[0][0] == "相同问题"
        assert top[0][1] == 3


class TestSQLiteQuestionRepoDailySummary:
    """每日汇总保存测试"""

    def test_save_daily_summary(self, db_and_repo):
        """测试保存每日汇总"""
        db, repo = db_and_repo
        today = datetime.now().strftime("%Y-%m-%d")

        repo.save_daily_summary(
            date_str=today,
            category="operation_guide",
            question_count=10,
            top_questions_json=json.dumps([{"question": "测试", "count": 5}]),
        )

        # 验证写入
        cursor = db.execute(
            "SELECT * FROM daily_summary WHERE date = ? AND category = ?",
            (today, "operation_guide"),
        )
        row = cursor.fetchone()
        assert row is not None
        assert row["question_count"] == 10

    def test_save_daily_summary_upsert(self, db_and_repo):
        """测试 UPSERT 幂等性"""
        db, repo = db_and_repo
        today = datetime.now().strftime("%Y-%m-%d")

        repo.save_daily_summary(today, "operation_guide", 10, "[]")
        repo.save_daily_summary(today, "operation_guide", 20, "[]")  # 覆盖

        cursor = db.execute(
            "SELECT question_count FROM daily_summary WHERE date = ? AND category = ?",
            (today, "operation_guide"),
        )
        row = cursor.fetchone()
        assert row["question_count"] == 20  # 应该是更新的值


class TestSQLiteQuestionRepoConversion:
    """数据转换测试"""

    def test_row_to_item_preserves_sources(self, db_and_repo):
        """测试保存和查询保留 sources"""
        db, repo = db_and_repo
        a = make_answer()
        a.sources = ["来源A", "来源B"]
        repo.save(make_question(qid="q1"), a)

        _, saved_a = repo.find_by_id("q1")
        assert saved_a.sources == ["来源A", "来源B"]

    def test_row_to_item_handles_unknown_category(self, db_and_repo):
        """测试未知分类不抛出异常"""
        db, repo = db_and_repo
        # 直接插入未知分类
        db.execute(
            """
            INSERT INTO question_records
            (id, question, answer, category, sender_id, conversation_id, confidence, status, sources, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "q_unknown", "问题", "回答", "unknown_category", "user",
                "conv", 0.5, "success", "[]", datetime.now().isoformat(),
            ),
        )
        db.commit()

        result = repo.find_by_id("q_unknown")
        # 应该返回 GENERAL 作为默认分类
        assert result is not None
        _, a = result
        assert a.category == QuestionCategory.GENERAL


class TestEvolutionColumns:
    """未命中分型与反馈字段"""

    def test_save_persists_retrieval_trace(self, db_and_repo):
        """分阶段 trace 要能落库并读回（诊断「卡在哪步丢」依赖它）"""
        db, repo = db_and_repo
        q = make_question(qid="qt1", text="怎么开单")
        ans = make_answer(aid="at1", qid="qt1")
        trace = {
            "dense": [["order-task-create", 0.53]],
            "rerank": [["order-task-create", 0.0, 0.53]],
            "status": "success",
        }
        ans = ans.model_copy(update={"retrieval_trace": trace})
        repo.save(q, ans)

        row = db.execute(
            "SELECT retrieval_trace FROM question_records WHERE id = ?", ("at1",)
        ).fetchone()
        assert row["retrieval_trace"] is not None
        assert json.loads(row["retrieval_trace"])["dense"][0][0] == "order-task-create"

    def test_save_persists_no_match_reason(self, db_and_repo):
        _, repo = db_and_repo
        q = make_question(qid="qe1", text="IP被拉黑")
        ans = make_answer(aid="ae1", qid="qe1", status=AnswerStatus.NO_MATCH)
        ans = ans.model_copy(update={"no_match_reason": "refusal"})
        repo.save(q, ans)
        assert repo.no_match_breakdown(days=7).get("refusal", 0) >= 1

    def test_set_feedback_and_list(self, db_and_repo):
        _, repo = db_and_repo
        q = make_question(qid="qe2", text="小程序登不上")
        ans = make_answer(aid="ae2", qid="qe2", status=AnswerStatus.NO_MATCH)
        ans = ans.model_copy(update={"no_match_reason": "gap"})
        repo.save(q, ans)
        assert repo.set_feedback("ae2", "resolved") is True
        items = repo.list_no_match(days=7)
        assert any(i.get("feedback") == "resolved" for i in items)

    def test_feedback_stats(self, db_and_repo):
        """真实反馈统计只计非合成数据，且区分 resolved/useless"""
        _, repo = db_and_repo
        for i, fb in enumerate([None, "resolved", "useless", "resolved"]):
            q = make_question(qid=f"fs{i}", text=f"问题{i}")
            ans = make_answer(aid=f"fsa{i}", qid=f"fs{i}", status=AnswerStatus.SUCCESS)
            repo.save(q, ans)
            if fb:
                repo.set_feedback(f"fsa{i}", fb)
        stats = repo.feedback_stats(days=7)
        assert stats["resolved"] == 2
        assert stats["useless"] == 1
        assert stats["with_feedback"] == 3
        assert stats["total"] == 4

    def test_find_latest_unresolved_within_3_days(self, db_and_repo):
        """反馈窗口放宽到 3 天：隔天仍能定位到最近提问"""
        _, repo = db_and_repo
        q = make_question(qid="qe6", text="隔天才反馈")
        ans = make_answer(aid="ae6", qid="qe6", status=AnswerStatus.SUCCESS)
        repo.save(q, ans)
        assert repo.find_latest_unresolved(q.sender_id) == "ae6"
        # 显式传 0 天应查不到（验证 days 参数生效）
        assert repo.find_latest_unresolved(q.sender_id, days=0) is None

    def test_find_latest_unresolved(self, db_and_repo):
        _, repo = db_and_repo
        q = make_question(qid="qe3", text="奇怪的报错")
        ans = make_answer(aid="ae3", qid="qe3", status=AnswerStatus.NO_MATCH)
        ans = ans.model_copy(update={"no_match_reason": "gap"})
        repo.save(q, ans)
        assert repo.find_latest_unresolved(q.sender_id) == "ae3"
        repo.set_feedback("ae3", "resolved")
        assert repo.find_latest_unresolved(q.sender_id) is None

    def test_find_latest_unresolved_covers_success(self, db_and_repo):
        """success 的回答也要能被反馈定位

        回归：反馈只查 NO_MATCH，导致「status=success 但答得没用」
        的问题永远落不了库，简陋回答无法被发现。
        """
        _, repo = db_and_repo
        q = make_question(qid="qe4", text="怎么下单")
        ans = make_answer(aid="ae4", qid="qe4", status=AnswerStatus.SUCCESS)
        repo.save(q, ans)

        assert repo.find_latest_unresolved(q.sender_id) == "ae4"

    def test_list_useless_feedback_includes_success(self, db_and_repo):
        """「没用」反馈清单要能带出 success 记录（供洞察报告发现简陋回答）"""
        _, repo = db_and_repo
        q = make_question(qid="qe5", text="怎么配置审批")
        ans = make_answer(aid="ae5", qid="qe5", status=AnswerStatus.SUCCESS)
        repo.save(q, ans)
        repo.set_feedback("ae5", "useless")

        items = repo.list_useless_feedback(days=7)

        assert any(i["question"] == "怎么配置审批" and i["status"] == "success"
                   for i in items)

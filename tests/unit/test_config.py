"""配置兼容单测（会话轮数口径）。"""

from src.config import Settings


def _settings(**kw) -> Settings:
    # 用 case_sensitive 配置类直接构造，避开 .env 干扰
    return Settings(_env_file=None, **kw)


def test_default_turns():
    s = _settings()
    assert s.effective_max_turns() == s.SESSION_MAX_TURNS


def test_legacy_key_kept_as_turns():
    """旧键 SESSION_MAX_HISTORY=10 在旧注释里就是 10 轮，不应折半成 5。"""
    s = _settings(SESSION_MAX_HISTORY=10)
    assert s.effective_max_turns() == 10


def test_legacy_key_small_still_valid():
    s = _settings(SESSION_MAX_HISTORY=1)
    assert s.effective_max_turns() == 1


def test_new_key_takes_effect(monkeypatch):
    # 本机 .env 残留旧键 SESSION_MAX_HISTORY，会盖过新键；显式清掉再验证新键
    monkeypatch.delenv("SESSION_MAX_HISTORY", raising=False)
    s = _settings(SESSION_MAX_TURNS=7, SESSION_CONTEXT_TURNS=3)
    assert s.effective_max_turns() == 7
    assert s.SESSION_CONTEXT_TURNS == 3

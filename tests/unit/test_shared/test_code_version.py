"""开发环境代码版本看门狗单测。

覆盖：指纹只随内容变化、语法检查、自动重启的开关条件。
"""

from pathlib import Path

from src.shared.code_version import (
    compute_code_version,
    restart_allowed,
    syntax_errors,
)


def _mk(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def test_version_stable_and_content_sensitive(tmp_path):
    _mk(tmp_path, "src/a.py", "x = 1\n")
    _mk(tmp_path, "config/retrieval.yaml", "k: 1\n")
    _mk(tmp_path, ".env", "APP_ENV=development\n")
    v1 = compute_code_version(tmp_path)
    assert len(v1) == 12
    # 内容不变（包括 touch 改 mtime）不得触发版本变化
    (tmp_path / "src/a.py").touch()
    assert compute_code_version(tmp_path) == v1
    # 改内容必须变化
    _mk(tmp_path, "src/a.py", "x = 2\n")
    assert compute_code_version(tmp_path) != v1


def test_version_ignores_unrelated_files(tmp_path):
    _mk(tmp_path, "src/a.py", "x = 1\n")
    _mk(tmp_path, "data/cards/x.yaml", "card_id: x\n")
    v1 = compute_code_version(tmp_path)
    _mk(tmp_path, "data/cards/y.yaml", "card_id: y\n")
    assert compute_code_version(tmp_path) == v1


def test_syntax_errors_reports_bad_file(tmp_path):
    _mk(tmp_path, "src/ok.py", "x = 1\n")
    _mk(tmp_path, "src/bad.py", "def f(:\n")
    errs = syntax_errors(tmp_path)
    assert len(errs) == 1
    assert errs[0].startswith("src/bad.py")


def test_syntax_errors_empty_when_clean(tmp_path):
    _mk(tmp_path, "src/ok.py", "def f():\n    return 1\n")
    assert syntax_errors(tmp_path) == []


def test_restart_allowed_matrix():
    # 开发 + 未开 reload + 非 pytest + 开关开 → 允许
    assert restart_allowed("development", ["uvicorn"], False, True)
    # 已有 --reload 时不重复接管
    assert not restart_allowed("development", ["uvicorn", "--reload"], False, True)
    # 生产绝不自动重启
    assert not restart_allowed("production", ["uvicorn"], False, True)
    # pytest 内不重启
    assert not restart_allowed("development", ["pytest"], True, True)
    # 开关关闭
    assert not restart_allowed("development", ["uvicorn"], False, False)


def test_exec_self_uses_interpreter_for_py_script(monkeypatch):
    """argv[0] 是不可执行 .py 时（python -m 场景）要用解释器重新执行。"""
    import sys
    from src.shared import code_version

    calls = {}
    monkeypatch.setattr(sys, "argv", ["/p/src/main.py", "--port", "8010"])
    monkeypatch.setattr(code_version.os, "execv",
                        lambda path, argv: calls.update(path=path, argv=argv))
    code_version._exec_self()
    assert calls["path"] == sys.executable
    assert calls["argv"][0] == sys.executable
    assert calls["argv"][1] == "/p/src/main.py"


def test_exec_self_runs_uv_launcher_directly(monkeypatch):
    """`uv run uvicorn ...` 的 argv[0] 是可执行文件，原样 exec。"""
    import sys
    from src.shared import code_version

    calls = {}
    monkeypatch.setattr(sys, "argv", ["/opt/homebrew/bin/uv", "run", "uvicorn"])
    monkeypatch.setattr(code_version.os, "execv",
                        lambda path, argv: calls.update(path=path, argv=argv))
    code_version._exec_self()
    assert calls["path"] == "/opt/homebrew/bin/uv"
    assert calls["argv"] == sys.argv

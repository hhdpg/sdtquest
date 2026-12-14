"""代码版本指纹与开发环境自动重启。

为什么需要
----------
开发机常把服务跑在后台（`make run` 或手工 uvicorn），改完 Python 代码后
进程里仍是旧模块：面板变成「新前端 + 旧后端」，接口少字段却看起来像数据
问题，排查成本很高。这里提供两件事：

- `compute_code_version`：源码/配置的内容指纹，启动时记录、对外展示；
- `watch_and_restart`：开发环境定时比对指纹，代码变了就原地重启进程。

安全边界
--------
只在 `APP_ENV=development`、没有启用 uvicorn `--reload`、且不在 pytest 内
生效；生产环境绝不自动重启。重启前先做语法检查——代码有语法错误时保持
旧进程继续服务，避免「一保存就把服务改死」。

指纹用文件内容哈希而不是 mtime：编辑器重写文件会改 mtime，但内容相同时
不应触发重启；内容哈希也不会受 `touch`、文件系统时间精度影响。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import sys
from pathlib import Path

from loguru import logger


def _source_files(root: Path) -> list[Path]:
    """参与版本指纹的文件：src 源码 + config 配置 + .env。"""
    files: list[Path] = []
    src = root / "src"
    if src.is_dir():
        files.extend(sorted(src.rglob("*.py")))
    cfg = root / "config"
    if cfg.is_dir():
        files.extend(sorted(cfg.rglob("*.yaml")))
        files.extend(sorted(cfg.rglob("*.yml")))
    env = root / ".env"
    if env.is_file():
        files.append(env)
    return files


def compute_code_version(root: str | Path = ".") -> str:
    """
    计算代码版本指纹（12 位）。

    Args:
        root: 项目根目录

    Returns:
        内容哈希前缀；目录不存在时返回空串
    """
    base = Path(root)
    h = hashlib.sha256()
    for p in _source_files(base):
        try:
            data = p.read_bytes()
        except OSError:
            continue
        h.update(str(p.relative_to(base)).encode("utf-8"))
        h.update(b"\0")
        h.update(data)
        h.update(b"\0")
    return h.hexdigest()[:12]


def syntax_errors(root: str | Path = ".") -> list[str]:
    """
    编译检查全部源码，返回语法错误（供重启前兜底）。

    Args:
        root: 项目根目录

    Returns:
        ["相对路径: 错误摘要", ...]；空列表表示语法正常
    """
    base = Path(root)
    src = base / "src"
    errors: list[str] = []
    if not src.is_dir():
        return errors
    for p in sorted(src.rglob("*.py")):
        try:
            code = p.read_text(encoding="utf-8")
            compile(code, str(p), "exec")
        except SyntaxError as e:
            errors.append(f"{p.relative_to(base)}:{e.lineno} {e.msg}")
        except OSError:
            continue
    return errors


def restart_allowed(app_env: str, argv: list[str], under_pytest: bool, enabled: bool) -> bool:
    """
    是否允许自动重启（纯函数，便于单测）。

    Args:
        app_env: 运行环境（development / production）
        argv: 进程参数（含 --reload 时说明已有重载器）
        under_pytest: 是否在 pytest 内
        enabled: 配置开关

    Returns:
        True 表示可以自动重启
    """
    if not enabled or under_pytest:
        return False
    if (app_env or "").strip().lower() != "development":
        return False
    return "--reload" not in argv


def should_auto_restart() -> bool:
    """按当前进程实际状态判定是否启用看门狗。"""
    from src.config import settings

    return restart_allowed(
        app_env=settings.APP_ENV,
        argv=sys.argv,
        under_pytest=bool(os.environ.get("PYTEST_CURRENT_TEST")),
        enabled=settings.APP_AUTO_RESTART,
    )


async def watch_and_restart(
    root: str | Path = ".",
    interval: float = 3.0,
    debounce: float = 2.0,
) -> None:
    """
    定时比对代码指纹，变更后在语法检查通过时原地重启进程。

    重启用 `os.execvp` 复用启动命令：进程镜像整体替换，端口由新进程重新
    绑定（Python 的 fd 默认不可继承，旧监听不会残留占位）。

    Args:
        root: 项目根目录
        interval: 轮询间隔（秒）
        debounce: 检测到变更后的等待时间，让编辑器把一批文件写完
    """
    root = Path(root)
    baseline = compute_code_version(root)
    while True:
        await asyncio.sleep(interval)
        current = compute_code_version(root)
        if current == baseline:
            continue
        await asyncio.sleep(debounce)
        current = compute_code_version(root)
        if current == baseline:
            continue  # 编辑器临时文件写完又还原，不重启
        errors = syntax_errors(root)
        if errors:
            logger.error(
                "检测到代码变更但存在语法错误，跳过自动重启 | first={} | version={}",
                errors[0], current,
            )
            baseline = current  # 避免每条轮询重复报同一个错
            continue
        logger.warning(
            "检测到代码变更，开发环境自动重启 | old={} | new={} | cmd={}",
            baseline, current, " ".join(sys.argv[:3]),
        )
        try:
            _exec_self()
        except OSError as e:  # 极少见：argv[0] 不可执行
            logger.error("自动重启失败，继续运行旧进程 | error={}", e)
            baseline = current
            return


def _exec_self() -> None:
    """
    用当前启动命令替换进程镜像。

    `uv run uvicorn ...` 的 argv[0] 是可执行脚本，直接 exec；
    `python -m src.main` 的 argv[0] 是不可执行的 .py 路径，改用解释器执行。
    """
    argv0 = sys.argv[0] or ""
    if os.sep in argv0 and argv0.endswith(".py"):
        os.execv(sys.executable, [sys.executable, *sys.argv])
    elif os.sep in argv0:
        os.execv(argv0, sys.argv)
    else:
        os.execvp(argv0, sys.argv)


# ── 启动快照（供 /health 与面板展示）────────────────
_STARTED: dict[str, object] = {}


def mark_started(root: str | Path = ".") -> dict[str, object]:
    """
    记录本次启动的代码版本与时间（幂等，仅首次生效）。

    Args:
        root: 项目根目录

    Returns:
        {version, started_at, started_ms, auto_restart}
    """
    if _STARTED:
        return _STARTED
    from datetime import datetime

    now = datetime.now()
    _STARTED.update({
        "version": compute_code_version(root),
        "started_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "started_ms": int(now.timestamp() * 1000),
        "auto_restart": should_auto_restart(),
    })
    return _STARTED


def get_started() -> dict[str, object]:
    """读取启动快照；未初始化时返回空 dict。"""
    return dict(_STARTED)

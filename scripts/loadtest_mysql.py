#!/usr/bin/env python3
"""QUESTION_SOURCE=mysql 真实压测：并发 20，测首请求与 P95 延迟。

真实起 uvicorn（mysql 读源），等端口就绪 + 预热完成，然后：
  1. 首请求：单独打一次，记录建连后首调用延迟
  2. 并发 20：对 3 个 analytics 接口各发 20 个并发请求，统计 P50/P95/P99

用法:
    uv run scripts/loadtest_mysql.py --port 8020 --concurrency 20 --repeat 5
"""

import argparse
import asyncio
import statistics
import subprocess
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent.parent))

ENDPOINTS = [
    "/api/analytics/summary?days=7",
    "/api/analytics/top-questions?days=7&limit=10",
    "/api/analytics/unanswered?days=7&limit=20",
]


def _wait_ready(port: int, timeout: float = 90.0) -> bool:
    """等端口 LISTEN 且预热完成（日志出现『预热完成』）。"""
    import socket

    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            time.sleep(0.5)
    return False


def _pct(vals: list[float], q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    if len(s) == 1:
        return s[0]
    pos = (len(s) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


async def _one(client: httpx.AsyncClient, url: str) -> tuple[float, int]:
    t0 = time.perf_counter()
    try:
        r = await client.get(url)
        return time.perf_counter() - t0, r.status_code
    except Exception:
        return time.perf_counter() - t0, -1


async def _run_rounds(base: str, concurrency: int, repeat: int) -> tuple[list[float], dict]:
    """每轮：对全部接口各发 concurrency 个并发，重复 repeat 轮。"""
    lat: list[float] = []
    codes: dict[int, int] = {}
    async with httpx.AsyncClient(timeout=60.0) as client:
        for r in range(repeat):
            tasks = []
            for ep in ENDPOINTS:
                for _ in range(concurrency):
                    tasks.append(_one(client, base + ep))
            for dt, code in await asyncio.gather(*tasks):
                lat.append(dt)
                codes[code] = codes.get(code, 0) + 1
            print(f"  轮 {r + 1}/{repeat} 完成 | 累计 {len(lat)} 请求")
    return lat, codes


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8020)
    ap.add_argument("--concurrency", type=int, default=20)
    ap.add_argument("--repeat", type=int, default=5)
    args = ap.parse_args()

    env_cmd = [
        "uv", "run", "uvicorn", "src.main:create_app", "--factory",
        "--host", "127.0.0.1", "--port", str(args.port),
    ]
    import os

    env = dict(os.environ, QUESTION_SOURCE="mysql")
    log_path = Path(f"/tmp/loadtest_{args.port}.log")
    log_f = open(log_path, "w")
    proc = subprocess.Popen(env_cmd, env=env, stdout=log_f, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{args.port}"

    try:
        print(f"启动服务（mysql 读源，端口 {args.port}）...")
        if not _wait_ready(args.port):
            print("❌ 服务未在超时内就绪")
            return 1
        # 等预热完成（日志标记）
        for _ in range(60):
            if "预热完成" in log_path.read_text(errors="ignore"):
                break
            time.sleep(0.5)
        print("就绪。\n")

        # ① 首请求
        with httpx.Client(timeout=60) as c:
            t0 = time.perf_counter()
            resp = c.get(base + ENDPOINTS[0])
            first = time.perf_counter() - t0
        print(f"【首请求】{ENDPOINTS[0]}")
        print(f"  延迟={first:.3f}s | status={resp.status_code}\n")

        # ② 并发压测
        print(f"【并发压测】并发={args.concurrency} × 接口{len(ENDPOINTS)} × {args.repeat}轮")
        lat, codes = asyncio.run(_run_rounds(base, args.concurrency, args.repeat))
        n = len(lat)
        print(f"\n  请求总数: {n} | 状态码分布: {codes}")
        print(f"  P50={_pct(lat,0.5):.3f}s  P95={_pct(lat,0.95):.3f}s  "
              f"P99={_pct(lat,0.99):.3f}s")
        print(f"  mean={statistics.mean(lat):.3f}s  max={max(lat):.3f}s")
        err = sum(v for k, v in codes.items() if k != 200)
        print(f"  错误数: {err}")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_f.close()
        print(f"\n服务已停，日志: {log_path}")


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""并行版全量自检：与 run_tests.sh 同一份套件清单、同样的判定。

为什么需要它：run_tests.sh 是串行跑 80 个套件，每个套件都要独立启动
Python 并导入框架，单版本约 5 分钟、四版本矩阵约 19 分钟；但 80 个套件
彼此不共享状态（唯一的公共目录 /tmp/itest 已由各测试按 ACCEL_TEST_TMP
隔离），完全可以并行。本脚本只改变**调度方式**，不删减任何套件：
  · 仍从 run_tests.sh 解析完整清单（漏引用仍报错）；
  · 每个套件独立临时 cwd + ACCEL_TEST_TMP，互不污染；
  · 逐条保留通过/失败/跳过语义，任何失败都退出非零。

用法：
    KIRA_FW=/path/to/KiraAI python3 run_tests_fast.py
    ACCEL_TEST_JOBS=8 KIRA_FW=... python3 run_tests_fast.py
"""
from __future__ import annotations

import concurrent.futures
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RUNNER = ROOT / "run_tests.sh"
TEST_TIMEOUT = 240


def load_cases():
    text = RUNNER.read_text(encoding="utf-8")
    cases = re.findall(r'^\s*run\s+"([^"]+)"\s+(\S+)', text, re.M)
    listed = {Path(f).name for _, f in cases}
    missing = []
    for p in sorted((ROOT / "tests").glob("test_*.py")) + sorted(
        (ROOT / "tests").glob("test_*.js")
    ):
        if p.name not in listed:
            missing.append(p.name)
    return cases, missing


def run_one(idx, name, rel):
    path = ROOT / rel
    if not path.exists():
        return {
            "idx": idx, "name": name, "file": rel, "status": "fail",
            "rc": 127, "seconds": 0.0, "output": f"测试文件不存在: {rel}",
        }
    root = tempfile.mkdtemp(prefix="accel_fast_")
    try:
        # 框架日志写 <cwd>/data/log.log；给每个套件独立 cwd/data。
        (Path(root) / "data").mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["ACCEL_TEST_TMP"] = str(Path(root) / "itest")
        env.setdefault("PYTHONUNBUFFERED", "1")
        runtime = "node" if rel.endswith(".js") else "python3"
        started = time.perf_counter()
        try:
            proc = subprocess.run(
                ["timeout", "-k", "5", str(TEST_TIMEOUT), runtime, str(path)],
                cwd=root,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
            )
            rc = proc.returncode
            out = proc.stdout or ""
        except Exception as exc:  # noqa: BLE001
            rc = 1
            out = f"运行器异常: {type(exc).__name__}: {exc}"
        elapsed = time.perf_counter() - started
        skipped = "[SKIP]" in out
        status = "skip" if skipped and rc == 0 else ("pass" if rc == 0 else "fail")
        return {
            "idx": idx, "name": name, "file": rel, "status": status,
            "rc": rc, "seconds": elapsed, "output": out,
        }
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main():
    cases, missing = load_cases()
    jobs = int(os.environ.get("ACCEL_TEST_JOBS", "0") or "0")
    if jobs <= 0:
        jobs = min(8, os.cpu_count() or 4)
    print("════ KiraAI 提速器 · 并行全量自检 ════")
    print(f"套件 {len(cases)} 个 · 并发 {jobs} · KIRA_FW={os.environ.get('KIRA_FW', '(未设)')}")
    t0 = time.perf_counter()
    results = [None] * len(cases)
    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
        futs = [pool.submit(run_one, i, n, f) for i, (n, f) in enumerate(cases)]
        for fut in concurrent.futures.as_completed(futs):
            r = fut.result()
            results[r["idx"]] = r
            # 完成一条打一条，长跑时也能看见进展（顺序不影响判定）
            mark = {"pass": "✅", "skip": "⏭ ", "fail": "❌"}[r["status"]]
            suffix = " [SKIP]" if r["status"] == "skip" else ""
            print(f"{mark} {r['name']} ({r['seconds']:.1f}s){suffix}", flush=True)

    fail = 0
    skipped = []
    for r in results:
        if r["status"] == "skip":
            skipped.append(r["name"])
        if r["status"] == "fail":
            fail += 1
            print(f"\n──── {r['name']} 失败（{r['file']}）────")
            lines = r["output"].splitlines()
            bad = [ln for ln in lines if ln.startswith("  ✗")]
            if bad:
                print("   ── 未通过的断言 ──")
                for ln in bad[:12]:
                    print("   " + ln)
            print("   ── 末尾输出 ──")
            for ln in lines[-12:]:
                print("   " + ln)

    if missing:
        fail += 1
        print(f"❌ 有测试文件没被 run_tests.sh 引用: {' '.join(missing)}")
    print("\n════════════════════════════")
    if skipped:
        print("⏭  跳过: " + " ".join(skipped))
        print("   （需要 KiraAI 框架源码；设 KIRA_FW=/path/to/KiraAI 后重跑）")
    print(f"总耗时 {time.perf_counter() - t0:.1f}s")
    if fail:
        print(f"❌ {fail} 个套件失败")
        raise SystemExit(1)
    print("🎉 全部通过")


if __name__ == "__main__":
    main()

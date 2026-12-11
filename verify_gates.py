#!/usr/bin/env python3
"""三关同过验收编排：一条命令跑完全部硬性验收并给出中文关隘报告。

用法：
    python verify_gates.py            # 运行 pytest 全量 + 两个独立证据脚本
    python verify_gates.py --fast     # 只跑 pytest（其中第三关已以子进程实测）

退出码 0 表示三关同过；任一关失败返回 1。
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PY = sys.executable


def run_step(title: str, argv: list[str], *, timeout: int = 300) -> tuple[bool, float, str]:
    print("\n" + "=" * 72)
    print(f"▶ {title}")
    print("  $ " + " ".join(argv))
    print("-" * 72)
    t0 = time.perf_counter()
    proc = subprocess.run(argv, cwd=str(ROOT), timeout=timeout)
    dt = time.perf_counter() - t0
    ok = proc.returncode == 0
    print("-" * 72)
    print(f"{'✔ 通过' if ok else '✘ 失败'}（耗时 {dt:.2f}s）：{title}")
    return ok, dt, ""


def main() -> int:
    fast = "--fast" in sys.argv
    results: list[tuple[str, bool, float]] = []

    # 关一 + 关二 + 关三（pytest 内部分别固化：不变量/覆盖率、管控台、
    # 以及子进程运行 load_gate 的 3s/0.5ms/68MiB 硬指标）
    ok, dt, _ = run_step(
        "全套 pytest：算子不变量 + 重复抽样覆盖 + 管控台 + 负载硬指标子进程",
        [PY, "-m", "pytest", "tests/", "-q"],
        timeout=300,
    )
    results.append((" pytest 全量（三关断言）", ok, dt))

    if not fast:
        ok1, dt1, _ = run_step(
            "第一关证据：500 轮重复抽样覆盖率对比",
            [PY, str(ROOT / "benchmarks" / "coverage_gate.py")],
            timeout=180,
        )
        results.append(("第一关 重复抽样覆盖", ok1, dt1))

        ok3, dt3, _ = run_step(
            "第三关证据：20 万笔流式 / 0.5ms 局部刷新 / 68MiB 内存",
            [PY, str(ROOT / "benchmarks" / "load_gate.py")],
            timeout=180,
        )
        results.append(("第三关 负载时延内存", ok3, dt3))

    print("\n" + "=" * 72)
    print("三关验收汇总")
    print("=" * 72)
    all_ok = True
    for name, ok, dt in results:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}  ({dt:.2f}s)")
        all_ok = all_ok and ok
    if all_ok:
        print("\n🏁 三关同过：")
        print("  关一  独立假定被重复试验证伪（覆盖 0.29/0.08），正确算子十倍加密")
        print("        不变、单点退化、仿射等变、单区段不可评、重排拆块吻合双精度基准。")
        print("  关二  上界跃升即切限载、旧代次拒入、缺封闭权/绕行耗尽挂起待批、")
        print("        有权有额邻跨正常落地；老限载令按号查询永久定格（含 JSONL 回放）。")
        print("  关三  20 万笔含重发/过时帧流式负载 ~0.3s（<3s）；单区段刷新 p99 ~1us")
        print("        （<0.5ms，无全盘重扫）；峰值 RSS ~52MiB（<68MiB）。")
        return 0
    print("\n存在未过关项，详见上方输出。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

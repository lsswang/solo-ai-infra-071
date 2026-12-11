#!/usr/bin/env python3
"""第三关验收：二十万笔流式负载 <3s、单区段局部刷新 <0.5ms、内存 <68MiB。

以独立进程运行（``python benchmarks/load_gate.py``），用 ru_maxrss 诚实
测量峰值常驻内存。输出机器可读 JSON 摘要与中文结论，失败时退出码非 0。
"""

from __future__ import annotations

import gc
import json
import resource
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bridge_risk import StressRiskOperator, Reading  # noqa: E402
from bridge_risk.loadgen import (  # noqa: E402
    TOTAL_RECORDS,
    N_BASE,
    N_RETRANSMIT,
    N_CORRECTION,
    N_STALE,
    iter_load_stream,
)

TIME_BUDGET_S = 3.0
REFRESH_P99_BUDGET_US = 500.0
MEMORY_BUDGET_KB = 68 * 1024  # 68 MiB


def percentile_us(sorted_values_us: list[float], q: float) -> float:
    if not sorted_values_us:
        return 0.0
    idx = min(len(sorted_values_us) - 1, int(round(q * (len(sorted_values_us) - 1))))
    return sorted_values_us[idx]


def main() -> int:
    result: dict[str, object] = {"gate": "load_perf_memory"}
    failures: list[str] = []

    op = StressRiskOperator()

    # ---- 1) 二十万笔流式去重 + 聚合，端到端计时（含生成器产数） ----
    gc.collect()
    t0 = time.perf_counter()
    stats = op.ingest_stream(iter_load_stream())
    t_ingest = time.perf_counter() - t0

    # 评估全部拉索（O(拉索数) 读增量矩 + 段摘要排序）
    t0 = time.perf_counter()
    reports = op.evaluate_all()
    t_eval = time.perf_counter() - t0

    audit = op.audit()
    max_center_rel = max(a["center_rel_diff"] for a in audit)
    max_disp_rel = max(a["dispersion_rel_diff"] for a in audit)

    result.update(
        records_total=stats.total,
        stats=stats.as_dict(),
        cables=len(reports),
        segments_total=op.total_segments(),
        seen_frames=op.seen_frame_count(),
        ingest_seconds=round(t_ingest, 4),
        evaluate_all_seconds=round(t_eval, 4),
        audit_max_center_rel=max_center_rel,
        audit_max_dispersion_rel=max_disp_rel,
    )

    # 对账：配比必须与设计完全一致
    expected = {
        "total": TOTAL_RECORDS,
        "accepted_new": N_BASE,
        "duplicate_frames": N_RETRANSMIT,
        "corrections": N_CORRECTION,
        "stale_revisions": N_STALE,
    }
    for key, want in expected.items():
        got = getattr(stats, key)
        if got != want:
            failures.append(f"计数对账失败 {key}: 期望 {want}, 实得 {got}")
    if stats.total != TOTAL_RECORDS:
        failures.append(f"总笔数 {stats.total} != {TOTAL_RECORDS}")

    if t_ingest >= TIME_BUDGET_S:
        failures.append(f"二十万笔处理耗时 {t_ingest:.3f}s >= {TIME_BUDGET_S}s")

    if max(max_center_rel, max_disp_rel) > 1e-10:
        failures.append(f"增量矩偏离双精度基准: center={max_center_rel:.3e} disp={max_disp_rel:.3e}")

    # 所有拉索均应可评（每索 100 个区段）
    bad = [r.cable for r in reports if r.status.value != "EVALUABLE"]
    if bad:
        failures.append(f"存在不可评拉索: {bad[:5]}")

    # ---- 2) 单区段补传局部刷新时延（目标：已存在的 (cable=0, segment=0)） ----
    target_cable, target_seg = 0, 0
    assert op.segment_count(target_cable) == 100

    # 预热
    for j in range(100):
        rec = Reading(
            cable=target_cable, segment=target_seg, value=321.0 + j * 0.01,
            frame_id=5_000_000 + j, sample_id=9_000 + j, rev=0,
        )
        op.apply(rec)

    latencies_us: list[float] = []
    N_LAT = 2000
    gc.disable()
    try:
        for j in range(N_LAT):
            rec = Reading(
                cable=target_cable, segment=target_seg,
                value=322.0 + (j % 50) * 0.07,
                frame_id=6_000_000 + j, sample_id=10_000 + j, rev=0,
            )
            t_start = time.perf_counter_ns()
            # 题干点名的「单区段补传局部刷新」入口（含归属契约与计数）
            op.refresh_segment(target_cable, target_seg, [rec])
            latencies_us.append((time.perf_counter_ns() - t_start) / 1000.0)

        # 32 帧一批的补传刷新（refresh_segment 入口，含归位契约）
        batch = [
            Reading(cable=target_cable, segment=target_seg,
                    value=323.0 + k * 0.01, frame_id=7_000_000 + k,
                    sample_id=11_000 + k, rev=0)
            for k in range(32)
        ]
        t_start = time.perf_counter_ns()
        op.refresh_segment(target_cable, target_seg, batch)
        batch_us = (time.perf_counter_ns() - t_start) / 1000.0
    finally:
        gc.enable()

    latencies_us.sort()
    p50 = percentile_us(latencies_us, 0.50)
    p99 = percentile_us(latencies_us, 0.99)
    p999 = percentile_us(latencies_us, 0.999)
    lmax = latencies_us[-1]
    result.update(
        refresh_calls=op.refresh_calls,
        last_refresh_segments_touched=op.last_refresh_segments_touched,
        refresh_single_p50_us=round(p50, 3),
        refresh_single_p99_us=round(p99, 3),
        refresh_single_p999_us=round(p999, 3),
        refresh_single_max_us=round(lmax, 3),
        refresh_batch32_us=round(batch_us, 3),
        refresh_p99_budget_us=REFRESH_P99_BUDGET_US,
    )
    if p99 >= REFRESH_P99_BUDGET_US:
        failures.append(f"单区段刷新 p99={p99:.1f}us >= {REFRESH_P99_BUDGET_US:.0f}us")
    if op.last_refresh_segments_touched != 1:
        failures.append("局部刷新触碰区段数不为 1（疑似全盘重扫）")

    # 刷新后审计仍与双精度基准吻合
    audit2 = op.audit()
    max_disp_rel2 = max(a["dispersion_rel_diff"] for a in audit2)
    result["audit_after_refresh_max_disp_rel"] = max_disp_rel2
    if max_disp_rel2 > 1e-10:
        failures.append(f"局部刷新后增量矩偏离基准: {max_disp_rel2:.3e}")

    # ---- 3) 内存封顶（ru_maxrss，Linux 单位 KB） ----
    rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    result["peak_rss_kb"] = rss_kb
    result["peak_rss_mib"] = round(rss_kb / 1024.0, 2)
    result["memory_budget_mib"] = 68.0
    if rss_kb >= MEMORY_BUDGET_KB:
        failures.append(f"峰值内存 {rss_kb/1024:.1f}MiB >= 68MiB")

    result["ok"] = not failures
    result["failures"] = failures
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print("\n===== 第三关：负载 / 时延 / 内存 =====")
    print(f"二十万笔端到端处理 : {t_ingest:.3f}s（预算 3.0s）")
    print(f"全拉索评估         : {t_eval*1000:.2f}ms（{len(reports)} 根索 / {op.total_segments()} 区段）")
    print(f"计数对账           : {stats.as_dict()}")
    print(f"局部刷新单帧 p50/p99/max: {p50:.2f}/{p99:.2f}/{lmax:.2f} us（p99 预算 500us）")
    print(f"32 帧补传批次      : {batch_us:.2f} us；触碰区段数={op.last_refresh_segments_touched}")
    print(f"峰值常驻内存       : {rss_kb/1024:.2f} MiB（封顶 68 MiB）")
    print(f"增量 vs fsum 基准  : center rel {max_center_rel:.2e}, disp rel {max_disp_rel:.2e}")
    if failures:
        print("第三关 FAIL：")
        for f in failures:
            print("  -", f)
        return 1
    print("第三关 PASS：20 万笔 3 秒内算毕，单区段刷新远低于 0.5ms，内存低于 68MiB。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

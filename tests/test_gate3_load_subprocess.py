"""第三关：以独立子进程运行二十万笔负载验收（诚实测量峰值内存）。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "benchmarks" / "load_gate.py"


def test_load_gate_200k_latency_memory():
    proc = subprocess.run(
        [sys.executable, str(GATE)],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=str(ROOT),
    )
    assert proc.returncode == 0, f"load_gate 失败:\n{proc.stdout}\n{proc.stderr}"

    start = proc.stdout.index("{")
    data, _ = json.JSONDecoder().raw_decode(proc.stdout[start:])
    assert data["ok"] is True, data.get("failures")
    assert data["records_total"] == 200_000
    assert data["stats"]["accepted_new"] == 160_000
    assert data["stats"]["duplicate_frames"] == 24_000
    assert data["stats"]["corrections"] == 12_000
    assert data["stats"]["stale_revisions"] == 4_000
    assert data["ingest_seconds"] < 3.0
    assert data["refresh_single_p99_us"] < 500.0
    assert data["last_refresh_segments_touched"] == 1
    assert data["peak_rss_kb"] < 68 * 1024
    assert data["audit_max_dispersion_rel"] < 1e-10

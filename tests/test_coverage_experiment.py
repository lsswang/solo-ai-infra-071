"""第一关（重复抽样部分）：把覆盖率实验固化为 pytest 断言。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "coverage_gate", ROOT / "benchmarks" / "coverage_gate.py"
)
coverage_gate = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(coverage_gate)


def test_repeated_sampling_proves_independent_assumption_fails():
    s = coverage_gate.run(trials=400)
    # 正确区段口径：覆盖率回到名义水平（z、K=12 下约 0.93）
    assert s["coverage_correct_base"] >= 0.88
    assert s["coverage_correct_encrypted"] >= 0.88
    # 旧独立假定严重欠覆盖，加密后崩塌
    assert s["coverage_naive_base"] <= 0.60
    assert s["coverage_naive_encrypted"] <= 0.30
    # 独立假定把误差带压窄数倍；加密后差距更大
    assert s["median_bandwidth_ratio_base"] >= 3.5
    assert s["median_bandwidth_ratio_encrypted"] >= 10.0
    # 旧口径十加密带宽收缩 ≈ √10
    assert 2.9 <= s["median_naive_band_shrink_10x"] <= 3.5
    # 正确算子十倍加密离散度不变
    assert s["median_dispersion_change_encrypted"] <= 1e-6

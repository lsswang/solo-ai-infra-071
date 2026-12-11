#!/usr/bin/env python3
"""第一关证据：重复抽样坐实「独立假定」低估离散度、加密连采虚伪收窄误差带。

每轮从分层生成模型抽取：K 个独立荷载区段，区段效应 N(mu0, sigma_b)；
每区段 n 个高频连采读数（含区段内噪声）。分别用：

* 正确算子：以区段均值为独立单位（经 StressRiskOperator 实跑）；
* 旧口径：把全部瞬时读数当独立样本，mean ± z·s/√N；
* 加密十副本：同一批连采读数逐点复制 10 份（新采样点号/帧号），
  观察旧口径带宽按 √10 虚伪收缩，而正确算子离散度不变。

断言（固定种子，阈值留足统计余量）：
正确区间覆盖率 ≈ 名义 95%（≥0.88）；旧口径基础覆盖率 ≤0.60、
加密后 ≤0.30；正确标准误相对旧口径中位低估倍数 ≥3；
加密前后算子离散度相对偏差 ≤1e-6。
"""

from __future__ import annotations

import math
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bridge_risk import StressRiskOperator, Reading  # noqa: E402
from bridge_risk.stats import Z95_TWO_SIDED  # noqa: E402

TRIALS = 500
K_SEGMENTS = 12
N_HF = 24
MULT = 10
MU0 = 300.0
SIGMA_B = 15.0   # 区段间真实起伏
SIGMA_W = 3.0    # 区段内高频噪声


def _naive_interval(values: list[float]) -> tuple[float, float, float]:
    n = len(values)
    m = math.fsum(values) / n
    sd = math.sqrt(math.fsum((x - m) ** 2 for x in values) / (n - 1))
    half = Z95_TWO_SIDED * sd / math.sqrt(n)
    return m, sd, half


def run(seed: int = 20261211, trials: int = TRIALS) -> dict:
    rng = random.Random(seed)
    cov_correct_base = 0
    cov_correct_enc = 0
    cov_naive_base = 0
    cov_naive_enc = 0
    width_ratio_base: list[float] = []
    width_ratio_enc: list[float] = []
    se_underestimate_base: list[float] = []
    disp_ratio_enc_base: list[float] = []
    naive_width_shrink: list[float] = []
    correct_width_base: list[float] = []

    for _ in range(trials):
        thetas = [MU0 + rng.gauss(0.0, SIGMA_B) for _ in range(K_SEGMENTS)]
        segment_values: list[list[float]] = [
            [theta + rng.gauss(0.0, SIGMA_W) for _ in range(N_HF)]
            for theta in thetas
        ]

        # ---- 正确算子（基础密度） ----
        op_b = StressRiskOperator()
        fid = 0
        for s, vals in enumerate(segment_values):
            for k, v in enumerate(vals):
                fid += 1
                op_b.apply(Reading(cable="C", segment=s, value=v,
                                   frame_id=fid, sample_id=k, rev=0))
        rb = op_b.evaluate("C")
        lo_b = rb.center - Z95_TWO_SIDED * rb.standard_error
        hi_b = rb.ci_upper  # center + z*SE
        cov_correct_base += int(lo_b <= MU0 <= hi_b)
        correct_half_b = Z95_TWO_SIDED * rb.standard_error
        correct_width_base.append(correct_half_b)

        # ---- 正确算子（同数据十复制加密，逐点复制为新采样点） ----
        op_e = StressRiskOperator()
        fid = 0
        for s, vals in enumerate(segment_values):
            for k, v in enumerate(vals):
                for rep in range(MULT):
                    fid += 1
                    op_e.apply(Reading(
                        cable="C", segment=s, value=v,
                        frame_id=fid, sample_id=k * MULT + rep, rev=0))
        re_ = op_e.evaluate("C")
        lo_e = re_.center - Z95_TWO_SIDED * re_.standard_error
        hi_e = re_.ci_upper
        cov_correct_enc += int(lo_e <= MU0 <= hi_e)
        if rb.dispersion > 0:
            disp_ratio_enc_base.append(abs(re_.dispersion - rb.dispersion) / rb.dispersion)

        # ---- 旧独立口径：基础 ----
        raw_base = [v for vals in segment_values for v in vals]
        nm_b, nsd_b, half_b = _naive_interval(raw_base)
        cov_naive_base += int(nm_b - half_b <= MU0 <= nm_b + half_b)
        correct_half_b = Z95_TWO_SIDED * rb.standard_error
        width_ratio_base.append(correct_half_b / half_b)
        # 不带分位倍数的标准误之比：正确 SE / 旧 SE（旧 SE=nsd/√N）
        se_naive_b = nsd_b / math.sqrt(len(raw_base))
        se_underestimate_base.append(rb.standard_error / se_naive_b)

        # ---- 旧独立口径：十复制加密 ----
        raw_enc = [v for v in raw_base for _ in range(MULT)]
        nm_e, nsd_e, half_e = _naive_interval(raw_enc)
        cov_naive_enc += int(nm_e - half_e <= MU0 <= nm_e + half_e)
        correct_half_e = Z95_TWO_SIDED * re_.standard_error
        width_ratio_enc.append(correct_half_e / half_e)
        naive_width_shrink.append(half_b / half_e)

    def med(xs: list[float]) -> float:
        xs = sorted(xs)
        return xs[len(xs) // 2]

    summary = {
        "trials": trials,
        "coverage_correct_base": cov_correct_base / trials,
        "coverage_correct_encrypted": cov_correct_enc / trials,
        "coverage_naive_base": cov_naive_base / trials,
        "coverage_naive_encrypted": cov_naive_enc / trials,
        "median_bandwidth_ratio_base": med(width_ratio_base),
        "median_bandwidth_ratio_encrypted": med(width_ratio_enc),
        "median_se_underestimate_base": med(se_underestimate_base),
        "median_naive_band_shrink_10x": med(naive_width_shrink),
        "median_dispersion_change_encrypted": med(disp_ratio_enc_base),
        "median_correct_halfwidth_base": med(correct_width_base),
    }
    return summary


def main() -> int:
    s = run()
    print("===== 第一关证据：重复抽样覆盖对比（%d 轮，K=%d 区段，每段 %d 连采） ====="
          % (s["trials"], K_SEGMENTS, N_HF))
    print(f"正确算子区间覆盖率   基础密度 : {s['coverage_correct_base']:.3f}（名义 ~0.95）")
    print(f"正确算子区间覆盖率   十倍加密 : {s['coverage_correct_encrypted']:.3f}（必须仍 ~0.95）")
    print(f"旧独立假定覆盖率     基础密度 : {s['coverage_naive_base']:.3f}（严重欠覆盖）")
    print(f"旧独立假定覆盖率     十倍加密 : {s['coverage_naive_encrypted']:.3f}（加密后更虚）")
    print(f"带宽倍数 正确/旧     基础     : {s['median_bandwidth_ratio_base']:.2f}x（独立假定把误差带压窄数倍）")
    print(f"标准误倍数 正确SE/旧SE 基础    : {s['median_se_underestimate_base']:.2f}x（≈√每段连采数）")
    print(f"带宽倍数 正确/旧     十倍加密 : {s['median_bandwidth_ratio_encrypted']:.2f}x")
    print(f"旧口径十加密带宽收缩         : {s['median_naive_band_shrink_10x']:.2f}x（理论 √10≈3.16，叠加 ddof 效应）")
    print(f"正确算子加密前后离散度相对变化: {s['median_dispersion_change_encrypted']:.2e}（应≈0）")

    failures = []
    if s["coverage_correct_base"] < 0.88:
        failures.append(f"正确算子基础覆盖率 {s['coverage_correct_base']:.3f} < 0.88")
    if s["coverage_correct_encrypted"] < 0.88:
        failures.append(f"正确算子加密覆盖率 {s['coverage_correct_encrypted']:.3f} < 0.88")
    if s["coverage_naive_base"] > 0.60:
        failures.append(f"旧口径基础覆盖率 {s['coverage_naive_base']:.3f} 未显著偏低")
    if s["coverage_naive_encrypted"] > 0.30:
        failures.append(f"旧口径加密覆盖率 {s['coverage_naive_encrypted']:.3f} 未如预期崩塌")
    if s["median_bandwidth_ratio_base"] < 3.5:
        failures.append("独立假定未把误差带压窄至少 3.5 倍")
    if s["median_bandwidth_ratio_encrypted"] < 10.0:
        failures.append("十倍加密后正确/旧带宽倍数未达 10x")
    if s["median_dispersion_change_encrypted"] > 1e-6:
        failures.append("十倍加密改变了正确算子的真实离散度")
    if failures:
        print("覆盖率实验 FAIL：")
        for f in failures:
            print("  -", f)
        return 1
    print("覆盖率实验 PASS：区段口径覆盖率回到名义水平，旧独立假定被重复试验证伪。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

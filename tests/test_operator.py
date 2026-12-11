"""第一关：算子统计不变量与去重/裁决正确性。

覆盖题干要求的全部算子验收点：
十倍加密不变、单点退化、仿射等变、单区段不可评、打散重分吻合双精度基准、
去重与更正序号、稳定更新（防大数相消）、局部刷新 O(1)。
"""

from __future__ import annotations

import math
import random

import pytest

from bridge_risk import ApplyStatus, StressRiskOperator, Reading
from bridge_risk.model import CableStatus
from bridge_risk.stats import Z95_TWO_SIDED, Welford, two_pass_moments


# ---------------------------------------------------------------------------
# 构造辅助
# ---------------------------------------------------------------------------

def make_readings(spec: dict, *, cable: object = "C", transform=None,
                  rev: int = 0, frame_base: int = 0):
    """把 {segment: [values]} 展开为 Reading 列表（每点唯一 frame/sample）。"""
    out: list[Reading] = []
    fid = frame_base
    for seg, vals in spec.items():
        for k, v in enumerate(vals):
            fid += 1
            val = v if transform is None else transform(v)
            out.append(Reading(cable=cable, segment=seg, value=val,
                               frame_id=fid, sample_id=k, rev=rev))
    return out


def build_op(spec: dict, *, cable: object = "C", transform=None) -> StressRiskOperator:
    op = StressRiskOperator()
    op.ingest_stream(make_readings(spec, cable=cable, transform=transform))
    return op


def canonical_baseline(spec: dict, *, z: float = Z95_TWO_SIDED):
    """对规范分组直接跑双精度两遍基准，返回 (center, dispersion, ci_upper, upper)。"""
    means = [math.fsum(vals) / len(vals) for vals in spec.values()]
    k, center, sd = two_pass_moments(means)
    assert k >= 2
    se = sd / math.sqrt(k)
    return center, sd, center + z * se, center + z * sd


@pytest.fixture(scope="module")
def wave_spec() -> dict:
    rng = random.Random(20261211)
    return {
        f"seg_{j}": [300.0 + 12.0 * math.sin(j * 1.3) + rng.gauss(0, 2.5)
                    for _ in range(12)]
        for j in range(4)
    }


# ---------------------------------------------------------------------------
# 去重 / 更正
# ---------------------------------------------------------------------------

def test_burst_retransmit_dedup_by_frame_id():
    op = StressRiskOperator()
    r1 = Reading("C", "S1", 301.0, frame_id=1, sample_id=0)
    assert op.apply(r1) is ApplyStatus.ACCEPTED_NEW
    # 突发重传：同 frame_id、同内容
    rdup = Reading("C", "S1", 301.0, frame_id=1, sample_id=0)
    assert op.apply(rdup) is ApplyStatus.DUPLICATE_FRAME
    assert op.seen_frame_count() == 1
    report = op.evaluate("C")
    assert report.n_readings == 1
    assert report.generation == 1  # 重传不推进代次


def test_correction_sequence_replaces_and_stale_rejected():
    op = StressRiskOperator()
    op.apply(Reading("C", "S1", 300.0, frame_id=1, sample_id=7, rev=0))
    op.apply(Reading("C", "S1", 301.0, frame_id=2, sample_id=7, rev=1))  # 更正
    # 过时帧：异 frame_id 但 rev 更低
    stale = Reading("C", "S1", 299.0, frame_id=3, sample_id=7, rev=0)
    assert op.apply(stale) is ApplyStatus.STALE_REVISION
    # 乱序到达：先 rev=3 再 rev=2
    op.apply(Reading("C", "S2", 10.0, frame_id=10, sample_id=0, rev=0))
    op.apply(Reading("C", "S2", 11.0, frame_id=11, sample_id=0, rev=2))
    assert op.apply(Reading("C", "S2", 99.0, frame_id=12, sample_id=0, rev=1)) is \
        ApplyStatus.STALE_REVISION
    op.apply(Reading("C", "S2", 12.0, frame_id=13, sample_id=0, rev=3))
    r1 = op.evaluate("C")
    r2 = op.evaluate("C")
    # S1 区段均值=301（更正后）；S2=12（最高 rev）
    means = {s.segment: s.mean for s in r1.segments}
    assert means["S1"] == pytest.approx(301.0, abs=1e-12)
    assert means["S2"] == pytest.approx(12.0, abs=1e-12)
    assert r1.generation == r2.generation  # 纯读取不改代次
    assert r1.generation == 5  # 4 次生效变更（S1首版/更正，S2首版/rev2/rev3?）


def test_correction_with_same_rev_is_stale_even_new_frame():
    op = StressRiskOperator()
    op.apply(Reading("C", "S", 1.0, frame_id=1, sample_id=0, rev=5))
    status = op.apply(Reading("C", "S", 2.0, frame_id=2, sample_id=0, rev=5))
    assert status is ApplyStatus.STALE_REVISION
    assert op.evaluate("C").segments[0].mean == 1.0


def test_delete_sample_and_empty_segment_removal():
    op = StressRiskOperator()
    op.apply(Reading("C", "S1", 10.0, frame_id=1, sample_id=0))
    op.apply(Reading("C", "S1", 12.0, frame_id=2, sample_id=1))
    op.apply(Reading("C", "S2", 20.0, frame_id=3, sample_id=0))
    # 删除 S1 的一个点
    assert op.apply(Reading("C", "S1", None, frame_id=4, sample_id=0,
                            deleted=True)) is ApplyStatus.DELETED
    rep = op.evaluate("C")
    assert rep.n_segments == 2
    s1 = next(s for s in rep.segments if s.segment == "S1")
    assert s1.n_readings == 1 and s1.mean == 12.0
    # 删光 S1 -> 区段消失，拉索只剩 S2 -> 不可评
    assert op.apply(Reading("C", "S1", None, frame_id=5, sample_id=1,
                            deleted=True)) is ApplyStatus.DELETED
    rep = op.evaluate("C")
    assert rep.status is CableStatus.NOT_EVALUABLE and rep.n_segments == 1
    # 删除不存在的采样点 -> ignored
    assert op.apply(Reading("C", "S2", None, frame_id=6, sample_id=99,
                            deleted=True)) is ApplyStatus.IGNORED


# ---------------------------------------------------------------------------
# 可评性 / 退化
# ---------------------------------------------------------------------------

def test_single_segment_marked_not_evaluable(wave_spec):
    op = build_op({"ONLY": wave_spec["seg_0"]})
    rep = op.evaluate("C")
    assert rep.status is CableStatus.NOT_EVALUABLE
    assert rep.n_segments == 1
    assert "暂不可评" in rep.note
    # 区段内再密的连采也不产生区段间离散度
    assert rep.dispersion == 0.0 and rep.upper_bound == rep.center


def test_unknown_cable_is_not_evaluable():
    op = StressRiskOperator()
    rep = op.evaluate("ghost")
    assert rep.status is CableStatus.NOT_EVALUABLE and rep.n_segments == 0


def test_two_segments_is_evaluable():
    op = build_op({"A": [1.0, 2.0], "B": [3.0, 4.0]})
    rep = op.evaluate("C")
    assert rep.status is CableStatus.EVALUABLE and rep.n_segments == 2


def test_singleton_segments_degrade_to_conventional_independent():
    """每区段恰一条读数：算子必须逐位退化回常规独立样本口径。"""
    values = [10.0, 12.0, 11.0, 13.0, 12.0, 14.0, 11.0, 13.0, 15.0, 10.5]
    spec = {f"S{i}": [v] for i, v in enumerate(values)}
    rep = build_op(spec).evaluate("C")
    n, mean, sd = two_pass_moments(values)
    assert n == len(values)
    assert rep.center == pytest.approx(mean, abs=1e-14)
    assert rep.dispersion == pytest.approx(sd, rel=1e-12, abs=1e-14)
    conventional_ci_upper = mean + Z95_TWO_SIDED * sd / math.sqrt(n)
    assert rep.ci_upper == pytest.approx(conventional_ci_upper, rel=1e-12, abs=1e-12)
    # 保守上界此时是 center + z*s（风险口径），与 CI 不同但都由同一份 s 推出
    assert rep.upper_bound == pytest.approx(mean + Z95_TWO_SIDED * sd, rel=1e-12)


# ---------------------------------------------------------------------------
# 十倍加密不变 / 旧口径缩水
# ---------------------------------------------------------------------------

def _build_encrypted(spec: dict, mult: int, pattern: str) -> StressRiskOperator:
    op = StressRiskOperator()
    fid = 0
    for seg, vals in spec.items():
        if pattern == "block":  # 每个读数就地复制 mult 份（突发加密）
            for k, v in enumerate(vals):
                for r in range(mult):
                    fid += 1
                    op.apply(Reading("C", seg, v, frame_id=fid,
                                     sample_id=k * 100 + r, rev=0))
        else:  # 整波复制 mult 轮（打散顺序）
            for r in range(mult):
                for k, v in enumerate(vals):
                    fid += 1
                    op.apply(Reading("C", seg, v, frame_id=fid,
                                     sample_id=k * 10 + r, rev=0))
    return op


def test_tenfold_encryption_does_not_shrink_dispersion(wave_spec):
    base = build_op(wave_spec).evaluate("C")
    for pattern in ("block", "round"):
        enc = _build_encrypted(wave_spec, 10, pattern).evaluate("C")
        assert enc.center == pytest.approx(base.center, rel=1e-12, abs=1e-10)
        assert enc.dispersion == pytest.approx(base.dispersion, rel=1e-12, abs=1e-10)
        assert enc.upper_bound == pytest.approx(base.upper_bound, rel=1e-12, abs=1e-9)
        # 题干核心断言：真实离散度绝不允许缩水
        assert enc.dispersion >= 0.999 * base.dispersion
        assert enc.upper_bound >= 0.999 * base.upper_bound


def test_exact_retransmit_tenfold_via_same_frame_ids_is_deduped(wave_spec):
    """把同一批帧整体重发十遍（同 frame_id）：去重后与基础完全一致。"""
    op = StressRiskOperator()
    frames = make_readings(wave_spec)
    for _ in range(10):
        op.ingest_stream(frames)
    rep = op.evaluate("C")
    base = build_op(wave_spec).evaluate("C")
    assert rep.dispersion == pytest.approx(base.dispersion, rel=1e-14)
    assert rep.n_readings == sum(len(v) for v in wave_spec.values())


def test_naive_independent_band_shrinks_about_sqrt_ten(wave_spec):
    """复现老脚本病灶：全读数当独立样本，加密十倍带宽缩约 3.16 倍（三倍多）。"""
    all_values = [v for vals in wave_spec.values() for v in vals]

    def naive_halfwidth(mult: int) -> float:
        xs = [v for v in all_values for _ in range(mult)]
        n, m, sd = two_pass_moments(xs)
        return Z95_TWO_SIDED * sd / math.sqrt(n)

    h1 = naive_halfwidth(1)
    h10 = naive_halfwidth(10)
    shrink = h1 / h10
    assert 2.9 < shrink < 3.5  # √10=3.162，叠加 ddof 自由度错觉
    # 而正确算子的误差带宽度不变
    b = build_op(wave_spec).evaluate("C")
    e = _build_encrypted(wave_spec, 10, "block").evaluate("C")
    assert b.standard_error == pytest.approx(e.standard_error, rel=1e-12)


# ---------------------------------------------------------------------------
# 仿射等变
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("a,b,tol_rel", [
    (1.0, 0.0, 1e-12),
    (3.7, -12.5, 1e-12),       # 单位换算（MPa 等）+ 零点平移
    (0.001, 50.0, 1e-12),      # 应力单位缩小千倍
    (1.0e6, 0.0, 1e-10),       # MPa -> Pa 的百万倍换算
    (1.0, 1.0e9, 1e-6),        # 大零点平移：ULP 级输入舍入余量
])
def test_affine_equivariance(wave_spec, a, b, tol_rel):
    """正仿射（单位换算/零点平移）下中心、离散尺度、上界同步缩放。"""
    assert a > 0
    base = build_op(wave_spec).evaluate("C")
    moved = build_op(wave_spec, transform=lambda v, a=a, b=b: a * v + b).evaluate("C")
    assert moved.center == pytest.approx(a * base.center + b, rel=tol_rel, abs=1e-6)
    assert moved.dispersion == pytest.approx(a * base.dispersion, rel=tol_rel, abs=1e-6)
    assert moved.standard_error == pytest.approx(a * base.standard_error, rel=tol_rel, abs=1e-6)
    assert moved.ci_upper == pytest.approx(a * base.ci_upper + b, rel=tol_rel, abs=1e-6)
    assert moved.upper_bound == pytest.approx(a * base.upper_bound + b, rel=tol_rel, abs=1e-6)
    # 且变换后算子仍与变换数据的双精度基准吻合
    ref = canonical_baseline({s: [a * v + b for v in vals] for s, vals in wave_spec.items()})
    assert moved.center == pytest.approx(ref[0], rel=1e-10, abs=1e-6)
    assert moved.dispersion == pytest.approx(ref[1], rel=1e-10, abs=1e-6)
    assert moved.upper_bound == pytest.approx(ref[3], rel=1e-10, abs=1e-6)


def test_negative_scale_scales_center_and_dispersion_with_endpoint_reflection(wave_spec):
    """负缩放（应力符号约定翻转）：中心仿射、离散度取绝对值；
    数值上界作为「当前方向的较大端」对应原区间下界的仿射映射。"""
    a, b = -2.5, 1000.0
    base = build_op(wave_spec).evaluate("C")
    moved = build_op(wave_spec, transform=lambda v: a * v + b).evaluate("C")
    assert moved.center == pytest.approx(a * base.center + b, rel=1e-12, abs=1e-9)
    assert moved.dispersion == pytest.approx(abs(a) * base.dispersion, rel=1e-12, abs=1e-9)
    # U' = μ' + z·s' = a·(μ - z·s) + b：旧保守下界在反射后成为新上界
    expected_upper = a * (base.center - base.risk_z * base.dispersion) + b
    assert moved.upper_bound == pytest.approx(expected_upper, rel=1e-12, abs=1e-9)


def test_large_zero_shift_welford_survives_but_naive_cancels():
    """零点平移到 1e12：Welford 稳定；老式 E[x^2]-n*mean^2 大数相消失效。"""
    xs = [1.0e12 + float(j) for j in range(20)]  # 离散度 sd≈5.916
    w = Welford()
    for x in xs:
        w.add(x)
    n, mean, sd_ref = two_pass_moments(xs)
    assert w.sd == pytest.approx(sd_ref, rel=1e-12)

    # 老脚本的朴素二阶矩公式
    m = sum(xs) / len(xs)
    naive_var = sum(x * x for x in xs) / len(xs) - m * m
    assert naive_var <= 0 or abs(math.sqrt(max(naive_var, 0)) - sd_ref) / sd_ref > 0.5

    # 算子层面：大平移数据的离散度与平移前仿射映射一致
    spec = {"A": [1.0, 2.0, 3.0, 4.0], "B": [2.0, 3.0, 4.0, 5.0]}
    base = build_op(spec).evaluate("C")
    shifted = build_op(spec, transform=lambda v: 1.0e12 + v).evaluate("C")
    assert shifted.dispersion == pytest.approx(base.dispersion, rel=1e-6, abs=1e-4)


# ---------------------------------------------------------------------------
# 打散重分 / 双精度基准
# ---------------------------------------------------------------------------

def test_shuffled_batched_ingest_matches_fsum_baseline(wave_spec):
    records = make_readings(wave_spec)
    rng = random.Random(123)
    rng.shuffle(records)
    op = StressRiskOperator()
    for i in range(0, len(records), 7):  # 任意拆批
        op.ingest_stream(records[i:i + 7])
    rep = op.evaluate("C")
    c, sd, _ci, u = canonical_baseline(wave_spec)
    assert rep.center == pytest.approx(c, rel=1e-12, abs=1e-12)
    assert rep.dispersion == pytest.approx(sd, rel=1e-12, abs=1e-12)
    assert rep.upper_bound == pytest.approx(u, rel=1e-12, abs=1e-12)


@pytest.mark.parametrize("seed", [1, 2, 3, 42])
def test_random_reblocking_matches_double_precision_baseline(seed):
    """任意打散重分块：算子结果必须等于该分块下的双精度两遍基准。"""
    rng = random.Random(seed)
    n_blocks = 5
    raw: list[tuple[int, float]] = []
    for _ in range(220):
        raw.append((rng.randrange(n_blocks), 300.0 + rng.gauss(0, 20)))
    rng.shuffle(raw)

    op = StressRiskOperator()
    expected: dict[int, list[float]] = {b: [] for b in range(n_blocks)}
    fid = 0
    for block, v in raw:
        fid += 1
        op.apply(Reading("C", f"block_{block}", v, frame_id=fid, sample_id=fid))
        expected[block].append(v)

    spec = {f"block_{b}": vs for b, vs in expected.items() if vs}
    c, sd, _ci, u = canonical_baseline(spec)
    rep = op.evaluate("C")
    assert rep.n_segments == len(spec)
    assert rep.center == pytest.approx(c, rel=1e-10, abs=1e-10)
    assert rep.dispersion == pytest.approx(sd, rel=1e-10, abs=1e-10)
    assert rep.upper_bound == pytest.approx(u, rel=1e-10, abs=1e-9)


def test_segment_id_permutation_is_statistically_invariant(wave_spec):
    perm = {"seg_0": "Z", "seg_1": "A", "seg_2": "M", "seg_3": "Q"}
    renamed = {perm[k]: v for k, v in wave_spec.items()}
    a = build_op(wave_spec).evaluate("C")
    b = build_op(renamed).evaluate("C")
    assert b.center == pytest.approx(a.center, rel=1e-14)
    assert b.dispersion == pytest.approx(a.dispersion, rel=1e-14)


# ---------------------------------------------------------------------------
# 增量审计 / Welford 逆更新
# ---------------------------------------------------------------------------

def test_audit_reports_incremental_vs_two_pass(wave_spec):
    op = build_op(wave_spec)
    # 注入若干更正与删除，制造 replace  churn
    op.apply(Reading("C", "seg_0", wave_spec["seg_0"][0] + 9.0,
                     frame_id=900001, sample_id=0, rev=1))
    op.apply(Reading("C", "seg_1", None, frame_id=900002,
                     sample_id=3, deleted=True))
    rows = op.audit()
    assert rows, "audit 应覆盖全部拉索"
    for row in rows:
        assert row["center_rel_diff"] < 1e-12
        assert row["dispersion_rel_diff"] < 1e-12


def test_welford_remove_replace_against_batch_moments():
    rng = random.Random(99)
    xs = [rng.gauss(0, 10) for _ in range(50)]
    w = Welford()
    for x in xs:
        w.add(x)
    assert w.mean == pytest.approx(two_pass_moments(xs)[1], rel=1e-14)
    assert w.sd == pytest.approx(two_pass_moments(xs)[2], rel=1e-14)

    # 替换 10 个值
    for idx in range(0, 40, 4):
        old = xs[idx]
        new = rng.gauss(0, 10) + 50
        xs[idx] = new
        w.replace(old, new)
    assert w.n == 50
    assert w.mean == pytest.approx(two_pass_moments(xs)[1], rel=1e-12)
    assert w.sd == pytest.approx(two_pass_moments(xs)[2], rel=1e-12)

    # 删除若干
    for old in [xs.pop() for _ in range(5)]:
        w.remove(old)
    assert w.n == 45
    assert w.mean == pytest.approx(two_pass_moments(xs)[1], rel=1e-12)
    assert w.sd == pytest.approx(two_pass_moments(xs)[2], rel=1e-12)


# ---------------------------------------------------------------------------
# 局部刷新契约
# ---------------------------------------------------------------------------

def test_refresh_segment_touches_only_target_and_keeps_state(wave_spec):
    op = build_op(wave_spec)
    before = op.evaluate("C")
    target = "seg_2"
    new_frames = [
        Reading("C", target, 999.0 + k, frame_id=800000 + k,
                sample_id=500 + k, rev=0)
        for k in range(5)
    ]
    stats = op.refresh_segment("C", target, new_frames)
    assert stats.accepted_new == 5 and stats.total == 5
    assert op.refresh_calls == 1
    assert op.last_refresh_segments_touched == 1
    after = op.evaluate("C")
    seg2 = next(s for s in after.segments if s.segment == target)
    assert seg2.n_readings == len(wave_spec[target]) + 5
    assert after.n_segments == before.n_segments  # 没有新增/删除区段
    # 其它区段摘要原样
    for sid in ("seg_0", "seg_1", "seg_3"):
        b = next(s for s in before.segments if s.segment == sid)
        a = next(s for s in after.segments if s.segment == sid)
        assert a.mean == b.mean and a.n_readings == b.n_readings


def test_refresh_segment_rehomes_misaddressed_frames():
    op = build_op({"A": [1.0], "B": [2.0]})
    # 声称刷新 A，帧上却写着 B：局部刷新契约强制归位到目标区段
    stats = op.refresh_segment(
        "C", "A",
        [Reading("C", "B", 42.0, frame_id=999, sample_id=42)],
    )
    assert stats.accepted_new == 1
    rep = op.evaluate("C")
    means = {s.segment: s.mean for s in rep.segments}
    assert means["A"] == pytest.approx((1.0 + 42.0) / 2)
    assert means["B"] == 2.0

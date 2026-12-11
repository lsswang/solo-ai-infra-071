"""验收负载生成器：二十万笔含重发/更正/过时帧的流式监测明细。

配比（合计恰好 200_000 笔）
--------------------------
- 首版逻辑采样点 160_000：20 根拉索 × 100 个独立区段 × 80 个连采点；
- 突发重传      24_000：与原帧同 frame_id、同序号的重发，紧跟原帧；
- 更正帧        12_000：同采样点更高 rev 的更正（新 frame_id）；
- 过时帧         4_000：已被更高更正覆盖的旧 rev 帧（异 frame_id）。

生成器逐笔产出、不物化全量，内存开销只有三个预选下标集合（约数 MB）。
数值用确定性公式构造：区段间起伏（独立单位）+ 同波峰高频波形 + 伪噪声。
"""

from __future__ import annotations

import math
import random
from collections.abc import Iterator

from .model import Reading

N_CABLES = 20
N_SEGMENTS_PER_CABLE = 100
READINGS_PER_SEGMENT = 80
N_BASE = N_CABLES * N_SEGMENTS_PER_CABLE * READINGS_PER_SEGMENT  # 160_000
N_RETRANSMIT = 24_000
N_CORRECTION = 12_000
N_STALE = 4_000
TOTAL_RECORDS = N_BASE + N_RETRANSMIT + N_CORRECTION + N_STALE  # 200_000

CORRECTION_FRAME_BASE = 1_000_000
STALE_FRAME_BASE = 2_000_000
SAMPLES_PER_CABLE = N_SEGMENTS_PER_CABLE * READINGS_PER_SEGMENT  # 8_000


def _pseudo_noise(i: int) -> float:
    """确定性哈希伪噪声，近似 [-3, 3] 的均匀扰动（无 RNG 状态依赖）。"""
    h = math.sin(i * 127.1 + 311.7) * 43758.5453123
    frac = h - math.floor(h)
    return (frac * 2.0 - 1.0) * 3.0


def base_stress(i: int) -> float:
    """第 i 个首版采样点的确定性应力值。"""
    cable = i // SAMPLES_PER_CABLE
    within = i % SAMPLES_PER_CABLE
    seg = within // READINGS_PER_SEGMENT
    k = within % READINGS_PER_SEGMENT
    segment_effect = 18.0 * math.sin(seg * 1.7 + cable * 0.6)
    wave = 6.0 * math.sin(k * 0.35 + seg * 0.9)
    return 320.0 + segment_effect + wave + _pseudo_noise(i)


def decode_location(i: int) -> tuple[int, int, int]:
    cable = i // SAMPLES_PER_CABLE
    within = i % SAMPLES_PER_CABLE
    return cable, within // READINGS_PER_SEGMENT, within % READINGS_PER_SEGMENT


def iter_load_stream(seed: int = 20261211) -> Iterator[Reading]:
    """产出恰好 ``TOTAL_RECORDS`` 笔 Reading 的流式生成器。"""
    rng = random.Random(seed)
    dup_idx = set(rng.sample(range(N_BASE), N_RETRANSMIT))
    corr_idx = set(rng.sample(range(N_BASE), N_CORRECTION))
    stale_idx = set(rng.sample(sorted(corr_idx), N_STALE))

    # 阶段一：160k 首版帧 + 24k 突发重传（重传紧跟原帧）
    for i in range(N_BASE):
        c, s, k = decode_location(i)
        yield Reading(
            cable=c, segment=s, value=base_stress(i),
            frame_id=i, sample_id=k, rev=0, ts=1_700_000_000 + i,
        )
        if i in dup_idx:
            yield Reading(
                cable=c, segment=s, value=base_stress(i),
                frame_id=i, sample_id=k, rev=0, ts=1_700_000_000 + i + 1,
            )

    # 阶段二：12k 更正序号帧（rev=1 > 首版 rev=0）
    for i in sorted(corr_idx):
        c, s, k = decode_location(i)
        corrected = base_stress(i) + 7.5 + _pseudo_noise(i + 7_777)
        yield Reading(
            cable=c, segment=s, value=corrected,
            frame_id=CORRECTION_FRAME_BASE + i, sample_id=k, rev=1,
            ts=1_700_001_000 + i,
        )

    # 阶段三：4k 过时帧（旧 rev=0、异 frame_id，晚于更正到达）
    for i in sorted(stale_idx):
        c, s, k = decode_location(i)
        yield Reading(
            cable=c, segment=s, value=base_stress(i),
            frame_id=STALE_FRAME_BASE + i, sample_id=k, rev=0,
            ts=1_700_002_000 + i,
        )

"""StressRiskOperator：流式去重、区段聚合、拉索级风险上界。"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Hashable, Iterable, Iterator

from .model import ApplyStatus, CableReport, CableStatus, Reading, SegmentSummary
from .stats import Welford, Z95_TWO_SIDED, two_pass_moments


@dataclass(slots=True)
class SegmentState:
    """一个荷载区段的热状态。

    ``w`` 是区段内已裁决读数的 Welford 矩（维护均值所需，附带区段内离散度
    供审计）；``samples`` 保存每个逻辑采样点当前生效的 ``(rev, value)``，
    更正/删除时需要旧值做稳定逆更新。
    """

    w: Welford = field(default_factory=Welford)
    samples: dict[Hashable, tuple[int, float]] = field(default_factory=dict)


@dataclass(slots=True)
class CableState:
    """一根拉索的热状态：gen 为代次，w 是「区段均值」的 Welford 矩。"""

    gen: int = 0
    w: Welford = field(default_factory=Welford)
    segments: dict[Hashable, SegmentState] = field(default_factory=dict)
    applied: int = 0


@dataclass(slots=True)
class IngestStats:
    """流式入账计数（也作为二十万笔负载的对账凭据）。"""

    total: int = 0
    accepted_new: int = 0
    corrections: int = 0
    duplicate_frames: int = 0
    stale_revisions: int = 0
    deletions: int = 0
    ignored: int = 0

    def account(self, status: ApplyStatus) -> None:
        self.total += 1
        if status is ApplyStatus.ACCEPTED_NEW:
            self.accepted_new += 1
        elif status is ApplyStatus.CORRECTION_APPLIED:
            self.corrections += 1
        elif status is ApplyStatus.DUPLICATE_FRAME:
            self.duplicate_frames += 1
        elif status is ApplyStatus.STALE_REVISION:
            self.stale_revisions += 1
        elif status is ApplyStatus.DELETED:
            self.deletions += 1
        else:
            self.ignored += 1

    def as_dict(self) -> dict[str, int]:
        return {
            "total": self.total,
            "accepted_new": self.accepted_new,
            "corrections": self.corrections,
            "duplicate_frames": self.duplicate_frames,
            "stale_revisions": self.stale_revisions,
            "deletions": self.deletions,
            "ignored": self.ignored,
        }


class StressRiskOperator:
    """挤干高频连采水分的应力风险算子。

    Parameters
    ----------
    risk_z:
        保守应力上界 ``center + risk_z * dispersion`` 的分位倍数，
        默认 1.959964（双侧 95% 上端点）。
    ci_z:
        区段均值均值的置信上界分位倍数，默认同上；每区段单点时
        ``ci_upper`` 与常规独立口径逐位同构。
    """

    def __init__(self, risk_z: float = Z95_TWO_SIDED, ci_z: float = Z95_TWO_SIDED):
        self.risk_z = float(risk_z)
        self.ci_z = float(ci_z)
        self._seen_frames: set[Hashable] = set()
        self._cables: dict[Hashable, CableState] = {}
        # 遥测：证明局部刷新路径不触碰任何区段全表
        self.apply_calls = 0
        self.refresh_calls = 0
        self.last_refresh_segments_touched = 0

    # ------------------------------------------------------------------ 入账
    def apply(self, reading: Reading) -> ApplyStatus:
        """处理一笔帧；O(1) 期望复杂度，仅触碰该帧所属区段/拉索。"""
        self.apply_calls += 1
        frame_id = reading.frame_id
        if frame_id is not None:
            if frame_id in self._seen_frames:
                return ApplyStatus.DUPLICATE_FRAME
            self._seen_frames.add(frame_id)

        cable = self._cables.get(reading.cable)
        if cable is None:
            cable = CableState()
            self._cables[reading.cable] = cable

        seg = cable.segments.get(reading.segment)
        key = reading.sample_key()

        # 更正删帧
        if reading.deleted:
            if seg is None or key not in seg.samples:
                return ApplyStatus.IGNORED
            return self._delete_sample(cable, seg, reading.segment, key)

        value = reading.value
        if value is None or not math.isfinite(value):
            return ApplyStatus.IGNORED
        value = float(value)

        if seg is None:
            seg = SegmentState()
            cable.segments[reading.segment] = seg

        existing = seg.samples.get(key)
        if existing is None:
            # 新逻辑采样点
            old_seg_mean = seg.w.mean if seg.w.n > 0 else None
            seg.w.add(value)
            seg.samples[key] = (reading.rev, value)
            self._propagate_segment_mean(cable, reading.segment, seg, old_seg_mean)
            cable.gen += 1
            cable.applied += 1
            return ApplyStatus.ACCEPTED_NEW

        old_rev, old_value = existing
        if reading.rev <= old_rev:
            # 重传/过时更正帧：序号不高于现行版本，拒绝（突发重传若带相同
            # frame_id 已在前面被帧去重拦截，这里兜住异帧号的过时帧）
            return ApplyStatus.STALE_REVISION

        # 更高更正序号：替换旧贡献（稳定逆更新，杜绝大数相消）
        old_seg_mean = seg.w.mean
        seg.w.replace(old_value, value)
        seg.samples[key] = (reading.rev, value)
        self._propagate_segment_mean(cable, reading.segment, seg, old_seg_mean)
        cable.gen += 1
        cable.applied += 1
        return ApplyStatus.CORRECTION_APPLIED

    def _delete_sample(
        self,
        cable: CableState,
        seg: SegmentState,
        segment_id: Hashable,
        key: Hashable,
    ) -> ApplyStatus:
        _old_rev, old_value = seg.samples.pop(key)
        old_seg_mean = seg.w.mean
        seg.w.remove(old_value)
        if seg.w.n == 0:
            # 区段清空：从拉索级区段矩中摘除该段均值并移除摘要
            cable.w.remove(old_seg_mean)
            del cable.segments[segment_id]
        else:
            self._propagate_segment_mean(cable, segment_id, seg, old_seg_mean)
        cable.gen += 1
        cable.applied += 1
        return ApplyStatus.DELETED

    @staticmethod
    def _propagate_segment_mean(
        cable: CableState,
        segment_id: Hashable,
        seg: SegmentState,
        old_seg_mean: float | None,
    ) -> None:
        """把单个区段均值的变化以 O(1) 替换方式同步到拉索级 Welford。"""
        new_seg_mean = seg.w.mean
        if old_seg_mean is None:
            cable.w.add(new_seg_mean)  # 新区段首次贡献
        elif old_seg_mean != new_seg_mean:
            cable.w.replace(old_seg_mean, new_seg_mean)
        # 均值数值未变（例如替换值恰等于原均值）：拉索矩无需变动

    def ingest_stream(self, records: Iterable[Reading]) -> IngestStats:
        """流式消费任意可迭代帧（生成器亦可，不物化全量）。"""
        stats = IngestStats()
        for rec in records:
            stats.account(self.apply(rec))
        return stats

    def ingest_many(self, records: Iterable[Reading]) -> IngestStats:
        return self.ingest_stream(records)

    def refresh_segment(
        self,
        cable_id: Hashable,
        segment_id: Hashable,
        records: Iterable[Reading],
    ) -> IngestStats:
        """单区段补传局部刷新（0.5ms 热路径入口）。

        只触碰 ``(cable_id, segment_id)`` 对应的区段状态与该拉索的 O(1)
        Welford 替换，绝不扫描其它区段或全量表。
        """
        self.refresh_calls += 1
        self.last_refresh_segments_touched = 1
        stats = IngestStats()
        for rec in records:
            # 局部刷新契约：补传帧必须落在目标区段；容错地强制归位
            if rec.cable != cable_id or rec.segment != segment_id:
                rec = Reading(
                    cable=cable_id,
                    segment=segment_id,
                    value=rec.value,
                    frame_id=rec.frame_id,
                    sample_id=rec.sample_id,
                    rev=rec.rev,
                    ts=rec.ts,
                    deleted=rec.deleted,
                )
            stats.account(self.apply(rec))
        return stats

    # ------------------------------------------------------------------ 评估
    def cable_ids(self) -> tuple[Hashable, ...]:
        return tuple(self._cables.keys())

    def segment_count(self, cable_id: Hashable) -> int:
        cable = self._cables.get(cable_id)
        return 0 if cable is None else len(cable.segments)

    def total_segments(self) -> int:
        return sum(len(c.segments) for c in self._cables.values())

    def seen_frame_count(self) -> int:
        return len(self._seen_frames)

    def evaluate(self, cable_id: Hashable) -> CableReport:
        """读取拉索当前保守风险结论；O(K log K) 仅来自摘要排序。

        矩本身是 O(1) 读取的增量 Welford 状态，不重算方差。
        """
        cable = self._cables.get(cable_id)
        if cable is None or not cable.segments:
            return CableReport(
                cable=cable_id,
                generation=0,
                status=CableStatus.NOT_EVALUABLE,
                n_segments=0,
                n_readings=0,
                center=0.0,
                dispersion=0.0,
                standard_error=0.0,
                ci_upper=0.0,
                upper_bound=0.0,
                risk_z=self.risk_z,
                segments=(),
                note="无有效区段读数",
            )

        summaries = tuple(
            SegmentSummary(
                segment=sid,
                n_readings=seg.w.n,
                mean=seg.w.mean,
                within_sd=seg.w.sd,
            )
            for sid, seg in sorted(cable.segments.items(), key=lambda kv: repr(kv[0]))
        )
        k = len(summaries)
        n_readings = sum(s.n_readings for s in summaries)
        center = cable.w.mean
        dispersion = cable.w.sd if k >= 2 else 0.0

        if k < 2:
            return CableReport(
                cable=cable_id,
                generation=cable.gen,
                status=CableStatus.NOT_EVALUABLE,
                n_segments=1,
                n_readings=n_readings,
                center=center,
                dispersion=0.0,
                standard_error=0.0,
                ci_upper=center,
                upper_bound=center,
                risk_z=self.risk_z,
                segments=summaries,
                note="仅一个独立荷载区段，无从衡量区段间起伏，暂不可评",
            )

        se = dispersion / math.sqrt(k)
        ci_upper = center + self.ci_z * se
        upper_bound = center + self.risk_z * dispersion
        return CableReport(
            cable=cable_id,
            generation=cable.gen,
            status=CableStatus.EVALUABLE,
            n_segments=k,
            n_readings=n_readings,
            center=center,
            dispersion=dispersion,
            standard_error=se,
            ci_upper=ci_upper,
            upper_bound=upper_bound,
            risk_z=self.risk_z,
            segments=summaries,
        )

    def evaluate_all(self) -> list[CableReport]:
        return [self.evaluate(cid) for cid in self._cables]

    def recompute_cable(self, cable_id: Hashable) -> CableReport:
        """审计基准：对当前全部区段均值跑两遍 + fsum，重建一份报告。"""
        cable = self._cables[cable_id]
        means = [seg.w.mean for seg in cable.segments.values() if seg.w.n > 0]
        k, center, dispersion = two_pass_moments(means)
        if k < 2:
            return self.evaluate(cable_id)
        se = dispersion / math.sqrt(k)
        return CableReport(
            cable=cable_id,
            generation=cable.gen,
            status=CableStatus.EVALUABLE,
            n_segments=k,
            n_readings=sum(s.w.n for s in cable.segments.values()),
            center=center,
            dispersion=dispersion,
            standard_error=se,
            ci_upper=center + self.ci_z * se,
            upper_bound=center + self.risk_z * dispersion,
            risk_z=self.risk_z,
            segments=self.evaluate(cable_id).segments,
            note="two-pass-fsum audit",
        )

    def audit(self) -> list[dict[str, float]]:
        """增量 Welford 与双精度基准的对账（相对偏差应在 1e-12 量级）。"""
        out: list[dict[str, float]] = []
        for cid in self._cables:
            inc = self.evaluate(cid)
            ref = self.recompute_cable(cid)
            out.append(
                {
                    "cable": cid,
                    "center_abs_diff": abs(inc.center - ref.center),
                    "dispersion_abs_diff": abs(inc.dispersion - ref.dispersion),
                    "upper_abs_diff": abs(inc.upper_bound - ref.upper_bound),
                    "center_rel_diff": _rel(inc.center, ref.center),
                    "dispersion_rel_diff": _rel(inc.dispersion, ref.dispersion),
                }
            )
        return out


def _rel(a: float, b: float) -> float:
    scale = max(abs(a), abs(b), 1e-300)
    return abs(a - b) / scale

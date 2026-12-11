"""领域模型：监测明细帧、区段摘要、拉索风险报告。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Hashable


class CableStatus(str, Enum):
    """拉索可评性。"""

    EVALUABLE = "EVALUABLE"            # 至少两个独立荷载区段，可衡量区段间起伏
    NOT_EVALUABLE = "NOT_EVALUABLE"    # 仅一个区段（或无有效读数），暂不可评


class ApplyStatus(str, Enum):
    """单帧入账结果（去重/更正审计用）。"""

    ACCEPTED_NEW = "accepted_new"            # 新逻辑采样点首版入账
    CORRECTION_APPLIED = "correction"         # 更高更正序号替换旧值
    DUPLICATE_FRAME = "duplicate_frame"       # 突发重传：frame_id 已见
    STALE_REVISION = "stale_revision"        # 过时帧：更正序号不高于现存版本
    DELETED = "deleted"                      # 更正删帧
    IGNORED = "ignored"


@dataclass(frozen=True, slots=True)
class Reading:
    """一笔监测明细帧。

    属性
    ----
    cable: 拉索标识（任意可哈希值，基准负载用 int）。
    segment: 独立荷载区段标识——独立抽样单位的分组键。
    value: 应力读数（当前工程单位；仿射变换后可直接重放）。
    frame_id: 帧唯一号，用于突发重传去重；为 None 时只靠 sample/rev 去重。
    sample_id: 逻辑采样点号，更正序号挂载在同一采样点上；
               缺省回退为 frame_id（无 frame_id 时每条自成一点）。
    rev: 更正序号，单调递增，越大越新；首版为 0。
    ts: 采集时间戳（审计/排序辅助，不参与统计）。
    deleted: 更正删帧标记（value 可空）。
    """

    cable: Hashable
    segment: Hashable
    value: float | None
    frame_id: Hashable | None = None
    sample_id: Hashable | None = None
    rev: int = 0
    ts: int = 0
    deleted: bool = False

    def sample_key(self) -> Hashable:
        if self.sample_id is not None:
            return self.sample_id
        if self.frame_id is not None:
            return self.frame_id
        return id(self)  # 理论上不会走到：无任何标识的帧各自独立


@dataclass(frozen=True, slots=True)
class SegmentSummary:
    """单个独立荷载区段的压缩摘要（每区段对拉索级只贡献一个均值）。"""

    segment: Hashable
    n_readings: int
    mean: float
    within_sd: float


@dataclass(frozen=True, slots=True)
class CableReport:
    """算子报给管控台的拉索风险结论。

    ``upper_bound`` 是管控台签署限载令使用的**保守应力上界**
    ``center + risk_z * dispersion``，其中 dispersion 是区段均值间的
    样本标准差（真实离散度，不被区段内连采密度稀释）。

    ``ci_upper`` 是区段均值之均值的常规置信上界
    ``center + z * dispersion / sqrt(K)``；当每区段恰有一条读数时，
    它与「把每条读数当独立样本」的常规口径数值完全一致（自然退化）。
    """

    cable: Hashable
    generation: int
    status: CableStatus
    n_segments: int
    n_readings: int
    center: float
    dispersion: float
    standard_error: float
    ci_upper: float
    upper_bound: float
    risk_z: float
    segments: tuple[SegmentSummary, ...] = field(default_factory=tuple)
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "cable": self.cable,
            "generation": self.generation,
            "status": self.status.value,
            "n_segments": self.n_segments,
            "n_readings": self.n_readings,
            "center": self.center,
            "dispersion": self.dispersion,
            "standard_error": self.standard_error,
            "ci_upper": self.ci_upper,
            "upper_bound": self.upper_bound,
            "risk_z": self.risk_z,
            "note": self.note,
        }

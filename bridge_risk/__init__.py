"""挤干高频连采水分的应力风险算子。

核心立场
--------
同一 ``(拉索, 独立荷载区段)`` 内的高频连采读数来自同一荷载波峰，彼此
强相依，不构成独立样本。独立抽样单位是**荷载区段**：每个区段先把去重、
更正后的读数压缩成一个区段均值，拉索级离散度只在「区段均值」之间计算，
且每个区段等权——因此区段内连采复制十倍不会改变离散度。

数值策略
--------
热路径使用两级 Welford 稳定矩（替换式更新，避免 ``sum_sq - n*mean^2``
在零点平移后的大数相消），单区段补传只做 O(1) 局部更新，不扫描全表；
``recompute`` 提供两遍 + ``math.fsum`` 的双精度基准用于审计对账。
"""

from __future__ import annotations

from .model import (
    ApplyStatus,
    CableReport,
    Reading,
    SegmentSummary,
    CableStatus,
)
from .operator import StressRiskOperator, IngestStats
from .console import LoadLimitConsole, SpanPolicy, Order, Decision, OrderStatus

__all__ = [
    "StressRiskOperator",
    "IngestStats",
    "Reading",
    "CableReport",
    "SegmentSummary",
    "CableStatus",
    "ApplyStatus",
    "LoadLimitConsole",
    "SpanPolicy",
    "Order",
    "Decision",
    "OrderStatus",
]

__version__ = "1.0.0"

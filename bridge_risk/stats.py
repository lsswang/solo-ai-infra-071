"""稳定数值核：Welford 在线矩、分位数、双精度两遍基准。

所有热路径只依赖标准库，便于在 68MB 内存封顶的独立进程中实测。
"""

from __future__ import annotations

import math
from typing import Iterable, Sequence

# 常用单侧/双侧分位
Z95_TWO_SIDED = 1.959963984540054  # Phi^-1(0.975)
Z95_ONE_SIDED = 1.6448536269514722  # Phi^-1(0.95)
Z99_ONE_SIDED = 2.3263478740408408  # Phi^-1(0.99)


def norm_ppf(p: float) -> float:
    """标准正态分位数（Peter Acklam 有理逼近，绝对误差约 1e-9）。"""
    if p <= 0.0 or p >= 1.0:
        raise ValueError(f"p 必须在 (0,1) 内，收到 {p!r}")
    a = [
        -3.969683028665376e01, 2.209460984245205e02,
        -2.759285104469687e02, 1.383577518672690e02,
        -3.066479806614716e01, 2.506628277459239e00,
    ]
    b = [
        -5.447609879822406e01, 1.615858368580409e02,
        -1.556989798598866e02, 6.680131188771972e01,
        -1.328068155288572e01,
    ]
    c = [
        -7.784894002430293e-03, -3.223964580411365e-01,
        -2.400758277161838e00, -2.549732539343734e00,
        4.374664141464968e00, 2.938163982698783e00,
    ]
    d = [
        7.784695709041462e-03, 3.224671290700398e-01,
        2.445134137142996e00, 3.754408661907416e00,
    ]
    plow = 0.02425
    phigh = 1.0 - plow
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q
                + c[5]) / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
    if p <= phigh:
        q = p - 0.5
        r = q * q
        return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r
                 + a[5]) * q / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r
                                  + b[4]) * r + 1.0)
    q = math.sqrt(-2.0 * math.log(1.0 - p))
    return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q
             + c[5]) / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)


class Welford:
    """可增、可删、可替换的稳定在线均值/方差（float64 语义）。

    ``replace(old, new)`` 通过 Welford 的逆更新先摘除旧贡献再加入新贡献，
    全程以当前均值为锚，不会出现 ``sum_sq - n*mean**2`` 的大数相消。
    """

    __slots__ = ("n", "mean", "m2")

    def __init__(self) -> None:
        self.n: int = 0
        self.mean: float = 0.0
        self.m2: float = 0.0  # Σ(x - mean)^2

    def add(self, x: float) -> None:
        self.n += 1
        d = x - self.mean
        self.mean += d / self.n
        self.m2 += d * (x - self.mean)

    def remove(self, x: float) -> None:
        """摘除一个此前已 add 的成员值 x。"""
        if self.n <= 1:
            self.n = 0
            self.mean = 0.0
            self.m2 = 0.0
            return
        d = x - self.mean
        new_mean = self.mean - d / (self.n - 1)
        self.m2 -= d * (x - new_mean)
        self.mean = new_mean
        self.n -= 1

    def replace(self, old: float, new: float) -> None:
        if old == new:
            return
        self.remove(old)
        self.add(new)

    @property
    def variance(self) -> float:
        if self.n < 2:
            return 0.0
        return self.m2 / (self.n - 1)

    @property
    def sd(self) -> float:
        v = self.variance
        return math.sqrt(v) if v > 0.0 else 0.0


def two_pass_moments(values: Sequence[float] | Iterable[float]) -> tuple[int, float, float]:
    """双精度两遍基准：``math.fsum`` 求和 + 中心化平方和（ddof=1）。

    返回 ``(n, mean, sample_sd)``；n<2 时 sd=0。
    """
    xs = list(values)
    n = len(xs)
    if n == 0:
        return 0, 0.0, 0.0
    mean = math.fsum(xs) / n
    if n < 2:
        return n, mean, 0.0
    # 第二遍用 fsum 累加平方偏差，避免普通循环的累积误差
    m2 = math.fsum((x - mean) * (x - mean) for x in xs)
    return n, mean, math.sqrt(m2 / (n - 1))


def kahan_sum(values: Iterable[float]) -> float:
    """Kahan 补偿求和（备选审计路径）。"""
    s = 0.0
    c = 0.0
    for x in values:
        y = x - c
        t = s + y
        c = (t - s) - y
        s = t
    return s

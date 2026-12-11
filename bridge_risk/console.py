"""桥梁管养限载管控台。

职责
----
1. 读取算子的 ``CableReport``（保守上界 + 代次），对照桥跨的
   车道封闭权限与重载绕行许可额度，签署限载令。
2. 代次单调守卫：晚到区段推高上界后，旧代次/旧值帧不得回滚管控状态。
3. 限载令一经签署即为**不可变记录**，按号查询永远定格；状态变化通过
   追加新令（如挂起待批令、批准派生令）表达，绝不改写旧令。
4. 可选 JSONL 追加台账：进程重启后可原样回放，老令按号查询纹丝不动。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Callable, Hashable

from .model import CableReport, CableStatus


class OrderStatus(str, Enum):
    ISSUED = "ISSUED"                    # 限载令落地、管控生效
    PENDING_APPROVAL = "PENDING_APPROVAL"  # 权限/额度不足，挂起待批
    APPROVED = "APPROVED"                # 待批令获批后派生的生效令


class DecisionKind(str, Enum):
    NORMAL = "NORMAL"
    ORDER_ISSUED = "ORDER_ISSUED"
    PENDING_APPROVAL = "PENDING_APPROVAL"
    STALE_REJECTED = "STALE_REJECTED"
    UNASSESSABLE = "UNASSESSABLE"
    IDEMPOTENT_REPLAY = "IDEMPOTENT_REPLAY"


# 管控模式（控制台当前态，可变；与不可变的历史令区分）
MODE_NORMAL = "NORMAL_PASSAGE"            # 正常通行
MODE_LIMIT = "LOAD_LIMIT_CONTROL"        # 限载管控
MODE_PENDING = "PENDING_APPROVAL"         # 挂起待批
MODE_UNASSESSABLE = "UNASSESSABLE"        # 数据不足暂不可评

REASON_EXCEEDS_WARNING = "UPPER_BOUND_EXCEEDS_WARNING_LINE"
REASON_NO_CLOSURE = "NO_LANE_CLOSURE_AUTHORITY"
REASON_QUOTA_EXHAUSTED = "DETOUR_QUOTA_EXHAUSTED"
REASON_UNASSESSABLE = "CABLE_NOT_EVALUABLE_SINGLE_SEGMENT"


@dataclass(frozen=True, slots=True)
class SpanPolicy:
    """一个桥跨的管养权限与许可上限。

    ``detour_quota`` 为桥跨重载绕行许可剩余上限（吨位/车次额度的抽象标量），
    ``<= 0`` 视为绕行许可被扣光。
    """

    span_id: Hashable
    warning_line: float
    closure_authority: bool = True
    detour_quota: float = 1.0
    cable_id: Hashable | None = None


@dataclass(frozen=True, slots=True)
class Order:
    """一纸限载令（永久定格，不可修改）。"""

    order_id: str
    seq: int
    cable: Hashable
    span_id: Hashable
    generation: int
    upper_bound: float
    warning_line: float
    center: float
    dispersion: float
    risk_ratio: float
    status: OrderStatus
    reasons: tuple[str, ...]
    measures: tuple[str, ...]
    created_at: str
    approver: str | None = None
    based_on: str | None = None

    def to_dict(self) -> dict:
        return {
            "order_id": self.order_id,
            "seq": self.seq,
            "cable": self.cable,
            "span_id": self.span_id,
            "generation": self.generation,
            "upper_bound": self.upper_bound,
            "warning_line": self.warning_line,
            "center": self.center,
            "dispersion": self.dispersion,
            "risk_ratio": self.risk_ratio,
            "status": self.status.value,
            "reasons": list(self.reasons),
            "measures": list(self.measures),
            "created_at": self.created_at,
            "approver": self.approver,
            "based_on": self.based_on,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Order":
        return cls(
            order_id=d["order_id"],
            seq=d["seq"],
            cable=d["cable"],
            span_id=d["span_id"],
            generation=d["generation"],
            upper_bound=d["upper_bound"],
            warning_line=d["warning_line"],
            center=d["center"],
            dispersion=d["dispersion"],
            risk_ratio=d["risk_ratio"],
            status=OrderStatus(d["status"]),
            reasons=tuple(d.get("reasons", ())),
            measures=tuple(d.get("measures", ())),
            created_at=d.get("created_at", ""),
            approver=d.get("approver"),
            based_on=d.get("based_on"),
        )


@dataclass(frozen=True, slots=True)
class Decision:
    """一次报送裁决的结果。"""

    accepted: bool
    kind: DecisionKind
    mode: str
    cable: Hashable
    generation: int
    reasons: tuple[str, ...] = ()
    order: Order | None = None
    stale: bool = False


class LoadLimitConsole:
    """限载管控台：报送裁决 + 不可变令台账。"""

    def __init__(
        self,
        ledger_path: str | os.PathLike[str] | None = None,
        clock: Callable[[], str] | None = None,
        id_prefix: str = "XL",
    ) -> None:
        self.ledger_path = os.fspath(ledger_path) if ledger_path is not None else None
        self._clock = clock or (lambda: datetime.now().isoformat(timespec="seconds"))
        self._id_prefix = id_prefix
        self._policies: dict[Hashable, SpanPolicy] = {}
        self._cable_span: dict[Hashable, Hashable] = {}
        self._orders: dict[str, Order] = {}
        self._order_ids: list[str] = []
        self._seq = 0
        self._last_gen: dict[Hashable, int] = {}
        self._current_mode: dict[Hashable, str] = {}
        self._last_order_id: dict[Hashable, str] = {}
        self._last_key: dict[Hashable, tuple] = {}
        self.decision_log: list[Decision] = []
        if self.ledger_path and os.path.exists(self.ledger_path):
            self._replay_ledger(self.ledger_path)

    # ------------------------------------------------------------ 桥跨权限
    def register_span(self, policy: SpanPolicy, *, bind_cable: Hashable | None = None) -> SpanPolicy:
        self._policies[policy.span_id] = policy
        cable = bind_cable if bind_cable is not None else policy.cable_id
        if cable is not None:
            self._cable_span[cable] = policy.span_id
        return policy

    def update_permissions(
        self,
        span_id: Hashable,
        *,
        closure_authority: bool | None = None,
        detour_quota: float | None = None,
    ) -> SpanPolicy:
        """外部权限/额度变更（收回封闭权、绕行许可扣光）的登记入口。"""
        old = self._policies[span_id]
        new = SpanPolicy(
            span_id=old.span_id,
            warning_line=old.warning_line,
            closure_authority=old.closure_authority if closure_authority is None else closure_authority,
            detour_quota=old.detour_quota if detour_quota is None else float(detour_quota),
            cable_id=old.cable_id,
        )
        self._policies[span_id] = new
        return new

    def policy_for(self, span_id: Hashable) -> SpanPolicy:
        return self._policies[span_id]

    # ------------------------------------------------------------ 报送裁决
    def refresh(self, operator, cable: Hashable, span_id: Hashable | None = None) -> Decision:
        """从算子拉取该拉索**当前最新**报告并裁决（杜绝旧值未刷）。"""
        report = operator.evaluate(cable)
        return self.submit_report(report, span_id=span_id)

    def submit_report(
        self,
        report: CableReport,
        span_id: Hashable | None = None,
    ) -> Decision:
        cable = report.cable
        sid = span_id or self._cable_span.get(cable)
        if sid is None or sid not in self._policies:
            raise KeyError(f"拉索 {cable!r} 未绑定已登记桥跨权限策略")
        policy = self._policies[sid]

        # 代次单调守卫：旧代次（含旧值快照、过时帧驱动的重报）一律拒绝，
        # 不得把已切到管控/待批的状态回滚。
        prev_gen = self._last_gen.get(cable)
        if prev_gen is not None and report.generation < prev_gen:
            decision = Decision(
                accepted=False,
                kind=DecisionKind.STALE_REJECTED,
                mode=self._current_mode.get(cable, MODE_NORMAL),
                cable=cable,
                generation=report.generation,
                reasons=(f"STALE_GENERATION:{report.generation}<{prev_gen}",),
                stale=True,
            )
            self.decision_log.append(decision)
            return decision
        if prev_gen is None or report.generation > prev_gen:
            self._last_gen[cable] = report.generation

        # 单区段不可评：不签量化限载令，保持待数据状态
        if report.status is CableStatus.NOT_EVALUABLE:
            self._current_mode[cable] = MODE_UNASSESSABLE
            decision = Decision(
                accepted=True,
                kind=DecisionKind.UNASSESSABLE,
                mode=MODE_UNASSESSABLE,
                cable=cable,
                generation=report.generation,
                reasons=(REASON_UNASSESSABLE,),
            )
            self.decision_log.append(decision)
            return decision

        # 未过警线：正常通行（历史令不受影响）
        if report.upper_bound < policy.warning_line:
            self._current_mode[cable] = MODE_NORMAL
            decision = Decision(
                accepted=True,
                kind=DecisionKind.NORMAL,
                mode=MODE_NORMAL,
                cable=cable,
                generation=report.generation,
                reasons=("UPPER_BOUND_BELOW_WARNING",),
            )
            self.decision_log.append(decision)
            return decision

        # 过警线：按两项权限/额度决定落地或挂起
        reasons = [REASON_EXCEEDS_WARNING]
        measures = ["按保守上界核定并执行限载通行"]
        has_closure = bool(policy.closure_authority)
        has_quota = bool(policy.detour_quota > 0)
        if not has_closure:
            reasons.append(REASON_NO_CLOSURE)
        else:
            measures.append("动用车道封闭权限实施车道管控")
        if not has_quota:
            reasons.append(REASON_QUOTA_EXHAUSTED)
        else:
            measures.append(f"桥跨重载绕行许可（剩余上限 {policy.detour_quota:g}）")

        if has_closure and has_quota:
            kind = DecisionKind.ORDER_ISSUED
            mode = MODE_LIMIT
            status = OrderStatus.ISSUED
        else:
            kind = DecisionKind.PENDING_APPROVAL
            mode = MODE_PENDING
            status = OrderStatus.PENDING_APPROVAL
            measures = ["权限/额度不满足落地条件，限载令挂起待批，暂不执行封闭/绕行"]

        fingerprint = (
            report.generation,
            bool(policy.closure_authority),
            round(float(policy.detour_quota), 12),
            float(policy.warning_line),
            status.value,
        )
        # 同代次、同权限快照、同结论的重复报送按幂等重放处理，不重复立令
        if self._last_key.get(cable) == fingerprint and self._last_order_id.get(cable):
            order = self._orders[self._last_order_id[cable]]
            decision = Decision(
                accepted=True,
                kind=DecisionKind.IDEMPOTENT_REPLAY,
                mode=mode,
                cable=cable,
                generation=report.generation,
                reasons=tuple(reasons),
                order=order,
            )
            self.decision_log.append(decision)
            return decision

        order = self._mint_order(
            report=report,
            policy=policy,
            status=status,
            reasons=tuple(reasons),
            measures=tuple(measures),
        )
        self._last_key[cable] = fingerprint
        self._last_order_id[cable] = order.order_id
        self._current_mode[cable] = mode
        decision = Decision(
            accepted=True,
            kind=kind,
            mode=mode,
            cable=cable,
            generation=report.generation,
            reasons=tuple(reasons),
            order=order,
        )
        self.decision_log.append(decision)
        return decision

    def approve_pending(self, order_id: str, approver: str) -> Order:
        """批准一张挂起待批令：派生一张新的生效令；原令永久定格不动。"""
        old = self._orders[order_id]
        if old.status is not OrderStatus.PENDING_APPROVAL:
            raise ValueError(f"令 {order_id} 不是挂起待批状态：{old.status}")
        self._seq += 1
        new = Order(
            order_id=f"{self._id_prefix}-{self._seq:05d}",
            seq=self._seq,
            cable=old.cable,
            span_id=old.span_id,
            generation=old.generation,
            upper_bound=old.upper_bound,
            warning_line=old.warning_line,
            center=old.center,
            dispersion=old.dispersion,
            risk_ratio=old.risk_ratio,
            status=OrderStatus.APPROVED,
            reasons=old.reasons + ("APPROVED",),
            measures=old.measures + (f"批准人:{approver}",),
            created_at=self._clock(),
            approver=approver,
            based_on=old.order_id,
        )
        self._store(new)
        self._last_order_id[old.cable] = new.order_id
        self._current_mode[old.cable] = MODE_LIMIT
        return new

    # ------------------------------------------------------------ 令台账
    def _mint_order(
        self,
        report: CableReport,
        policy: SpanPolicy,
        status: OrderStatus,
        reasons: tuple[str, ...],
        measures: tuple[str, ...],
    ) -> Order:
        self._seq += 1
        order = Order(
            order_id=f"{self._id_prefix}-{self._seq:05d}",
            seq=self._seq,
            cable=report.cable,
            span_id=policy.span_id,
            generation=report.generation,
            upper_bound=report.upper_bound,
            warning_line=policy.warning_line,
            center=report.center,
            dispersion=report.dispersion,
            risk_ratio=report.upper_bound / policy.warning_line if policy.warning_line else float("inf"),
            status=status,
            reasons=reasons,
            measures=measures,
            created_at=self._clock(),
        )
        self._store(order)
        return order

    def _store(self, order: Order) -> None:
        self._orders[order.order_id] = order
        self._order_ids.append(order.order_id)
        if self.ledger_path is not None:
            with open(self.ledger_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(order.to_dict(), ensure_ascii=False, sort_keys=True) + "\n")
                fh.flush()

    def _replay_ledger(self, path: str) -> None:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                order = Order.from_dict(json.loads(line))
                self._orders[order.order_id] = order
                self._order_ids.append(order.order_id)
                self._seq = max(self._seq, order.seq)
                self._last_order_id[order.cable] = order.order_id
                self._last_gen[order.cable] = max(
                    self._last_gen.get(order.cable, 0), order.generation
                )
                if order.status in (OrderStatus.ISSUED, OrderStatus.APPROVED):
                    self._current_mode[order.cable] = MODE_LIMIT
                elif order.status is OrderStatus.PENDING_APPROVAL:
                    self._current_mode[order.cable] = MODE_PENDING

    def get_order(self, order_id: str) -> Order:
        """按号查令：返回不可变原令，任何后续操作都不会改变它。"""
        return self._orders[order_id]

    def has_order(self, order_id: str) -> bool:
        return order_id in self._orders

    def order_ids(self) -> tuple[str, ...]:
        return tuple(self._order_ids)

    def orders(self) -> tuple[Order, ...]:
        return tuple(self._orders[oid] for oid in self._order_ids)

    def orders_for_cable(self, cable: Hashable) -> tuple[Order, ...]:
        return tuple(o for o in self.orders() if o.cable == cable)

    def current_mode(self, cable: Hashable) -> str:
        return self._current_mode.get(cable, MODE_NORMAL)

    def last_generation(self, cable: Hashable) -> int | None:
        return self._last_gen.get(cable)


def read_ledger(path: str | os.PathLike[str]) -> tuple[Order, ...]:
    """独立读取 JSONL 台账（用于验收「老令永久定格」）。"""
    out: list[Order] = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                out.append(Order.from_dict(json.loads(line)))
    return tuple(out)

"""第二关：限载管控台裁决与限载令永久定格。"""

from __future__ import annotations

import dataclasses

import pytest

from bridge_risk import LoadLimitConsole, SpanPolicy, StressRiskOperator, Reading
from bridge_risk.console import (
    MODE_LIMIT,
    MODE_NORMAL,
    MODE_PENDING,
    DecisionKind,
    OrderStatus,
    read_ledger,
)
from bridge_risk.model import CableReport, CableStatus
from tests.test_operator import make_readings  # 复用构造器


WARNING = 305.0

# 初始三区段均值 300/302/298 -> center=300, s=2 -> U≈303.92 < 305（正常）
INITIAL_SPEC = {
    "A1": [300.0, 301.0, 299.0, 300.0],
    "A2": [302.0, 303.0, 301.0, 302.0],
    "A3": [298.0, 299.0, 297.0, 298.0],
}
# 晚到极端区段均值 330 -> K=4, center=307.5, s≈15.09 -> U≈337.1 越线
LATE_SEGMENT = {"A4": [330.0, 332.0, 328.0, 330.0]}
# 隔壁桥跨（有权限、有额度）的高风险数据
NEIGHBOR_SPEC = {
    "B1": [300.0, 301.0, 299.0, 300.0],
    "B2": [302.0, 303.0, 301.0, 302.0],
    "B3": [298.0, 299.0, 297.0, 298.0],
    "B4": [330.0, 332.0, 328.0, 330.0],
}


def make_operator_with_narrative() -> StressRiskOperator:
    op = StressRiskOperator()
    op.ingest_stream(make_readings(INITIAL_SPEC, cable="CA", frame_base=0))
    op.ingest_stream(make_readings(NEIGHBOR_SPEC, cable="CB", frame_base=10_000))
    return op


def make_console(ledger_path=None) -> LoadLimitConsole:
    con = LoadLimitConsole(ledger_path=ledger_path, clock=iter_count())
    con.register_span(
        SpanPolicy("SPA", WARNING, closure_authority=True, detour_quota=10.0),
        bind_cable="CA",
    )
    con.register_span(
        SpanPolicy("SPB", WARNING, closure_authority=True, detour_quota=5.0),
        bind_cable="CB",
    )
    return con


def iter_count():
    n = 0

    def _clock() -> str:
        nonlocal n
        n += 1
        return f"2026-12-11T08:{n:02d}:00"

    return _clock


# ---------------------------------------------------------------------------
# 主叙事：跃升 -> 落地 -> 收权挂起 -> 扣额挂起 -> 邻跨落地 -> 旧值拒入
# ---------------------------------------------------------------------------

def test_full_narrative_same_cable_and_neighbor():
    op = make_operator_with_narrative()
    con = make_console()

    # 1) 初始：上界未过警线，正常通行，不立限载令
    d0 = con.refresh(op, "CA")
    assert d0.kind is DecisionKind.NORMAL and d0.mode == MODE_NORMAL
    assert d0.order is None and con.order_ids() == ()

    # 2) 同一根拉索晚到区段补传，保守上界推过警线 -> 立即切限载管控并立令
    late = make_readings(LATE_SEGMENT, cable="CA", frame_base=20_000)
    stats = op.refresh_segment("CA", "A4", late)
    assert stats.accepted_new == 4
    rep = op.evaluate("CA")
    assert rep.upper_bound > WARNING and rep.generation > 12

    d1 = con.refresh(op, "CA")
    assert d1.kind is DecisionKind.ORDER_ISSUED
    assert d1.mode == MODE_LIMIT
    assert d1.order is not None
    order1 = d1.order
    assert order1.order_id == "XL-00001"
    assert order1.status is OrderStatus.ISSUED
    assert order1.span_id == "SPA" and order1.cable == "CA"
    assert order1.generation == rep.generation
    assert order1.upper_bound == rep.upper_bound
    assert "UPPER_BOUND_EXCEEDS_WARNING_LINE" in order1.reasons
    assert con.current_mode("CA") == MODE_LIMIT

    # 3) 高风险上界保持，仅收回车道封闭权 -> 立即挂起待批（新令，不改旧令）
    con.update_permissions("SPA", closure_authority=False)
    d2 = con.refresh(op, "CA")
    assert d2.kind is DecisionKind.PENDING_APPROVAL and d2.mode == MODE_PENDING
    assert d2.order.order_id == "XL-00002"
    assert d2.order.status is OrderStatus.PENDING_APPROVAL
    assert "NO_LANE_CLOSURE_AUTHORITY" in d2.order.reasons
    assert con.get_order("XL-00001").status is OrderStatus.ISSUED  # 旧令定格

    # 4) 恢复封闭权但扣光绕行额度 -> 同样挂起待批，原因是额度耗尽
    con.update_permissions("SPA", closure_authority=True, detour_quota=0.0)
    d3 = con.refresh(op, "CA")
    assert d3.kind is DecisionKind.PENDING_APPROVAL
    assert d3.order.order_id == "XL-00003"
    assert "DETOUR_QUOTA_EXHAUSTED" in d3.order.reasons
    assert "NO_LANE_CLOSURE_AUTHORITY" not in d3.order.reasons

    # 5) 隔壁桥跨有权限又有绕行额 -> 正常落地限载
    d4 = con.refresh(op, "CB")
    assert d4.kind is DecisionKind.ORDER_ISSUED and d4.mode == MODE_LIMIT
    assert d4.order.order_id == "XL-00004"
    assert d4.order.span_id == "SPB"
    assert d4.order.status is OrderStatus.ISSUED

    # 6) 旧值/旧代次报告（晚到区段之前的低上界快照）报送 -> 代次守卫拒绝，
    #    不得回滚管控，也不得新增令
    stale_report = CableReport(
        cable="CA", generation=12, status=CableStatus.EVALUABLE,
        n_segments=3, n_readings=12, center=300.0, dispersion=2.0,
        standard_error=1.1547, ci_upper=302.26, upper_bound=303.92,
        risk_z=1.959963984540054,
    )
    d_stale = con.submit_report(stale_report)
    assert d_stale.accepted is False and d_stale.kind is DecisionKind.STALE_REJECTED
    assert d_stale.stale is True and d_stale.order is None
    assert len(con.order_ids()) == 4
    assert con.current_mode("CA") == MODE_PENDING  # 维持挂起，不被旧值拉回正常

    # 7) 同代次同权限重复报送 -> 幂等重放 XL-00003，不重复立令
    d_replay = con.refresh(op, "CA")
    assert d_replay.kind is DecisionKind.IDEMPOTENT_REPLAY
    assert d_replay.order.order_id == "XL-00003"
    assert len(con.order_ids()) == 4


def test_each_missing_lever_alone_produces_pending_order():
    op = make_operator_with_narrative()
    # CA 补晚到区段制造高上界
    op.refresh_segment("CA", "A4", make_readings(LATE_SEGMENT, cable="CA", frame_base=30_000))

    con_no_closure = LoadLimitConsole(clock=lambda: "t")
    con_no_closure.register_span(SpanPolicy("S1", WARNING, False, 10.0), bind_cable="CA")
    d = con_no_closure.refresh(op, "CA")
    assert d.kind is DecisionKind.PENDING_APPROVAL
    assert d.order.status is OrderStatus.PENDING_APPROVAL
    assert d.order.reasons[-1] == "NO_LANE_CLOSURE_AUTHORITY"

    con_no_quota = LoadLimitConsole(clock=lambda: "t")
    con_no_quota.register_span(SpanPolicy("S2", WARNING, True, 0.0), bind_cable="CA")
    d = con_no_quota.refresh(op, "CA")
    assert d.kind is DecisionKind.PENDING_APPROVAL
    assert d.order.reasons[-1] == "DETOUR_QUOTA_EXHAUSTED"

    con_both_missing = LoadLimitConsole(clock=lambda: "t")
    con_both_missing.register_span(SpanPolicy("S3", WARNING, False, 0.0), bind_cable="CA")
    d = con_both_missing.refresh(op, "CA")
    assert d.kind is DecisionKind.PENDING_APPROVAL
    assert set(d.order.reasons) >= {"NO_LANE_CLOSURE_AUTHORITY", "DETOUR_QUOTA_EXHAUSTED"}


def test_unassessable_cable_does_not_sign_quantitative_order():
    op = StressRiskOperator()
    op.apply(Reading("CX", "ONLY", 300.0, frame_id=1, sample_id=0))
    con = LoadLimitConsole(clock=lambda: "t")
    con.register_span(SpanPolicy("SX", 305.0, True, 10.0), bind_cable="CX")
    d = con.refresh(op, "CX")
    assert d.kind is DecisionKind.UNASSESSABLE and d.mode == "UNASSESSABLE"
    assert d.order is None and con.order_ids() == ()


def test_order_is_frozen_and_query_by_number_unchanged():
    op = make_operator_with_narrative()
    op.refresh_segment("CA", "A4", make_readings(LATE_SEGMENT, cable="CA", frame_base=40_000))
    con = make_console()
    d1 = con.refresh(op, "CA")
    o1 = con.get_order("XL-00001")
    snapshot = o1.to_dict()

    # 后续权限变更产生新令、批准派生新令，都不能改动老令
    con.update_permissions("SPA", closure_authority=False)
    d2 = con.refresh(op, "CA")
    con.approve_pending("XL-00002", approver="管养处-李工")

    o1_again = con.get_order("XL-00001")
    assert o1_again is o1  # 按号查询拿到同一不可变对象
    assert o1_again.to_dict() == snapshot
    assert o1_again.status is OrderStatus.ISSUED
    assert o1_again.based_on is None

    o2 = con.get_order("XL-00002")
    assert o2.status is OrderStatus.PENDING_APPROVAL  # 批准不回写原挂起令
    approved = con.get_order("XL-00003")
    assert approved.status is OrderStatus.APPROVED and approved.based_on == "XL-00002"
    assert approved.approver == "管养处-李工"

    # frozen dataclass：任何改写尝试都抛错
    with pytest.raises(dataclasses.FrozenInstanceError):
        o1.status = OrderStatus.PENDING_APPROVAL  # type: ignore[misc]

    # 查无此号
    with pytest.raises(KeyError):
        con.get_order("XL-99999")

    # 台账顺序即签署顺序：首张生效令、次张挂起令、批准派生令
    assert list(con.order_ids()) == ["XL-00001", "XL-00002", "XL-00003"]


def test_jsonl_ledger_replay_makes_old_orders_permanently_frozen(tmp_path):
    ledger = tmp_path / "orders.jsonl"
    op = make_operator_with_narrative()
    op.refresh_segment("CA", "A4", make_readings(LATE_SEGMENT, cable="CA", frame_base=50_000))

    con1 = LoadLimitConsole(ledger_path=ledger, clock=lambda: "2026-12-11T09:00:00")
    con1.register_span(SpanPolicy("SPA", WARNING, True, 10.0), bind_cable="CA")
    d1 = con1.refresh(op, "CA")
    order1_snapshot = con1.get_order("XL-00001").to_dict()
    first_line = ledger.read_text(encoding="utf-8").splitlines()[0]

    # 再签一张挂起令并落盘
    con1.update_permissions("SPA", detour_quota=0.0)
    con1.refresh(op, "CA")
    lines_after = ledger.read_text(encoding="utf-8").splitlines()
    assert len(lines_after) == 2
    assert lines_after[0] == first_line  # 老令行一字未动（只追加）

    # 新进程/新台：从 JSONL 原样回放，按号查老令纹丝不动
    con2 = LoadLimitConsole(ledger_path=ledger, clock=lambda: "2026-12-11T10:00:00")
    assert con2.has_order("XL-00001")
    replayed = con2.get_order("XL-00001")
    assert replayed.to_dict() == order1_snapshot
    assert replayed.status is OrderStatus.ISSUED
    assert con2.last_generation("CA") == d1.order.generation  # 代次也回放，旧值不能回滚

    # 独立读取台账同样一致
    ledger_orders = read_ledger(ledger)
    assert [o.order_id for o in ledger_orders] == ["XL-00001", "XL-00002"]
    assert list(ledger_orders[0].measures) == order1_snapshot["measures"]


def test_submit_without_policy_raises():
    con = LoadLimitConsole()
    rep = CableReport(
        cable="X", generation=1, status=CableStatus.EVALUABLE, n_segments=2,
        n_readings=2, center=1.0, dispersion=0.1, standard_error=0.07,
        ci_upper=1.1, upper_bound=1.2, risk_z=1.96,
    )
    with pytest.raises(KeyError):
        con.submit_report(rep)

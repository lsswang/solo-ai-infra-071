"""桥梁管养限载管控台 —— 命令行演示。

运行：
    python -m bridge_risk.console_cli

它用确定性数据完整重演题设叙事：
正常通行 → 晚到区段推高上界 → 签生效限载令 → 收回封闭权挂起 →
绕行额度扣光挂起 → 隔壁有权有额桥跨落地 → 旧代次值被拒 → 老令按号定格。
"""

from __future__ import annotations

from .console import (
    DecisionKind,
    LoadLimitConsole,
    OrderStatus,
    SpanPolicy,
)
from .model import Reading
from .operator import StressRiskOperator

WARNING = 305.0

INITIAL_SPEC = {
    "A1": [300.0, 301.0, 299.0, 300.0],
    "A2": [302.0, 303.0, 301.0, 302.0],
    "A3": [298.0, 299.0, 297.0, 298.0],
}
LATE_SEGMENT = {"A4": [330.0, 332.0, 328.0, 330.0]}
NEIGHBOR_SPEC = {
    "B1": [300.0, 301.0, 299.0, 300.0],
    "B2": [302.0, 303.0, 301.0, 302.0],
    "B3": [298.0, 299.0, 297.0, 298.0],
    "B4": [330.0, 332.0, 328.0, 330.0],
}


def _feed(op: StressRiskOperator, spec: dict, cable: str, frame_base: int) -> None:
    fid = frame_base
    for seg, vals in spec.items():
        for k, v in enumerate(vals):
            fid += 1
            op.apply(Reading(cable=cable, segment=seg, value=v,
                             frame_id=fid, sample_id=k, rev=0))


def _hr(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def _print_report_row(rep) -> None:
    print(
        f"  拉索 {str(rep.cable):<4} 代次 {rep.generation:>3} 区段 {rep.n_segments:>2}  "
        f"读数 {rep.n_readings:>3}  中心 {rep.center:>8.3f}  区段离散 s {rep.dispersion:>6.3f}  "
        f"保守上界 U {rep.upper_bound:>8.3f}  [{rep.status.value}]"
    )


def main() -> int:
    op = StressRiskOperator()
    _feed(op, INITIAL_SPEC, "CA", 0)
    _feed(op, NEIGHBOR_SPEC, "CB", 10_000)

    clock_n = 0

    def clock() -> str:
        nonlocal clock_n
        clock_n += 1
        return f"2026-12-11 08:{clock_n:02d}:00"

    con = LoadLimitConsole(clock=clock)
    con.register_span(
        SpanPolicy("SP-A（主跨 A 索）", WARNING, closure_authority=True, detour_quota=10.0),
        bind_cable="CA",
    )
    con.register_span(
        SpanPolicy("SP-B（邻跨 B 索）", WARNING, closure_authority=True, detour_quota=5.0),
        bind_cable="CB",
    )

    _hr("① 初始巡检：算子读数（独立荷载区段口径，非逐条连采）")
    for rep in op.evaluate_all():
        _print_report_row(rep)
    print(f"  警线 W = {WARNING:.1f}；CA 的 U≈303.9 < W，CB 含极端区段 U≈337 > W")

    _hr("② 管控台首次裁决（CA 尚为正常；CB 高风险但先看 CA 叙事）")
    d = con.refresh(op, "CA")
    print(f"  CA -> {d.kind.value} / 模式 {d.mode}")

    _hr("③ 同一根 CA 拉索晚到区段 A4 补传（4 条高频读数，属同一新荷载波峰）")
    _feed(op, LATE_SEGMENT, "CA", 20_000)
    rep = op.evaluate("CA")
    _print_report_row(rep)
    print(f"  晚到区段把保守上界推过警线：U={rep.upper_bound:.2f} > W={WARNING:.1f}")
    d = con.refresh(op, "CA")
    o = d.order
    print(f"  立即切换 {d.mode}，签署 {o.order_id}（{o.status.value}）")
    print(f"  措施：{'; '.join(o.measures)}")

    _hr("④ 高风险上界保持，仅收回 SP-A 车道封闭权")
    con.update_permissions("SP-A（主跨 A 索）", closure_authority=False)
    d = con.refresh(op, "CA")
    print(f"  -> {d.order.order_id} {d.order.status.value}：{'; '.join(d.order.reasons)}")
    print("  管控台动作：限载令挂起待批，不执行封闭")

    _hr("⑤ 恢复封闭权，但 SP-A 重载绕行许可额度被扣光（0）")
    con.update_permissions("SP-A（主跨 A 索）", closure_authority=True, detour_quota=0.0)
    d = con.refresh(op, "CA")
    print(f"  -> {d.order.order_id} {d.order.status.value}：{'; '.join(d.order.reasons)}")

    _hr("⑥ 隔壁 SP-B 桥跨：封闭权在、绕行额 5 可用 -> 正常落地限载")
    d = con.refresh(op, "CB")
    o = d.order
    print(f"  CB -> {d.mode}，签署 {o.order_id}（{o.status.value}）")
    print(f"  措施：{'; '.join(o.measures)}")

    _hr("⑦ 旧值未刷/过时代次报送（CA 晚到前的旧报告 gen=12，U≈303.9）")
    from .model import CableReport, CableStatus

    stale = CableReport(
        cable="CA", generation=12, status=CableStatus.EVALUABLE, n_segments=3,
        n_readings=12, center=300.0, dispersion=2.0, standard_error=1.1547,
        ci_upper=302.26, upper_bound=303.92, risk_z=1.959963984540054,
    )
    d = con.submit_report(stale)
    print(f"  -> 裁决 {d.kind.value}（accepted={d.accepted}）；当前模式保持 "
          f"{con.current_mode('CA')}，台账令数仍为 {len(con.order_ids())}")

    _hr("⑧ 限载令台账（按号查询，老令永久定格）")
    header = f"  {'令号':<10}{'拉索':<5}{'代次':>4}  {'U':>8} {'W':>7}  {'状态':<18}原因"
    print(header)
    print("  " + "-" * 100)
    for o in con.orders():
        print(f"  {o.order_id:<10}{str(o.cable):<5}{o.generation:>4}  "
              f"{o.upper_bound:>8.2f} {o.warning_line:>7.1f}  {o.status.value:<18}"
              f"{','.join(r.replace('UPPER_BOUND_EXCEEDS_WARNING_LINE', '越警线') for r in o.reasons)}")

    first = con.get_order("XL-00001")
    print(f"\n  按号查 XL-00001：状态={first.status.value}，U={first.upper_bound:.3f}，"
          f"原因={first.reasons}")
    print("  该令为 frozen 不可变记录；后续收权/扣额均以新令 XL-00002/XL-00003 表达，"
          "老令一字未改。")

    _hr("演示完成：三关验收请运行  python verify_gates.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

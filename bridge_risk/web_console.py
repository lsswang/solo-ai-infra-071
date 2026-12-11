"""桥梁管养限载管控台 —— 零依赖 Web 控制台。

启动：
    python -m bridge_risk.web_console [--host 127.0.0.1] [--port 8765]

浏览器打开 http://127.0.0.1:8765 即可：
  * 查看两根拉索的算子保守上界/代次与管控模式；
  * 一键复现「晚到区段越线 → 限载落地」「收回封闭权 → 挂起待批」
    「绕行额度扣光 → 挂起待批」「邻跨有权有额 → 正常落地」「旧代次重放被拒」；
  * 对挂起令执行批准（派生新令，老令定格）；
  * 查看不可变限载令台账。
"""

from __future__ import annotations

import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .console import LoadLimitConsole, SpanPolicy
from .model import CableReport, CableStatus, Reading
from .operator import StressRiskOperator

WARNING = 305.0

INITIAL_SPEC = {
    "A1": [300.0, 301.0, 299.0, 300.0],
    "A2": [302.0, 303.0, 301.0, 302.0],
    "A3": [298.0, 299.0, 297.0, 298.0],
}
LATE_CA = {"A4": [330.0, 332.0, 328.0, 330.0]}
NEIGHBOR_INITIAL = {
    "B1": [300.0, 301.0, 299.0, 300.0],
    "B2": [302.0, 303.0, 301.0, 302.0],
    "B3": [298.0, 299.0, 297.0, 298.0],
}
LATE_CB = {"B4": [330.0, 332.0, 328.0, 330.0]}

SP_A = "SPA"
SP_B = "SPB"
CA = "CA"
CB = "CB"


def _feed(op: StressRiskOperator, spec: dict, cable: str, frame_base: int,
          id_counter: list[int] | None = None) -> int:
    fid = frame_base
    for seg, vals in spec.items():
        for k, v in enumerate(vals):
            fid += 1
            op.apply(Reading(cable=cable, segment=seg, value=v,
                             frame_id=fid, sample_id=k, rev=0))
    return fid


class Dashboard:
    """管控台后端状态（线程安全）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._frame_seq = 100_000
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.op = StressRiskOperator()
            _feed(self.op, INITIAL_SPEC, CA, 0)
            _feed(self.op, NEIGHBOR_INITIAL, CB, 10_000)
            self.console = LoadLimitConsole(clock=self._clock)
            self.console.register_span(
                SpanPolicy(SP_A, WARNING, closure_authority=True, detour_quota=10.0,
                           cable_id=CA),
                bind_cable=CA,
            )
            self.console.register_span(
                SpanPolicy(SP_B, WARNING, closure_authority=True, detour_quota=5.0,
                           cable_id=CB),
                bind_cable=CB,
            )
            self._clock_n = 0
            self._frame_seq = 100_000
            self._last_action = "已重置：CA/CB 均为正常通行初始态"
            # 初始裁决一次，建立代次基线（NORMAL，不立令）
            self.console.refresh(self.op, CA)
            self.console.refresh(self.op, CB)

    def _clock(self) -> str:
        self._clock_n += 1
        return f"2026-12-11T08:{self._clock_n:02d}:{self._clock_n % 60:02d}"

    # ------------------------------------------------------------ actions
    def _inject(self, cable: str, spec: dict) -> None:
        base = self._frame_seq
        self._frame_seq = _feed(self.op, spec, cable, base) + 1
        self.console.refresh(self.op, cable)

    def action(self, payload: dict[str, Any]) -> dict[str, Any]:
        act = payload.get("action")
        with self._lock:
            if act == "reset":
                self.reset()
            elif act == "late_ca":
                self._inject(CA, LATE_CA)
                self._last_action = "CA 晚到区段 A4 补传：保守上界越警线，已切限载管控"
            elif act == "late_cb":
                self._inject(CB, LATE_CB)
                self._last_action = "CB 晚到区段 B4 补传：邻跨高风险，权限额度齐备，正常落地限载"
            elif act == "revoke_closure_a":
                self.console.update_permissions(SP_A, closure_authority=False)
                self.console.refresh(self.op, CA)
                self._last_action = "SP-A 车道封闭权被收回：CA 限载令挂起待批"
            elif act == "exhaust_quota_a":
                self.console.update_permissions(SP_A, detour_quota=0.0)
                self.console.refresh(self.op, CA)
                self._last_action = "SP-A 重载绕行许可扣光：CA 限载令挂起待批"
            elif act == "restore_a":
                self.console.update_permissions(SP_A, closure_authority=True, detour_quota=10.0)
                self.console.refresh(self.op, CA)
                self._last_action = "SP-A 权限与绕行额度恢复：重新裁决（同代次幂等/新指纹立令）"
            elif act == "stale_replay_ca":
                stale = CableReport(
                    cable=CA, generation=12, status=CableStatus.EVALUABLE, n_segments=3,
                    n_readings=12, center=300.0, dispersion=2.0, standard_error=1.1547,
                    ci_upper=302.26, upper_bound=303.92, risk_z=1.959963984540054,
                )
                d = self.console.submit_report(stale)
                self._last_action = (
                    f"旧代次报告重放 -> {d.kind.value}（accepted={d.accepted}），"
                    "管控状态与台账不变"
                )
            elif act == "approve":
                oid = str(payload.get("order_id", ""))
                approver = str(payload.get("approver", "管养处值班员"))
                new_order = self.console.approve_pending(oid, approver)
                self._last_action = f"批准 {oid}：派生生效令 {new_order.order_id}，原令定格"
            else:
                raise ValueError(f"未知动作: {act!r}")
            return self.state_locked()

    # ------------------------------------------------------------ state
    def state(self) -> dict[str, Any]:
        with self._lock:
            return self.state_locked()

    def state_locked(self) -> dict[str, Any]:
        cables = []
        for cid in (CA, CB):
            rep = self.op.evaluate(cid)
            cables.append({
                "report": rep.to_dict(),
                "mode": self.console.current_mode(cid),
                "last_generation": self.console.last_generation(cid),
            })
        spans = []
        for sid in (SP_A, SP_B):
            p = self.console.policy_for(sid)
            spans.append({
                "span_id": sid,
                "label": "主跨 A 索桥跨" if sid == SP_A else "邻跨 B 索桥跨",
                "warning_line": p.warning_line,
                "closure_authority": p.closure_authority,
                "detour_quota": p.detour_quota,
                "cable": p.cable_id,
            })
        decisions = [
            {
                "kind": d.kind.value, "mode": d.mode, "cable": str(d.cable),
                "generation": d.generation, "accepted": d.accepted,
                "order_id": d.order.order_id if d.order else None,
                "reasons": list(d.reasons),
            }
            for d in self.console.decision_log[-12:]
        ]
        return {
            "last_action": self._last_action,
            "warning_line": WARNING,
            "cables": cables,
            "spans": spans,
            "orders": [o.to_dict() for o in self.console.orders()],
            "decisions": decisions,
        }


INDEX_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>桥梁管养限载管控台 · 应力风险算子</title>
<style>
  :root { --bg:#0f172a; --panel:#1e293b; --line:#334155; --txt:#e2e8f0; --muted:#94a3b8;
          --ok:#22c55e; --warn:#f59e0b; --bad:#ef4444; --info:#38bdf8; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:"PingFang SC","Microsoft YaHei",system-ui,sans-serif;
         background:var(--bg); color:var(--txt); }
  header { padding:18px 28px; border-bottom:1px solid var(--line); display:flex;
           align-items:baseline; gap:16px; flex-wrap:wrap; }
  header h1 { font-size:20px; margin:0; }
  header .sub { color:var(--muted); font-size:13px; }
  main { padding:20px 28px 60px; max-width:1280px; margin:0 auto; }
  .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(380px,1fr)); gap:16px; }
  .card { background:var(--panel); border:1px solid var(--line); border-radius:12px; padding:16px 18px; }
  .card h2 { font-size:15px; margin:0 0 12px; color:var(--info); }
  table { width:100%; border-collapse:collapse; font-size:13px; }
  th,td { text-align:left; padding:7px 8px; border-bottom:1px solid var(--line); vertical-align:top; }
  th { color:var(--muted); font-weight:600; white-space:nowrap; }
  .badge { display:inline-block; padding:2px 9px; border-radius:999px; font-size:12px;
           font-weight:700; white-space:nowrap; }
  .b-normal { background:rgba(34,197,94,.15); color:var(--ok); border:1px solid var(--ok); }
  .b-limit { background:rgba(239,68,68,.15); color:var(--bad); border:1px solid var(--bad); }
  .b-pending { background:rgba(245,158,11,.15); color:var(--warn); border:1px solid var(--warn); }
  .b-unassess { background:rgba(148,163,184,.18); color:var(--muted); border:1px solid var(--muted); }
  .b-issued { background:rgba(239,68,68,.15); color:var(--bad); border:1px solid var(--bad); }
  .b-approved { background:rgba(56,189,248,.15); color:var(--info); border:1px solid var(--info); }
  .b-auth-yes { color:var(--ok); } .b-auth-no { color:var(--bad); font-weight:700; }
  .bar { height:8px; background:#0b1226; border-radius:6px; overflow:hidden; min-width:90px; }
  .bar > i { display:block; height:100%; background:linear-gradient(90deg,var(--ok),var(--warn) 60%,var(--bad)); }
  button { cursor:pointer; border:1px solid var(--line); background:#334155; color:var(--txt);
           border-radius:8px; padding:8px 12px; font-size:13px; margin:3px 4px 3px 0; }
  button:hover { border-color:var(--info); }
  button.primary { background:#1d4ed8; border-color:#3b82f6; }
  button.danger { background:#7f1d1d; border-color:#ef4444; }
  button.warn { background:#78350f; border-color:var(--warn); }
  button:disabled { opacity:.45; cursor:not-allowed; }
  .scenario { display:flex; flex-wrap:wrap; gap:6px; }
  .last { margin-top:10px; font-size:13px; color:var(--warn); min-height:20px; }
  .muted { color:var(--muted); font-size:12px; }
  .reasons { color:var(--muted); font-size:11px; max-width:260px; }
  .log { max-height:220px; overflow:auto; font-size:12px; }
  .log div { padding:4px 0; border-bottom:1px dashed var(--line); }
  .pill { font-family:monospace; color:var(--info); }
  footer { color:var(--muted); font-size:12px; padding:18px 28px; border-top:1px solid var(--line); }
  .row2 { display:grid; grid-template-columns:1fr 1fr; gap:16px; }
  @media (max-width:900px){ .row2{grid-template-columns:1fr;} }
</style>
</head>
<body>
<header>
  <h1>🌉 跨江大桥 · 桥梁管养限载管控台</h1>
  <span class="sub">应力风险算子：独立荷载区段口径（挤干高频连采水分）· 保守上界 + 代次守卫 · 限载令不可变台账</span>
  <span style="flex:1"></span>
  <label class="muted"><input type="checkbox" id="auto" checked> 自动刷新 1.5s</label>
  <button onclick="act('reset')">重置情景</button>
</header>
<main>
  <div class="card" style="margin-bottom:16px">
    <h2>规定情景一键演练（对应三关之关二）</h2>
    <div class="scenario">
      <button class="primary" onclick="act('late_ca')">① CA 晚到区段越警线 → 立即限载</button>
      <button class="warn" onclick="act('revoke_closure_a')">② 仅收回 CA 车道封闭权 → 挂起待批</button>
      <button class="warn" onclick="act('exhaust_quota_a')">③ 仅扣光 CA 绕行额度 → 挂起待批</button>
      <button onclick="act('restore_a')">恢复 CA 权限与额度</button>
      <button class="primary" onclick="act('late_cb')">④ 邻跨 CB 有权有额 → 正常落地</button>
      <button class="danger" onclick="act('stale_replay_ca')">⑤ 重放 CA 旧代次值（应被拒）</button>
    </div>
    <div class="last" id="last_action"></div>
  </div>

  <div class="grid">
    <div class="card">
      <h2>拉索风险算子报告</h2>
      <table id="cables"><thead><tr>
        <th>拉索/桥跨</th><th>代次</th><th>区段</th><th>中心</th><th>区段离散 s</th>
        <th>保守上界 U</th><th>U/W</th><th>算子</th><th>管控模式</th>
      </tr></thead><tbody></tbody></table>
      <p class="muted" style="margin-top:8px">U = 中心 + 1.96·s（s 为区段均值间样本 SD，不随区段内连采密度变化）；警线 W 见桥跨策略。</p>
    </div>

    <div class="card">
      <h2>桥跨权限与绕行额度</h2>
      <table id="spans"><thead><tr>
        <th>桥跨</th><th>警线 W</th><th>车道封闭权</th><th>绕行额度</th><th>操作</th>
      </tr></thead><tbody></tbody></table>
      <p class="muted" style="margin-top:8px">U≥W 时须同时具备封闭权与 &gt;0 绕行额度才签发生效限载令；任一缺失即挂起待批。</p>
    </div>
  </div>

  <div class="row2" style="margin-top:16px">
    <div class="card">
      <h2>限载令台账（frozen · 按号永久定格 · JSONL 可回放）</h2>
      <table id="orders"><thead><tr>
        <th>令号</th><th>索</th><th>代次</th><th>U/W</th><th>状态</th><th>原因/措施</th><th>审批</th>
      </tr></thead><tbody></tbody></table>
    </div>
    <div class="card">
      <h2>最近裁决事件</h2>
      <div class="log" id="log"></div>
    </div>
  </div>
</main>
<footer>
  验收：<span class="pill">python verify_gates.py</span>（三关：统计不变量/重复抽样覆盖 · 管控裁决与令定格 · 20万笔&lt;3s、刷新&lt;0.5ms、内存&lt;68MiB）。
  本台为标准库实现的演示界面，后端 API：GET /api/state，POST /api/action。
</footer>

<script>
const MODE_CLASS = {NORMAL_PASSAGE:'b-normal', LOAD_LIMIT_CONTROL:'b-limit',
  PENDING_APPROVAL:'b-pending', UNASSESSABLE:'b-unassessable'};
const MODE_TEXT = {NORMAL_PASSAGE:'正常通行', LOAD_LIMIT_CONTROL:'限载管控',
  PENDING_APPROVAL:'挂起待批', UNASSESSABLE:'暂不可评'};
const STATUS_CLASS = {ISSUED:'b-issued', PENDING_APPROVAL:'b-pending', APPROVED:'b-approved'};
const STATUS_TEXT = {ISSUED:'已生效', PENDING_APPROVAL:'挂起待批', APPROVED:'已批准派生'};
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

async function refresh() {
  try {
    const r = await fetch('/api/state'); const s = await r.json(); render(s);
  } catch (e) { /* 忽略轮询瞬时错误 */ }
}
async function act(action, extra={}) {
  await fetch('/api/action', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({action, ...extra})});
  await refresh();
}
function render(s) {
  document.getElementById('last_action').textContent = '▸ ' + (s.last_action || '');
  const cb = document.querySelector('#cables tbody'); cb.innerHTML = '';
  for (const c of s.cables) {
    const r = c.report, ratio = r.upper_bound / s.warning_line;
    const pct = Math.max(4, Math.min(100, ratio * 60));
    cb.insertAdjacentHTML('beforeend', `<tr>
      <td><b>${esc(r.cable)}</b></td><td class="pill">${r.generation}</td><td>${r.n_segments}</td>
      <td>${r.center.toFixed(2)}</td><td>${r.dispersion.toFixed(3)}</td>
      <td><b>${r.upper_bound.toFixed(2)}</b></td>
      <td><div class="bar"><i style="width:${pct}%"></i></div><span class="muted">${ratio.toFixed(3)}</span></td>
      <td><span class="badge ${r.status==='EVALUABLE'?'b-normal':'b-unassess'}">${r.status==='EVALUABLE'?'可评':'暂不可评'}</span></td>
      <td><span class="badge ${MODE_CLASS[c.mode]||'b-unassess'}">${MODE_TEXT[c.mode]||c.mode}</span></td></tr>`);
  }
  const sb = document.querySelector('#spans tbody'); sb.innerHTML = '';
  for (const p of s.spans) {
    sb.insertAdjacentHTML('beforeend', `<tr>
      <td><b>${esc(p.span_id)}</b><br><span class="muted">${esc(p.label)}</span></td>
      <td>${p.warning_line}</td>
      <td class="${p.closure_authority?'b-auth-yes':'b-auth-no'}">${p.closure_authority?'有权限':'已收回'}</td>
      <td class="${p.detour_quota>0?'b-auth-yes':'b-auth-no'}">${p.detour_quota>0?('剩余 '+p.detour_quota):'已扣光(0)'}</td>
      <td>${p.span_id==='SPA' ? `
        <button onclick="act('revoke_closure_a')" ${p.closure_authority?'':'disabled'}>收封闭权</button>
        <button onclick="act('restore_a')">恢复封闭/额度</button>
        <button onclick="act('exhaust_quota_a')" ${p.detour_quota>0?'':'disabled'}>扣光额度</button>`
        : '<span class="muted">邻跨策略固定齐备</span>'}</td></tr>`);
  }
  const ob = document.querySelector('#orders tbody'); ob.innerHTML = '';
  for (const o of [...s.orders].reverse()) {
    const canApprove = o.status === 'PENDING_APPROVAL';
    ob.insertAdjacentHTML('beforeend', `<tr>
      <td class="pill">${esc(o.order_id)}${o.based_on?`<br><span class="muted">派生自 ${esc(o.based_on)}</span>`:''}</td>
      <td>${esc(o.cable)}</td><td>${o.generation}</td>
      <td>${o.upper_bound.toFixed(1)}/${o.warning_line.toFixed(0)}</td>
      <td><span class="badge ${STATUS_CLASS[o.status]||''}">${STATUS_TEXT[o.status]||o.status}</span></td>
      <td class="reasons">${esc((o.reasons||[]).join('，'))}<br><span class="muted">${esc((o.measures||[]).join('；'))}</span></td>
      <td>${canApprove ? `<button class="primary" onclick="act('approve',{order_id:'${o.order_id}'})">批准</button>`
          : esc(o.approver || '—')}</td></tr>`);
  }
  const log = document.getElementById('log'); log.innerHTML = '';
  for (const d of [...s.decisions].reverse()) {
    log.insertAdjacentHTML('beforeend', `<div>
      <span class="pill">#${d.generation} ${esc(d.cable)}</span>
      <b class="${d.accepted?'':'b-auth-no'}">${esc(d.kind)}</b>
      → ${esc(d.mode)} ${d.order_id?('· <span class="pill">'+esc(d.order_id)+'</span>'):''}
      <span class="muted">${esc((d.reasons||[]).join('，'))}</span></div>`);
  }
}
refresh();
setInterval(() => { if (document.getElementById('auto').checked) refresh(); }, 1500);
</script>
</body>
</html>
"""


def make_handler(dashboard: Dashboard):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:  # 安静一点
            return

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send(200, INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/api/state":
                body = json.dumps(dashboard.state(), ensure_ascii=False).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            else:
                self._send(404, b'{"error":"not found"}', "application/json")

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path != "/api/action":
                self._send(404, b'{"error":"not found"}', "application/json")
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length) or b"{}")
                state = dashboard.action(payload)
                body = json.dumps(state, ensure_ascii=False).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            except Exception as exc:  # 演示台：把错误以 JSON 返回
                body = json.dumps({"error": str(exc)}, ensure_ascii=False).encode("utf-8")
                self._send(400, body, "application/json; charset=utf-8")

    return Handler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="桥梁管养限载管控台 Web 演示")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)

    dashboard = Dashboard()
    server = ThreadingHTTPServer((args.host, args.port), make_handler(dashboard))
    url = f"http://{args.host}:{args.port}/"
    print(f"桥梁管养限载管控台已启动：{url}（Ctrl+C 停止）")
    print("情景按钮对应三关之关二的全部裁决路径。")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

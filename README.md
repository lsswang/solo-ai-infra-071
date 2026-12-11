# 跨江大桥拉索应力风险算子 + 桥梁管养限载管控台

把高频连采读数按**独立荷载区段**归类去重，挤掉「把同一荷载波峰里相依的
几十条读数当独立样本」造成的虚高置信；配套管控台按保守上界、代次、车道
封闭权限与重载绕行额度签署**不可变限载令**。

## 问题机理（为什么纸面稳、复检越界）

同一荷载波峰内的高频连采读数强相依，独立抽样单位是**荷载区段**而不是
瞬时读数。老脚本 `mean ± z·s/√N` 把全部 `N` 条读数当独立样本：

- 同区段连采复制加密 10 倍 → `N×10` → 误差带 `/√10 ≈ 缩 3.16 倍`（叠加
  `ddof=1` 自由度错觉后实测收缩 **3.17~3.19 倍**，即题干所说「三倍多」）；
- 重复抽样实验（`benchmarks/coverage_gate.py`，500 轮）中，旧口径 95%
  区间对真实区段均值的覆盖率只有 **0.286**，十倍加密后崩塌到 **0.076**，
  独立假定把误差带压窄 **5.0×**（加密后 **15.8×**）。

## 算子口径

1. **去重与更正裁决**：`frame_id` 相同判突发重传；同一逻辑采样点
   `sample_id` 上按 `rev` 单调裁决——高序号替换旧值，低序号（含异帧号
   过时帧）拒绝。20 万笔负载中 24,000 重传、12,000 更正、4,000 过时帧
   全部正确对账。
2. **区段压缩**：每个区段把裁决后的读数用稳定 Welford 矩压成**一个均值**
   （区段内连采再多也只贡献一个点，且每区段等权——绝不按读数条数加权，
   否则密度偏差会换个形式回来）。
3. **拉索离散度**：只在 `K` 个区段均值之间算样本 SD（`ddof=1`）。
   - `dispersion = s_between`：真实区段间起伏，十倍加密不变（实测相对变化
     `4.6e-15`）；
   - `standard_error = s_between/√K`、`ci_upper = center + z·SE`：
     **每区段恰一条读数时与常规独立口径逐位同构**（测试精确比对）；
   - `upper_bound = center + risk_z·s_between`（默认 `risk_z=1.959964`）：
     管控台使用的保守应力上界，对单位缩放/零点平移仿射等变。
4. **可评性**：`K<2`（仅一个区段或无有效读数）→ `NOT_EVALUABLE`
   「暂不可评」，不签量化限载令。
5. **数值与更新张力的取舍**：没有用 `n, sum, sum_sq` 全增量方差（零点平移
   到大数后 `sum_sq - n·mean²` 大数相消），也没有每次修订都对全拉索区段
   摘要重跑两遍。热路径采用**两级可替换 Welford**：区段内样本增删替换走
   Welford 逆更新，区段均值变化以 `remove(old)+add(new)` O(1) 同步到拉索
   级矩；单区段补传只触碰该段（遥测 `segments_touched=1`，无全盘重扫）。
   另提供 `recompute_cable()` 两遍 + `math.fsum` 审计基准，20 万笔负载后
   增量与基准相对偏差 **~3e-15**。

## 管控台裁决规则

`LoadLimitConsole.submit_report(report)`（或 `refresh(operator, cable)`
直接拉最新报告，杜绝旧值未刷）：

| 情形 | 裁决 | 令状态/模式 |
|---|---|---|
| 报告代次 < 已见代次（旧值/过时帧重报） | `STALE_REJECTED`，不回滚状态、不立令 | 维持当前模式 |
| 单区段不可评 | `UNASSESSABLE` | 不签量化令 |
| `U < 警线 W` | `NORMAL` | 正常通行 |
| `U ≥ W` 且有车道封闭权 **且** 绕行额度 `>0` | `ORDER_ISSUED` | `ISSUED` / 限载管控落地 |
| `U ≥ W` 但收回封闭权（`closure_authority=False`） | `PENDING_APPROVAL` | `PENDING_APPROVAL` / 挂起待批 |
| `U ≥ W` 但绕行额度扣光（`detour_quota=0`） | `PENDING_APPROVAL` | 同上（原因码区分） |

- 同代次同权限快照重复报送按幂等重放，不重复立令；
- 权限/额度变更通过 `update_permissions()` 登记后重新裁决，每次状态变化
  **追加新令**；
- `Order` 是 `frozen=True` 不可变记录，按号 `get_order()` 永远拿到原对象；
  批准挂起令会派生一张 `APPROVED` 新令（`based_on` 指向原令），原令不动；
- 可选 JSONL 追加台账：重启后原样回放，老令按号查询纹丝不动
  （`tests/test_console.py::test_jsonl_ledger_replay_...` 覆盖）。

## 一键验收（三关）

```bash
python verify_gates.py          # pytest 全量 + 覆盖率证据 + 负载硬指标，汇总三关
# 或分步：
python -m pytest tests/ -q      # 36 项：算子不变量 / 覆盖率阈值 / 管控台 / 负载子进程
python benchmarks/coverage_gate.py
python benchmarks/load_gate.py
python -m bridge_risk.console_cli   # 管控台叙事演示（命令行）
python -m bridge_risk.web_console   # 零依赖 Web 管控台 http://127.0.0.1:8765
bash run_gates.sh
```

Web 管控台提供可视化的情景按钮：晚到区段越线、收回封闭权、扣光绕行额度、
邻跨落地、旧代次重放被拒、挂起令批准（派生新令）与不可变台账浏览，后端
`GET /api/state`、`POST /api/action` 为同一套 `LoadLimitConsole` 逻辑。

本机实测（单 CPU 容器、Python 3.11、纯标准库核心）：

| 关口 | 指标 | 要求 | 实测 |
|---|---|---|---|
| 关一 | 十倍加密离散度相对变化 | ≈0 | `4.6e-15` |
| 关一 | 正确区间覆盖率（500 轮） | 接近名义 | 基础/加密均 **0.934** |
| 关一 | 旧口径覆盖率 | 显著欠覆盖 | **0.286 / 0.076**（基础/加密） |
| 关一 | 单点退化 / 仿射等变 / 不可评 / 重排基准 | 全部通过 | 28 项算子测试 |
| 关二 | 跃升/旧值/缺权/扣额/邻跨/定格 | 全部正确立令 | 8 项控制台+覆盖+子进程测试 |
| 关三 | 200,000 笔流式处理 | < 3 s | **0.331 s** |
| 关三 | 单区段局部刷新 p99 | < 0.5 ms | **0.00096 ms**（max 34µs） |
| 关三 | 峰值 RSS（ru_maxrss） | < 68 MiB | **51.9 MiB** |

## 代码布局

```
bridge_risk/
  model.py         Reading / CableReport / Order 之外的领域模型与枚举
  stats.py         Welford 可替换稳定矩、norm_ppf、两遍 fsum 基准
  operator.py      StressRiskOperator：去重裁决、两级区段矩、evaluate/audit/refresh
  console.py       LoadLimitConsole / SpanPolicy / frozen Order / JSONL 台账
  loadgen.py       恰好 200,000 笔的确定性混合负载生成器
  console_cli.py   管控台叙事演示（python -m bridge_risk.console_cli）
  web_console.py   零依赖 Web 管控台（python -m bridge_risk.web_console）
benchmarks/
  coverage_gate.py 重复抽样覆盖实验（关一证据，可独立运行）
  load_gate.py     20 万笔计时 + 刷新时延 + RSS 断言（关三证据，输出 JSON）
tests/
  test_operator.py             关一全部不变量（28 项）
  test_coverage_experiment.py   覆盖率阈值固化
  test_console.py               关二全部裁决与定格场景
  test_gate3_load_subprocess.py 子进程跑 load_gate，校验 3s/0.5ms/68MiB
verify_gates.py    三关编排器（退出码即验收结论）
run_gates.sh       全流程脚本
```

## 最小 API 示例

```python
from bridge_risk import StressRiskOperator, Reading, LoadLimitConsole, SpanPolicy

op = StressRiskOperator()
op.ingest_stream([
    Reading(cable="C1", segment="LOAD-007", value=312.4,
            frame_id=9001, sample_id=0, rev=0),
    # ... 同区段几十条高频连采、重传、更正帧均可混入
])
report = op.evaluate("C1")
if report.status.value == "NOT_EVALUABLE":
    ...  # 只有一个荷载区段，暂不可评

console = LoadLimitConsole(ledger_path="orders.jsonl")
console.register_span(SpanPolicy("SPAN-A", warning_line=320.0,
                                  closure_authority=True, detour_quota=8.0),
                       bind_cable="C1")
decision = console.refresh(op, "C1")   # 读最新代次与保守上界并签令
print(decision.mode, decision.order.order_id if decision.order else None)
print(console.get_order(decision.order.order_id))  # 永久定格
```

## 设计边界与说明

- `frame_id` 按全局帧唯一号契约去重（监测帧号通常全局/全流唯一）；
  即使重传使用了新帧号，只要 `(sample_id, rev)` 相同或更旧，更正裁决层
  仍会去重/拒绝，不会重复计入区段均值。
- 算子核心与验收脚本零第三方依赖（`numpy/pytest` 仅测试环境可用，核心
  不导入），因此 68 MiB 内存测量是纯解释器 + 紧凑摘要结构的真实峰值。
- `risk_z`、`ci_z` 可按管养规范调整；默认 1.959964（双侧 95% 上端点）。
  控制台警线/权限/额度全部由 `SpanPolicy` 注入，阈值与统计常数解耦。

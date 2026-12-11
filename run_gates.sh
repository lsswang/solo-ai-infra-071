#!/usr/bin/env bash
# 三关同过验收入口：bash run_gates.sh
#   关一  算子不变量 + 500 轮重复抽样覆盖（pytest + coverage_gate）
#   关二  管控台裁决与限载令定格（pytest）
#   关三  20 万笔 <3s、单区段刷新 <0.5ms、内存 <68MiB（load_gate 独立进程实测）
set -euo pipefail
cd "$(dirname "$0")"

echo "########## 全套 pytest ##########"
python3 -m pytest tests/ -q

echo
echo "########## 第一关证据：重复抽样覆盖 ##########"
python3 benchmarks/coverage_gate.py

echo
echo "########## 第三关证据：20 万笔负载 / 时延 / 内存 ##########"
python3 benchmarks/load_gate.py

echo
echo "########## 管控台叙事演示 ##########"
python3 -m bridge_risk.console_cli

echo
echo "全部三关验收脚本执行完毕。"

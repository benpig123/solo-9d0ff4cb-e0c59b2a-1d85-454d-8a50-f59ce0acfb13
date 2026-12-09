#!/usr/bin/env bash
# 一键自测: 编译/仿真/参考模型对照(连续扫描演示 + 随机回归 + 中途复位) + Yosys 综合。
# 在工程根目录执行: ./tools/selftest.sh
set -euo pipefail

ROOT_DIR=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT_DIR"
BUILD=build
mkdir -p "$BUILD"

echo "== [1/5] 生成连续扫描演示激励 =="
python3 demos/gen_demo.py

echo "== [2/5] 连续扫描演示: Icarus 仿真 =="
bash sim/run_sim.sh demos/demo_continuous.stim "$BUILD/demo"

echo "== [3/5] 参考模型逐拍对照(采样/轮次/延迟/确认位图/歧义位图) =="
python3 tools/refmodel.py demos/demo_continuous.stim "$BUILD/demo/trace.jsonl"

echo "== [4/5] 随机回归 + 中途复位回归 =="
python3 -I tools/gen_random.py --rounds 12 --seed 20261208 > "$BUILD/random.stim"
bash sim/run_sim.sh "$BUILD/random.stim" "$BUILD/random"
python3 tools/refmodel.py "$BUILD/random.stim" "$BUILD/random/trace.jsonl"

# 第二轮随机: 中途复位, 验证丢弃未输出轮次/清空状态/从第一行重扫
python3 -I tools/gen_random.py --rounds 10 --seed 777 > "$BUILD/reset.stim"
bash sim/run_sim.sh "$BUILD/reset.stim" "$BUILD/reset" +RESET_AT=27
python3 tools/refmodel.py "$BUILD/reset.stim" "$BUILD/reset/trace.jsonl" --reset-at 27

# 第三轮随机: 复位恰在末行采样拍(第 8 拍), 专门回归"待发帧被复位作废、
# 不报漏帧"的边界(旧参考模型曾在此场景误报漏帧)
python3 -I tools/gen_random.py --rounds 4 --seed 808 > "$BUILD/reset8.stim"
bash sim/run_sim.sh "$BUILD/reset8.stim" "$BUILD/reset8" +RESET_AT=8
python3 tools/refmodel.py "$BUILD/reset8.stim" "$BUILD/reset8/trace.jsonl" --reset-at 8

# 针对性复位/漏帧/重帧/错帧分类回归(纯 iverilog + 参考模型, 无 Flask)
python3 -I tools/reg_reset.py

# 随机差分模糊: 随机长度/按键/复位拍(含末行拍复位作废待发帧), 30 组
python3 -I tools/fuzz_compare.py --trials 30

echo "== [5/5] Yosys 综合: 可综合性 + 无锁存器 + 单元统计 =="
if command -v yosys >/dev/null 2>&1; then
    mkdir -p reports
    yosys -s synth/synth.ys > "$BUILD/yosys_log.txt" 2>&1
    cp "$BUILD/yosys_log.txt" reports/synth_report.txt
    grep -E "Number of cells|Found and reported" "$BUILD/yosys_log.txt" || true
    echo "综合网表: build/synth_netlist.json; 报告归档: reports/synth_report.txt"
else
    echo "跳过: 未安装 yosys"
fi

echo
echo "ALL SELFTESTS PASSED"

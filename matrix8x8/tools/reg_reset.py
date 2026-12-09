#!/usr/bin/env python3
"""扫描模块仿真对照的针对性回归(不含 Flask, 仅 iverilog + refmodel)。

覆盖规格:
  T1 复位恰在末行采样拍(第 8 拍): 待发帧作废, 不报漏帧; 复位前无已出帧
  T2 复位前已出帧照常核对; 复位后从 row0、frame_id=1、确认状态全松(held=0)重扫
  T3 复位拍在轮次中途: 残轮不验帧, 复位后重扫
  T4 激励结束后未取消的整轮: 末行采样后 1..8 拍时限内核对, 帧照常输出
  T5 残轮(不足八行读数)不产生受检帧
  T6 人为篡改 trace 模拟漏帧/重帧/错帧/超时, 比对器必须分别报错
"""
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
from refmodel import compare, parse_stim  # noqa: E402

RUN_SIM = os.path.join(ROOT, "sim", "run_sim.sh")


def write_stim(work, rows_hex):
    os.makedirs(work, exist_ok=True)
    path = os.path.join(work, "stim.txt")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(rows_hex) + "\n")
    return path


def run_sim(stim_path, work, reset_at=None):
    out_dir = os.path.join(work, "sim")
    cmd = ["bash", RUN_SIM, stim_path, out_dir]
    if reset_at is not None:
        cmd.append(f"+RESET_AT={reset_at}")
    proc = subprocess.run(cmd, capture_output=True, text=True, cwd=ROOT)
    if proc.returncode != 0:
        raise RuntimeError(f"仿真失败:\n{proc.stdout}\n{proc.stderr}")
    return os.path.join(out_dir, "trace.jsonl")


def load_trace(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def dump_trace(path, events):
    with open(path, "w", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev) + "\n")


PASS, FAIL = 0, 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


def main():
    work = tempfile.mkdtemp(prefix="matrix8x8_reg_")
    print(f"工作目录: {work}")

    # 某轮 r2c3 按下的八行读数(低有效): 仅 row2 的 bit3=0 -> 0xF7
    round_key = ["FF", "FF", "F7", "FF", "FF", "FF", "FF", "FF"]
    all_up = ["FF"] * 8

    # ---------- T1: 8 拍 + 复位在第 8 拍(网页复现场景) ----------
    print("T1 复位在第 8 拍, 待发帧作废, 不报漏帧")
    stim = write_stim(work + "/t1", all_up)
    trace = run_sim(stim, work + "/t1", reset_at=8)
    res = compare(stim, trace, reset_at=8)
    check("整体 PASS", res["ok"], res["errors"])
    check("受检帧为 0", res["n_frames"] == 0)
    check("取消帧记录 1 条且指向末行拍 8",
          len(res["canceled"]) == 1 and res["canceled"][0]["last_row_cycle"] == 8
          and res["canceled"][0]["would_have_cycle"] == 9)
    check("DUT 实测 0 帧",
          len([e for e in load_trace(trace) if e["event"] == "frame"]) == 0)
    check("采样仍为 8 拍 row0..row7",
          res["n_cycles_modeled"] == 8
          and [s["row"] for s in res["samples"]] == list(range(8)))

    # ---------- T2: 复位前帧照常核对, 复位后 row0/帧号1/全松 ----------
    # 拍数预算: 8(首段) + 3(复位窗口照常消耗) + 8(第二段) = 19 拍
    print("T2 19 拍 + 复位在第 8 拍: 前帧取消, 第二段从 row0/轮次1/全松重扫")
    stim = write_stim(work + "/t2", round_key + ["FF"] * 3 + round_key)
    trace = run_sim(stim, work + "/t2", reset_at=8)
    res = compare(stim, trace, reset_at=8)
    check("整体 PASS", res["ok"], res["errors"])
    check("整轮 2、受检帧 1、取消帧 1",
          res["rounds_completed"] == 2 and res["n_frames"] == 1
          and len(res["canceled"]) == 1)
    frames = [e for e in load_trace(trace) if e["event"] == "frame"]
    # 复位窗口占 cycle 9..11: 第二段采样拍 12..19, 末行拍 19, 出帧拍 20
    check("DUT 仅出 1 帧, frame_id=1, 在 cycle 20(末行拍19+1)",
          len(frames) == 1 and frames[0]["frame_id"] == 1
          and frames[0]["cycle"] == 20 and frames[0]["latency"] == 1)
    # 第二段从 row0 起: 采样拍 12..19 的行号必须是 0..7
    samples = [e for e in load_trace(trace) if e["event"] == "sample"]
    post = [s["row"] for s in samples if s["cycle"] >= 12]
    check("复位后首个采样拍为 row0 且连续 0..7", post == list(range(8)), str(post))
    # 第二段 held 已清空: 该轮含鬼键矩形时歧义键应沿用"松开"。
    # 构造 2x2 矩形(r0,r2 x c0,c3)验证 held=0 -> 歧义三角确认值为 0
    ghost_round = ["F6", "FF", "F6", "FF", "FF", "FF", "FF", "FF"]  # 四交点按下
    stim_g = write_stim(work + "/t2g", all_up + ["FF"] * 3 + ghost_round)
    trace_g = run_sim(stim_g, work + "/t2g", reset_at=8)
    res_g = compare(stim_g, trace_g, reset_at=8)
    check("复位后鬼键轮整体 PASS", res_g["ok"], res_g["errors"])
    g_frames = [e for e in load_trace(trace_g) if e["event"] == "frame"]
    check("歧义四键确认值沿用全松(confirmed=0), ambiguous 含 4 个键",
          len(g_frames) == 1 and int(g_frames[0]["confirmed"], 2) == 0
          and g_frames[0]["ambiguous"].count("1") == 4,
          str(g_frames))

    # ---------- T3: 复位在轮次中途(第 5 拍) ----------
    print("T3 复位在第 5 拍(轮次中途): 残轮不验帧, 之后重扫")
    rows = round_key + round_key            # 16 拍
    stim = write_stim(work + "/t3", rows)
    trace = run_sim(stim, work + "/t3", reset_at=5)
    res = compare(stim, trace, reset_at=5)
    check("整体 PASS", res["ok"], res["errors"])
    check("第一段残轮无帧, 第二段整轮 1 帧", res["n_frames"] == 1
          and res["canceled"] == [])
    samples = [e for e in load_trace(trace) if e["event"] == "sample"]
    rows_seq = [s["row"] for s in samples]
    check("行序 0..4 后复位接 0..7", rows_seq == [0, 1, 2, 3, 4] + list(range(8)),
          str(rows_seq))
    check("残轮统计 0(第二段恰好凑满八行)", res["partial_final_rows"] == 0)

    # ---------- T4: 末轮未取消, 激励耗尽后仍按 1..8 拍时限核对 ----------
    print("T4 无复位 16 拍: 末轮帧在末行拍后 1 拍出, 时限核对生效")
    stim = write_stim(work + "/t4", round_key + all_up)
    trace = run_sim(stim, work + "/t4")
    res = compare(stim, trace)
    check("整体 PASS", res["ok"], res["errors"])
    check("2 个受检帧, 实测延迟均为 1 且 <=8",
          res["n_frames"] == 2
          and all(fc["measured_latency"] == 1 for fc in res["frame_checks"]))
    check("帧号 1,2 连续", [f["frame_id"] for f in res["frames"]] == [1, 2])

    # ---------- T5: 残轮不足八行, 不验帧 ----------
    print("T5 11 拍(1 整轮 + 3 行残轮): 仅 1 个受检帧, 残轮行数=3")
    stim = write_stim(work + "/t5", round_key + ["FF", "F7", "FF"])
    trace = run_sim(stim, work + "/t5")
    res = compare(stim, trace)
    check("整体 PASS", res["ok"], res["errors"])
    check("受检帧 1、残轮 3 行",
          res["n_frames"] == 1 and res["partial_final_rows"] == 3)

    # ---------- T6: 篡改 trace -> 漏帧/重帧/错帧/超时必须报错 ----------
    print("T6 比对器错误分类: 漏帧 / 重帧 / 错帧(位图/拍次) / 超时")
    stim = write_stim(work + "/t6", round_key + all_up + round_key)
    trace = run_sim(stim, work + "/t6")
    good = load_trace(trace)
    good_frames = [e for e in good if e["event"] == "frame"]

    # T6a 删掉第二帧 -> 漏帧
    tampered = [e for e in good if not (
        e["event"] == "frame" and e["frame_id"] == 2)]
    p = os.path.join(work, "t6", "trace_missing.jsonl")
    dump_trace(p, tampered)
    r = compare(stim, p)
    check("漏帧被检出且整体 FAIL",
          not r["ok"] and any("漏帧" in e for e in r["errors"]),
          r["errors"])

    # T6b 复制第一帧 -> 重帧(同段 frame_id 重复 + 多余帧)
    tampered = good + [dict(good_frames[0])]
    p = os.path.join(work, "t6", "trace_dup.jsonl")
    dump_trace(p, tampered)
    r = compare(stim, p)
    check("重帧被检出",
          not r["ok"] and any("重帧" in e for e in r["errors"]),
          r["errors"])

    # T6c 翻转确认位图某一位 -> 错帧
    tampered = [dict(e) for e in good]
    for e in tampered:
        if e["event"] == "frame" and e["frame_id"] == 1:
            e["confirmed"] = "1" + e["confirmed"][1:]
    p = os.path.join(work, "t6", "trace_wrong.jsonl")
    dump_trace(p, tampered)
    r = compare(stim, p)
    check("确认位图错帧被检出",
          not r["ok"] and any("错帧" in e and "确认位图" in e for e in r["errors"]),
          r["errors"])

    # T6d 把出帧拍后移 10 拍 -> 超 1..8 拍时限
    tampered = [dict(e) for e in good]
    for e in tampered:
        if e["event"] == "frame" and e["frame_id"] == 1:
            e["cycle"] += 10
    p = os.path.join(work, "t6", "trace_late.jsonl")
    dump_trace(p, tampered)
    r = compare(stim, p)
    check("超时错帧被检出(1..8 拍时限)",
          not r["ok"] and any("出帧超时" in e for e in r["errors"]),
          r["errors"])

    # T6e 歧义位图错误 -> 错帧
    tampered = [dict(e) for e in good]
    for e in tampered:
        if e["event"] == "frame" and e["frame_id"] == 3:
            e["ambiguous"] = ("1" * 8) + e["ambiguous"][8:]
    p = os.path.join(work, "t6", "trace_amb.jsonl")
    dump_trace(p, tampered)
    r = compare(stim, p)
    check("歧义位图错帧被检出",
          not r["ok"] and any("歧义位图" in e for e in r["errors"]),
          r["errors"])

    print()
    print(f"回归结果: PASS={PASS} FAIL={FAIL}")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()

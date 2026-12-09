#!/usr/bin/env python3
"""8x8 矩阵扫描的独立参考模型 + Icarus trace 比对器。

参考模型按规格独立实现:
  - 每 8 拍一轮, 列读数低有效(col_n), 1=按下取反;
  - 任意两行两列四交点全按下 => 四键歧义, 沿用上一轮确认状态;
  - 其余键按本轮读数更新;
  - 复位丢弃未输出轮次(含"末行已采样、帧尚未发出"的待发帧)、清空确认
    状态、从第一行重扫, 帧号重新从 1 计;
  - 输出在末行采样后 1 拍产生(规格时限 1..8 拍), 每轮一次。

拍号/复位约定与 testbench 完全一致:
  - 初始 3 拍复位不消耗激励; 激励第 0 条对齐复位后 row0 采样拍(cycle 1)。
  - 每条激励对应一个 DUT 活动拍; 中途复位窗口(3 拍)照常消耗 3 条激励但
    不采样。**即使激励在复位当拍耗尽, 3 拍复位窗口仍会走完**, 窗口内
    待发帧一律作废(与 DUT 的同步复位行为一致), 不会被误报成漏帧。
  - 末行(row7)采样拍计算鬼键与确认值, 帧事件在下一拍产生(latency=1);
    若下一拍落入复位窗口(即复位拍 == 末行采样拍), 该帧被复位抑制。

用法:
  refmodel.py stim.txt trace.jsonl [--reset-at CYC] [--n N]
退出码 0 = 全部一致, 1 = 有差异。
"""
import argparse
import json
import sys

ROW_N = COL_N = 8
FRAME_DEADLINE = 8          # 末行采样后出帧时限: 1..8 拍
RESET_WINDOW = 3            # 中途同步复位窗口拍数(与 testbench 一致)


def parse_stim(path, n=None):
    """解析激励文件: 每行 2 位十六进制(低有效列读数), # 注释, 空行跳过。"""
    stim = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            stim.append(int(line, 16) & 0xFF)
    if n is not None:
        stim = stim[:n]
    return stim


def ghost_map_of(round_pressed):
    """round_pressed: 8x8 的 0/1 矩阵(1=按下)。返回 64 位歧义位图(int)。

    位序与 RTL 一致: 键(r,c) -> bit (r*8+c), 即 bit0=r0c0, bit63=r7c7;
    bitstr 从左到右为 r7c7..r0c0。
    """
    ghost = 0
    for r1 in range(ROW_N):
        for r2 in range(r1 + 1, ROW_N):
            for c1 in range(COL_N):
                for c2 in range(c1 + 1, COL_N):
                    if (round_pressed[r1][c1] and round_pressed[r1][c2]
                            and round_pressed[r2][c1] and round_pressed[r2][c2]):
                        for r in (r1, r2):
                            for c in (c1, c2):
                                ghost |= 1 << (r * COL_N + c)
    return ghost


def bitstr(value, width=64):
    """与 testbench 的 %064b 一致: 索引 0 在最右, 字符串左为高位。"""
    return format(value & ((1 << width) - 1), f"0{width}b")


def reference_frames(stim, reset_at=None):
    """逐沿仿真参考模型, 拍号约定与 testbench 完全一致。

    返回 dict:
      frames            受检帧(仅给足八行读数、且未被复位取消的整轮),
                        每帧含末行采样拍 last_row_cycle, 供 1..8 拍时限核对
      canceled          被复位取消的待发帧(记录末行拍/本应出帧拍/复位拍)
      sample_rows       采样拍 -> 行号映射
      resets            复位窗口列表
      rounds_completed  给足八行读数的整轮数(含被取消帧的轮次)
      partial_final_rows 激励结束时未满八行的残轮已采样行数(不验帧)
    """
    held = 0                       # 上次确认状态
    frames = []
    canceled = []
    resets = []
    sample_rows = {}
    cyc = 0
    row = 0
    frame_id = 0
    rounds_completed = 0
    round_pressed = [[0] * COL_N for _ in range(ROW_N)]
    pending = None                 # 下一拍待发的帧
    reset_left = 0
    epoch = 0                      # 扫描段号: 每经过一次复位 +1
    n = len(stim)
    i = 0

    # 与 testbench 同构: 激励耗尽后, 若复位窗口尚未走完则继续走完。
    # 窗口内不再采样/出帧, 待发帧作废, 状态与行指针在窗口结束时归零。
    while i < n or reset_left > 0:
        if reset_left > 0:
            # 复位窗口拍(共 3 拍): 激励照常消耗(不足则空转)但不采样,
            # 待发帧被清空; 窗口结束后行指针/确认状态/帧号全部归零,
            # 下一采样拍从 row0、轮次 1 重新开始。
            cyc += 1
            if i < n:
                i += 1
            reset_left -= 1
            if pending is not None:
                canceled.append({
                    "round": pending["round"],
                    "epoch": pending["epoch"],
                    "last_row_cycle": pending["last_row_cycle"],
                    "would_have_cycle": pending["cycle"],
                    "reset_at": reset_at,
                })
                pending = None
            if reset_left == 0:
                row = 0
                held = 0
                frame_id = 0
                round_pressed = [[0] * COL_N for _ in range(ROW_N)]
            continue

        cyc += 1
        col_n = stim[i]
        i += 1

        # 上一拍末行产生的帧在本拍输出(复位前已出的帧照常保留)
        if pending is not None:
            frames.append(pending)
            pending = None

        sample_rows[cyc] = row
        pressed = (~col_n) & 0xFF
        # 与 RTL 一致: sample_view[r][c] 取列总线的 bit c,
        # 即列 c 的按下状态 = pressed 的第 c 位。
        round_pressed[row] = [(pressed >> c) & 1 for c in range(COL_N)]

        if row == ROW_N - 1:
            ghost = ghost_map_of(round_pressed)
            raw = 0
            for r in range(ROW_N):
                for c in range(COL_N):
                    if round_pressed[r][c]:
                        raw |= 1 << (r * COL_N + c)
            confirmed = (raw & ~ghost) | (held & ghost)
            held = confirmed
            rounds_completed += 1
            frame_id += 1
            # 与 testbench 的下降沿观测约定一致: 帧在末行拍的下一拍被记录,
            # 记录拍号就是 cyc+1(末行拍 cyc, 帧流水在其后第一个沿可见)
            pending = {
                "event": "frame",
                "cycle": cyc + 1,
                "frame_id": frame_id,
                "round": rounds_completed,
                "epoch": epoch,
                "last_row_cycle": cyc,
                "latency": 1,
                "confirmed": bitstr(confirmed),
                "ambiguous": bitstr(ghost),
                "_raw": bitstr(raw),
            }
            row = 0
            round_pressed = [[0] * COL_N for _ in range(ROW_N)]
        else:
            row += 1

        # 本拍采样后进入 3 拍复位窗口(与 testbench 无条件一致;
        # 即使这是最后一条激励, 窗口也由 while 条件保证走完)
        if reset_at is not None and cyc == reset_at:
            reset_left = RESET_WINDOW
            resets.append({
                "at_cycle": cyc,
                "window": [cyc + 1, cyc + RESET_WINDOW],
                "epoch_after": epoch + 1,
            })
            epoch += 1

    # 激励耗尽且无复位窗口: 末轮的待发帧仍会输出(无复位抑制)
    if pending is not None:
        frames.append(pending)

    return {
        "frames": frames,
        "canceled": canceled,
        "sample_rows": sample_rows,
        "resets": resets,
        "rounds_completed": rounds_completed,
        # 残轮: 已采样但凑不齐八行的轮次, 规格规定不验帧
        "partial_final_rows": row,
    }


def _epoch_of_cycle(cycle, resets):
    """按复位窗口把出帧拍归入扫描段(段号从 0 起, 每次复位后 +1)。"""
    epoch = 0
    for r in resets:
        if cycle > r["at_cycle"]:
            epoch = r["epoch_after"]
    return epoch


def compare(stim_path, trace_path, reset_at=None, n=None):
    stim = parse_stim(stim_path, n)
    ref = reference_frames(stim, reset_at)
    exp_frames = ref["frames"]
    sample_rows = ref["sample_rows"]

    with open(trace_path, "r", encoding="utf-8") as fh:
        got_events = [json.loads(line) for line in fh if line.strip()]

    errors = []
    got_samples = [e for e in got_events if e["event"] == "sample"]
    got_frames = [e for e in got_events if e["event"] == "frame"]

    # 1) 采样行号/拍数对照
    for ev in got_samples:
        exp_row = sample_rows.get(ev["cycle"])
        if exp_row is None:
            errors.append(f"cycle {ev['cycle']}: 意外的采样事件")
        elif exp_row != ev["row"]:
            errors.append(
                f"cycle {ev['cycle']}: 行号不符 DUT={ev['row']} ref={exp_row}")
        # 列读数回查: pressed 必须是 col_n 的取反
        if ev["pressed"] != bitstr(((~int(ev["col_n"], 2)) & 0xFF), 8):
            errors.append(f"cycle {ev['cycle']}: pressed 与 col_n 取反不一致")
    if len(got_samples) != len(sample_rows):
        errors.append(
            f"采样拍数不符 DUT={len(got_samples)} ref={len(sample_rows)}")

    # 2) 帧对照: 按出帧顺序逐个配对, 区分漏帧/重帧/错帧;
    #    只对给足八行读数且未被取消的整轮(exp_frames)验帧。
    frame_checks = []
    n_pair = min(len(got_frames), len(exp_frames))
    for idx in range(n_pair):
        got = got_frames[idx]
        exp = exp_frames[idx]
        problems = []

        # 实测出帧拍次 + 末行采样后 1..8 拍时限
        measured_latency = got["cycle"] - exp["last_row_cycle"]
        if got.get("last_row_cycle") is not None \
                and got.get("last_row_cycle") != exp["last_row_cycle"]:
            problems.append(
                f"末行采样拍不符: DUT={got.get('last_row_cycle')} "
                f"ref={exp['last_row_cycle']}")
        if not (1 <= measured_latency <= FRAME_DEADLINE):
            problems.append(
                f"出帧超时: 末行采样拍 {exp['last_row_cycle']} 后第 "
                f"{measured_latency} 拍才出帧, 超出 1..{FRAME_DEADLINE} 拍时限")
        if got.get("latency") != measured_latency:
            problems.append(
                f"latency 字段不符: trace 自报 {got.get('latency')}, "
                f"按拍次推算应为 {measured_latency}")
        if got["cycle"] != exp["cycle"]:
            problems.append(
                f"出帧拍次不符: DUT={got['cycle']} ref={exp['cycle']}")
        if got.get("frame_id") != exp["frame_id"]:
            problems.append(
                f"帧号不符: DUT={got.get('frame_id')} ref={exp['frame_id']}"
                f"(复位后帧号应重新从 1 计)")
        for key, label in (("confirmed", "确认位图"), ("ambiguous", "歧义位图")):
            if got.get(key) != exp[key]:
                problems.append(f"{label}不符: DUT={got.get(key)} ref={exp[key]}")

        if problems:
            errors.append(
                f"错帧: 轮 {exp['round']}(frame_id={exp['frame_id']}, "
                f"末行拍 {exp['last_row_cycle']}): " + "; ".join(problems))
        frame_checks.append({
            "index": idx + 1,
            "ok": not problems,
            "got": got,
            "expected": exp,
            "measured_latency": measured_latency,
            "problems": problems,
            "confirmed_mismatch": bitstr(
                int(got.get("confirmed", "0" * 64), 2)
                ^ int(exp["confirmed"], 2)),
            "ambiguous_mismatch": bitstr(
                int(got.get("ambiguous", "0" * 64), 2)
                ^ int(exp["ambiguous"], 2)),
        })

    # 漏帧: 参考模型期望(整轮未取消)而 DUT 未输出
    for exp in exp_frames[n_pair:]:
        problems = ["漏帧"]
        errors.append(
            f"漏帧: 轮 {exp['round']}(frame_id={exp['frame_id']}) 应在 "
            f"cycle {exp['cycle']}(末行拍 {exp['last_row_cycle']} 后 1 拍)出帧, "
            f"DUT 未输出")
        frame_checks.append({
            "index": len(frame_checks) + 1,
            "ok": False,
            "got": None,
            "expected": exp,
            "measured_latency": None,
            "problems": problems,
            "confirmed_mismatch": "1" * 64,
            "ambiguous_mismatch": "1" * 64,
        })

    # 重帧/多余帧: DUT 输出了参考模型没有的帧
    for got in got_frames[n_pair:]:
        errors.append(
            f"重帧/多余帧: DUT 在 cycle {got['cycle']} 输出 "
            f"frame_id={got.get('frame_id')}, 参考模型无对应整轮帧"
            f"(注意: 被复位取消的待发帧不应输出)")
        frame_checks.append({
            "index": len(frame_checks) + 1,
            "ok": False,
            "got": got,
            "expected": None,
            "measured_latency": None,
            "problems": ["重帧/多余帧"],
            "confirmed_mismatch": "0" * 64,
            "ambiguous_mismatch": "0" * 64,
        })

    # 同一扫描段内 frame_id 重复 => 重帧; 复位后段号重新从 1 计
    seen = {}
    for got in got_frames:
        key = (_epoch_of_cycle(got["cycle"], ref["resets"]), got["frame_id"])
        if key in seen:
            errors.append(
                f"重帧: frame_id={got['frame_id']} 在同一扫描段内重复输出 "
                f"(cycle {seen[key]} 与 cycle {got['cycle']})")
        seen[key] = got["cycle"]

    return {
        "ok": not errors,
        "errors": errors,
        "n_cycles_modeled": len(sample_rows),
        "n_frames": len(exp_frames),
        "frames": exp_frames,
        "frame_checks": frame_checks,
        "canceled": ref["canceled"],
        "resets": ref["resets"],
        "rounds_completed": ref["rounds_completed"],
        "partial_final_rows": ref["partial_final_rows"],
        "samples": got_samples,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("stim")
    ap.add_argument("trace")
    ap.add_argument("--reset-at", type=int, default=None)
    ap.add_argument("--n", type=int, default=None)
    ap.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = ap.parse_args()

    result = compare(args.stim, args.trace, args.reset_at, args.n)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"整轮数(给足八行读数): {result['rounds_completed']}, "
              f"受检帧: {result['n_frames']}, "
              f"复位取消待发帧: {len(result['canceled'])}, "
              f"采样拍数: {result['n_cycles_modeled']}")
        for c in result["canceled"]:
            print(f"  - 已取消: 轮 {c['round']} 末行拍 {c['last_row_cycle']}, "
                  f"本应 cycle {c['would_have_cycle']} 出帧, "
                  f"被第 {c['reset_at']} 拍复位作废")
        if result["partial_final_rows"]:
            print(f"  - 末尾残轮仅 {result['partial_final_rows']} 行读数, "
                  f"不参与验帧")
        if result["ok"]:
            print("PASS: DUT 输出与参考模型在采样、轮次、1..8 拍出帧时限、"
                  "确认键位、歧义位图上全部一致; 复位取消的待发帧未误报漏帧")
        else:
            print("FAIL:")
            for err in result["errors"]:
                print("  -", err)
    sys.exit(0 if result["ok"] else 1)


if __name__ == "__main__":
    main()

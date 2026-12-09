#!/usr/bin/env python3
"""随机差分模糊测试: 随机激励长度/按键/复位拍, 跑 DUT 后与参考模型逐拍对照。

覆盖复位拍落在: 无复位、末行采样拍(8 的倍数)、轮次中途、激励最后一拍、
激励末尾之后(不触发)等边界; 长度覆盖残轮与完整轮混合。
"""
import argparse
import os
import random
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
from refmodel import compare  # noqa: E402

RUN_SIM = os.path.join(ROOT, "sim", "run_sim.sh")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--trials", type=int, default=60)
    ap.add_argument("--seed", type=int, default=20261209)
    args = ap.parse_args()
    rng = random.Random(args.seed)
    work = tempfile.mkdtemp(prefix="matrix8x8_fuzz_")
    fails = 0
    trials = args.trials
    for t in range(trials):
        n = rng.randint(1, 40)
        lines = []
        for _ in range(n):
            col_n = rng.randrange(256)
            # 30% 概率制造 2x2 鬼键矩形
            if rng.random() < 0.3 and n >= 16:
                r1, r2 = sorted(rng.sample(range(8), 2))
                c1, c2 = sorted(rng.sample(range(8), 2))
                # 该矩形在整轮内才有意义, 这里只随机化列读数, 不保证成轮
                col_n &= ~((1 << c1) | (1 << c2))
            lines.append(f"{col_n:02X}")
        d = os.path.join(work, f"t{t}")
        os.makedirs(d, exist_ok=True)
        stim = os.path.join(d, "stim.txt")
        with open(stim, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

        choice = rng.choice(["none", "boundary", "mid", "last", "beyond"])
        if choice == "none":
            reset_at = None
        elif choice == "boundary":
            reset_at = rng.choice([8, 16, 24, 32])
        elif choice == "mid":
            reset_at = rng.randint(1, max(1, n))
        elif choice == "last":
            reset_at = n
        else:
            reset_at = n + rng.randint(1, 5)

        out = os.path.join(d, "sim")
        cmd = ["bash", RUN_SIM, stim, out]
        if reset_at is not None:
            cmd.append(f"+RESET_AT={reset_at}")
        proc = subprocess.run(cmd, capture_output=True, text=True, cwd=ROOT)
        if proc.returncode != 0:
            print(f"trial {t} SIM FAIL reset={reset_at} n={n}\n{proc.stderr[-500:]}")
            fails += 1
            continue
        res = compare(stim, os.path.join(out, "trace.jsonl"), reset_at=reset_at)
        if not res["ok"]:
            fails += 1
            print(f"trial {t} COMPARE FAIL n={n} reset={reset_at}: {res['errors']}")
        else:
            print(f"trial {t:2d} ok: n={n:2d} reset={str(reset_at):>4} "
                  f"frames={res['n_frames']} canceled={len(res['canceled'])} "
                  f"partial={res['partial_final_rows']}")

    print()
    print(f"FUZZ: {trials - fails}/{trials} passed")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()

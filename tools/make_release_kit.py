#!/usr/bin/env python3
"""v6 发布物料包：30s CUT、8 条 STEP 拆条、8 张金句 PNG、转发文案。

用法：python tools/make_release_kit.py --tag v6
（从已渲染的 showcase_v6_1080p.mp4 抽取，不重新录制）
"""
from __future__ import annotations
import argparse, subprocess, json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MEDIA = ROOT / "media"

# v17 timestamp map: cumulative scene durations + 0.5s inner trim.
T = {
    "magic": (0.5, 12.5), "simple": (13.5, 22.5), "pipeline": (23.5, 34.5),
    "replay": (35.5, 45.5), "locks": (46.5, 55.5), "gold": (56.5, 67.5),
    "bar": (68.5, 78.5), "forge": (79.5, 88.5), "qc": (89.5, 100.5),
    "ledger": (101.5, 112.5), "strategy": (113.5, 124.5), "contrast": (125.5, 136.5),
    "grow": (137.5, 147.5), "vision": (148.5, 158.5),
    "trust": (159.5, 170.5), "win": (171.5, 182.5),
}

CUT = [  # 30s 精华：策略卡/独立复算/易上手/团队产能
    ("strategy", 7.0), ("contrast", 7.0), ("grow", 5.0), ("win", 5.0),
]
STEPS = [  # 8 条拆条（前贴 1s 钩子帧）
    ("s1_intent", ["simple"]), ("s2_data", ["locks"]), ("s3_dup", ["gold"]),
    ("s4_test", ["bar", "forge"]), ("s5_gate", ["qc"]),
    ("s6_strategy", ["strategy"]), ("s7_memory", ["grow"]),
    ("s8_win", ["vision", "win"]),
]
QUOTES = [  # 金句 PNG 抽帧
    ("q1_magic", 6.0), ("q2_wall", 30.0), ("q3_gold", 63.0), ("q4_bar", 75.0),
    ("q5_qc", 97.0), ("q6_strategy", 119.0), ("q7_contrast", 131.0),
    ("q8_win", 176.0),
]
COPY_TEXT = """【转发文案 · 三选一】

A（好奇向）：如果你有一个策略想法——5 分钟后你就知道它是不是真的。这台机器把一句话拆成 84 个可验证的想法，淘出 28 个查过重、对过账的真策略。完全离线，任何 CSV 一行进。

B（证据向）：一台宣称 0.168 就兑现 0.167 的研究机器。52 条主张逐条对账、回测到实盘打九折先告知、24 个学术因子只放行 3 个——每个数字你都能自己复跑验证。

C（简单向）：做策略可以很简单：一条命令、5 分钟、28 个验证过的策略，外加一本可以交给老板的证据包。零密钥零联网，扫码即跑。

标题备选：
- 说一句话，5 分钟后你就有 28 个验证过的策略
- 让做策略变简单，让用数字变放心
- 24 个学术因子进来，3 颗真金出去
"""


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stderr[-800:])
        raise SystemExit(f"failed: {' '.join(cmd[:4])}...")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", default="v6")
    a = ap.parse_args()
    src = MEDIA / f"showcase_{a.tag}_1080p.mp4"
    if not src.exists():
        raise SystemExit(f"missing {src}")
    dur = float(json.loads(subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", str(src)],
        capture_output=True, text=True).stdout)["format"]["duration"])
    print(f"[kit] src={src.name} {dur:.1f}s")

    kit = MEDIA / f"release_{a.tag}"
    cut_d, steps_d, quotes_d = kit / "cut30", kit / "steps", kit / "quotes"
    for d in (cut_d, steps_d, quotes_d):
        d.mkdir(parents=True, exist_ok=True)

    # --- 30s CUT: strategy card / independent check / memory / close ---
    segs = []
    for name, trim in CUT:
        s, e = T[name]
        seg = kit / f"cut30/_{name}.ts"
        run(["ffmpeg", "-y", "-loglevel", "error", "-ss", str(s), "-to", str(min(s + trim, e + 1.5)),
             "-i", str(src), "-c:v", "libx264", "-crf", "20", "-preset", "fast",
             "-pix_fmt", "yuv420p", "-an", "-f", "mpegts", str(seg)])
        segs.append(str(seg))
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", "concat:" + "|".join(segs),
         "-c", "copy", "-movflags", "+faststart", str(cut_d / f"showcase_{a.tag}_cut30.mp4")])
    for s in segs:
        Path(s).unlink()

    # --- 8 条 STEP 拆条（前贴钩子帧）---
    for out, parts in STEPS:
        segs = []
        segs.append(("hookpre", T["strategy"][0], 1.0))
        for p in parts:
            s, e = T[p]
            segs.append((p, s, e - s))
        paths = []
        for i, (nm, s, d) in enumerate(segs):
            seg = steps_d / f"_{out}_{i}.ts"
            run(["ffmpeg", "-y", "-loglevel", "error", "-ss", str(s), "-t", str(d),
                 "-i", str(src), "-c:v", "libx264", "-crf", "20", "-preset", "fast",
                 "-pix_fmt", "yuv420p", "-an", "-f", "mpegts", str(seg)])
            paths.append(str(seg))
        run(["ffmpeg", "-y", "-loglevel", "error", "-i", "concat:" + "|".join(paths),
             "-c", "copy", "-movflags", "+faststart", str(steps_d / f"{out}.mp4")])
        for p in paths:
            Path(p).unlink()
        print(f"[kit] step clip: {out}.mp4")

    # --- 8 张金句 PNG ---
    for name, t in QUOTES:
        run(["ffmpeg", "-y", "-loglevel", "error", "-ss", str(t), "-i", str(src),
             "-frames:v", "1", str(quotes_d / f"{name}.png")])
    print("[kit] 8 quote frames")

    # --- 转发文案 ---
    (kit / "转发文案.txt").write_text(COPY_TEXT, "utf-8")
    readme = f"""# release_{a.tag} 发布物料包

内容：
- cut30/showcase_{a.tag}_cut30.mp4 —— 30 秒精华版（信息流投放/群转发）
- steps/s1..s8 —— 8 条 STEP 拆条（15-26s，每条独立可看，互相导流）
- quotes/q1..q8.png —— 8 张金句截图（随手转发即海报）
- 转发文案.txt —— 三套转发文案 + 标题备选
- 主片/竖版/活页在上级目录：showcase_{a.tag}_1080p.mp4 / _portrait.mp4 / showcase_{a.tag}.html

建议发布组合：短视频平台发 cut30 + 竖版；技术群发长片 + 活页；
社群发金句 PNG + 文案；连续 8 天发 STEP 拆条做系列。
"""
    (kit / "README.md").write_text(readme, "utf-8")
    print(f"[kit] done -> {kit}")


if __name__ == "__main__":
    main()

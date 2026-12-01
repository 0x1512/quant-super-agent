#!/usr/bin/env python3
"""Check a showcase HTML against the ad-page rules (POSITIONING.md 六次纠偏).

Three checks, exit 1 on any failure:

1. 禁词   — no ledger/order jargon on an ad page (ban list below).
2. 版本锚 — HUD version string must match --tag (no stale vN on screen).
3. 口径   — numbers quoted on screen that also live in docs/STATUS.json must
             match it (candidates/winners/relative/panel), so the video can
             never contradict the frozen release card.

Usage:
  python tools/check_showcase.py media/showcase_v14.html --tag v14
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATUS = ROOT / "docs" / "STATUS.json"

# 广告页零账本语义（POSITIONING.md L72）；base64 内联图误报，扫前剔除
BAN = [
    "订单", "结算", "冻结", "账本", "settle", "admit", "门槛", "泳道",
    "登记", "注入", "残差", "oos", "OOS", "triple-gate", "manifest",
    "ORD-", "哈希链",
]

# 屏上数字 -> STATUS.json 键（口径卡是唯一真源，视频不得另立口径）
# 只校验"口径卡数字"本身；案例数字（如 CASES.md 的 84→28）另有溯源码，不在此列
CALIBER = [
    (re.compile(r"(\d+)\s*个?假设"), "candidates"),
    (re.compile(r"(\d+)\s*个?发现"), "winners"),
    (re.compile(r"(\d+\.\d+)\s*[×x]\s*并行"), "relative"),
]


def strip_data_uris(text: str) -> str:
    return re.sub(r"data:image/[^\"')]+", "", text)


def check_ban(text: str) -> list[str]:
    bad = []
    for i, line in enumerate(text.split("\n"), 1):
        for w in BAN:
            if w in line:
                bad.append(f"  L{i} [{w}] {line.strip()[:70]}")
    return bad


def check_version(text: str, tag: str) -> list[str]:
    ver = tag.lstrip("v")
    # HUD 行形如：<div style="margin-left:auto">quant-super-agent — 让做策略变简单 v14</div>
    hits = re.findall(r"quant-super-agent[^<]*?v(\d+)\s*<", text)
    bad = [f"  版本锚 v{v} != {tag}" for v in hits if v != ver]
    if not hits:
        bad.append(f"  未找到版本锚（期望 …v{ver}）")
    return bad


def check_caliber(text: str) -> list[str]:
    if not STATUS.exists():
        return ["  docs/STATUS.json 缺失，跳过口径校验"]
    st = json.loads(STATUS.read_text("utf-8"))
    bad = []
    for rx, key in CALIBER:
        for m in rx.finditer(text):
            if str(st[key]) != m.group(1):
                bad.append(f"  屏上 {m.group(0)} 与 STATUS.json {key}={st[key]} 不一致")
        if not bad:
            pass
    return bad


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("src", nargs="?", default="media/showcase.html")
    ap.add_argument("--tag", required=True)
    a = ap.parse_args()
    path = (ROOT / a.src) if not Path(a.src).is_absolute() else Path(a.src)
    if not path.exists():
        print(f"[showcase] ❌ missing {path}")
        return 2
    text = strip_data_uris(path.read_text("utf-8"))

    ok = True
    for name, errs in [
        ("禁词", check_ban(text)),
        ("版本锚", check_version(text, a.tag)),
        ("口径", check_caliber(text)),
    ]:
        if errs:
            ok = False
            print(f"[showcase] ❌ {name}")
            print("\n".join(errs))
        else:
            print(f"[showcase] ✅ {name}")
    print("[showcase] ✅ all checks passed" if ok else "[showcase] FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

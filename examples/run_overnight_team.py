#!/usr/bin/env python3
"""Overnight team demo — the boss's view (v0.3.0 Phase 4 §3, dim 10).

A THIN WRAPPER over :func:`qsa.teamdemo.run` — the script itself is
final and untouched (red line 2: same runner, same verify gate, same
brief face; 演示也是证据). Everything added here is perspective:

* a line-oriented stdout shim interleaves fixed boss-view narration on
  teamdemo's own act markers (never string-scraped for DATA — the
  settle facts come from the structured receipt dict);
* one mid-run liveboard frame (the non-interactive ``render_ansi``
  face, ``color=False``) joins teamdemo's own closing frame;
* the OQ-4 default interception act: the third order's HONEST NEGATIVE
  IS the silent interception — the wrapper reads the counts from the
  receipt (structured face) and narrates them;
* the landing: three ``deliver/<oid>/brief.html`` absolute paths plus
  their ``qsa open`` commands.

DoD (zero API keys, offline, deterministic): exit 0 iff the receipt is
exactly the scripted shape (2 VERIFIED + 1 HONEST NEGATIVE + repair)
AND the three briefs exist non-empty AND they carry zero external
http(s) references. Same checks the CI test runs — scripted, not
manual.
"""
from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from qsa.teamdemo import run as teamdemo_run        # noqa: E402

BOSS = "【老板视角】"

ACT_LINES = (
    ("第一幕", BOSS + "今晚甩 3 个研究单给团队，我去睡觉。"),
    ("第二幕", BOSS + "4 个研究员并行开工了。"),
    ("第三幕", BOSS + "第 2 单中途报错——团队按修复梯度自己修好了，没人叫醒我。"),
    ("第四幕", BOSS + "进入结算——验证门与结算门把关，静默护栏在岗。"),
)


class _BossView:
    """stdout shim: teamdemo's lines pass through verbatim; fixed
    narration (and one liveboard frame) interleave on the act markers.
    The shim never derives facts from the marker strings — only the
    narration trigger, never the data."""

    def __init__(self, out: Any, root: Path) -> None:
        self.out = out
        self.root = Path(root)

    def _frame(self) -> None:
        from qsa import liveboard                  # lazy: render face
        print(liveboard.render_ansi(
            liveboard.snapshot(self.root), color=False), file=self.out)

    def write(self, s: Any) -> int:
        text = s if isinstance(s, str) else str(s)
        for marker, line in ACT_LINES:
            if marker in text:                     # narration FIRST,
                print(line, file=self.out)         # then the team's line
                if marker == "第二幕":              # orders are admitted
                    self._frame()                  # by now: frame time
        self.out.write(text)
        return len(text)

    def flush(self) -> None:
        self.out.flush()


def _brief_paths(root: Path, oids: list[str]) -> list[Path]:
    return [root / "deliver" / oid / "brief.html" for oid in oids]


def _dod_ok(root: Path, receipt: dict[str, Any]) -> tuple[bool, list[str]]:
    """The scripted DoD, mechanically: receipt shape + three non-empty
    briefs + zero external links. Returns (ok, violations)."""
    bad: list[str] = []
    if receipt.get("n_verified") != 2 or receipt.get("n_negative") != 1:
        bad.append(f"receipt shape: {receipt.get('n_verified')} verified / "
                   f"{receipt.get('n_negative')} negative (scripted: 2/1)")
    if receipt.get("repair_events", 0) < 1:
        bad.append("no repair event (scripted: >=1)")
    for p in _brief_paths(Path(receipt["root"]), receipt["orders"]):
        if not p.exists() or p.stat().st_size == 0:
            bad.append(f"brief missing/empty: {p}")
            continue
        text = p.read_text(encoding="utf-8")
        if "http://" in text or "https://" in text:
            bad.append(f"external link in brief: {p}")
    return (not bad), bad


def run(root: "str | Path | None" = None, out: Any = None) -> dict[str, Any]:
    """The wrapped run. ``root=None`` keeps the briefs in a fresh kept
    tmp root (the demo's whole point is the landing on disk)."""
    own_root = root is None
    root = Path(tempfile.mkdtemp(prefix="qsa-overnight-")) \
        if own_root else Path(root)
    stdout = out or sys.stdout
    receipt = teamdemo_run(_BossView(stdout, root), root=root,
                           keep_root=True)
    receipt["root"] = str(receipt.get("root") or root)
    n_negative = receipt.get("n_negative", 0)
    print(f"{BOSS}后台护栏静默拦下 {n_negative} 次未过线的指标申报——"
          f"诚实阴性照常入账，没打扰任何人。", file=stdout)
    print(f"{BOSS}醒来收报告：", file=stdout)
    for i, (oid, brief) in enumerate(zip(receipt["orders"],
                                         _brief_paths(Path(receipt["root"]),
                                                      receipt["orders"])), 1):
        print(f"  简报 {i}: {brief}", file=stdout)
        print(f"     打开: qsa open {oid}", file=stdout)
    ok, bad = _dod_ok(Path(receipt["root"]), receipt)
    print(f"[overnight-demo] DoD: {'OK' if ok else 'FAIL — ' + '; '.join(bad)}"
          f"（零 Key 离线；exit {0 if ok else 1}）", file=stdout)
    receipt["dod_ok"] = ok
    receipt["dod_violations"] = bad
    return receipt


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(
        prog="run_overnight_team",
        description="15-second boss-view overnight demo (wraps "
                    "qsa.teamdemo; zero keys, offline, exit 0 = DoD)")
    ap.add_argument("--root", default=None,
                    help="demo root (default: a fresh kept tmp dir)")
    a = ap.parse_args(argv)
    receipt = run(a.root)
    return 0 if receipt["dod_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

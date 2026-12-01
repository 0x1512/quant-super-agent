"""run_overnight_team — the boss-view demo DoD, scripted (Phase 4 §3).

Zero API keys (env scrubbed, not just unset), exit 0, three HTML
briefs on disk, zero external links in them, and a double-run whose
narration is byte-identical once the two tmp root prefixes are masked
(the paths themselves are tmp-root-dependent by design; every other
byte — fixed copy, deterministic order ids — must match).
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "examples" / "run_overnight_team.py"

NARRATION_FRAGMENTS = (
    "【老板视角】今晚甩 3 个研究单给团队，我去睡觉。",
    "【老板视角】4 个研究员并行开工了。",
    "【老板视角】第 2 单中途报错——团队按修复梯度自己修好了，没人叫醒我。",
    "【老板视角】进入结算——验证门与结算门把关，静默护栏在岗。",
    "【老板视角】后台护栏静默拦下 1 次未过线的指标申报",
    "【老板视角】醒来收报告：",
    "[overnight-demo] DoD: OK",
)


def _scrubbed_env() -> dict[str, str]:
    """Zero-key by construction: drop every QSA_* knob and the usual
    provider keys (the env -u DoD clause, as code)."""
    return {k: v for k, v in os.environ.items()
            if not k.startswith("QSA_")
            and not (k.startswith("OPENAI_") or k.startswith("ANTHROPIC")
                     or k.startswith("DEEPSEEK") or k.startswith("DASHSCOPE")
                     or k.startswith("MOONSHOT") or k.startswith("ZHIPU"))}


def _run(root: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root)],
        capture_output=True, text=True, timeout=300, env=_scrubbed_env())


def _brief_lines(stdout: str) -> list[str]:
    return [ln.strip() for ln in stdout.splitlines()
            if ln.strip().startswith("简报 ")]


def _mask(stdout: str, roots: list[Path]) -> str:
    for r in roots:
        stdout = stdout.replace(str(r), "<DEMO-ROOT>")
    return stdout


class OvernightTeamDoDTest(unittest.TestCase):
    """The demo DoD as code (order: 零 Key exit 0 + 3 HTML 落盘 + 零外链)."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name) / "runA"
        cls.proc = _run(cls.root)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_exit_zero_zero_key(self):
        self.assertEqual(self.proc.returncode, 0,
                         f"stdout:\n{self.proc.stdout}\nstderr:\n"
                         f"{self.proc.stderr}")

    def test_narration_fragments_present(self):
        for frag in NARRATION_FRAGMENTS:
            self.assertIn(frag, self.proc.stdout)

    def test_three_brief_paths_on_disk_nonempty(self):
        lines = _brief_lines(self.proc.stdout)
        self.assertEqual(len(lines), 3, self.proc.stdout)
        for ln in lines:
            p = Path(ln.split(": ", 1)[1])
            self.assertTrue(p.exists(), f"missing {p}")
            self.assertGreater(p.stat().st_size, 0, f"empty {p}")

    def test_briefs_zero_external_links(self):
        for ln in _brief_lines(self.proc.stdout):
            p = Path(ln.split(": ", 1)[1])
            text = p.read_text(encoding="utf-8")
            self.assertNotIn("http://", text, str(p))
            self.assertNotIn("https://", text, str(p))

    def test_receipt_shape_in_output(self):
        self.assertIn("2 VERIFIED / 1 HONEST NEGATIVE", self.proc.stdout)

    def test_double_run_narration_byte_identical(self):
        """Second fresh root: identical bytes once the tmp root strings
        are masked (deterministic ids + fixed copy; tmp paths differ)."""
        root_b = self.root.parent / "runB"
        proc_b = _run(root_b)
        self.assertEqual(proc_b.returncode, 0, proc_b.stderr)
        a = _mask(self.proc.stdout, [self.root])
        b = _mask(proc_b.stdout, [root_b])
        # the mid-run liveboard frame embeds lease tokens/timestamps of
        # the store clock (teamdemo's injected clock is fixed, so these
        # are stable) — compare full bytes, no regex masking needed
        # beyond the root prefixes.
        self.assertEqual(a, b,
                         "narration must be byte-identical across runs")
        self.assertEqual(
            [re.sub(r"^简报 \d+: ", "", ln) for ln in _brief_lines(a)],
            [re.sub(r"^简报 \d+: ", "", ln) for ln in _brief_lines(b)])


if __name__ == "__main__":
    unittest.main()

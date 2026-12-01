"""SKILL.md — the agent-host skill face (Phase 4 §2).

Pins the anti-drift contract: the checked-in skill file is byte-equal
to what ``tools/make_skill_md.py`` renders from the code constants
(cli_json.TOOLS / cli.MAPPING / teamdemo.GOALS), and the file itself
stays capability-shaped — no version strings.
"""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / ".claude" / "skills" / "qsa" / "SKILL.md"
GENERATOR = ROOT / "tools" / "make_skill_md.py"


def _render() -> str:
    proc = subprocess.run([sys.executable, str(GENERATOR)],
                          capture_output=True, text=True, check=True)
    return proc.stdout


def _check() -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(GENERATOR), "--check"],
                          capture_output=True, text=True)


class SkillMdSyncTest(unittest.TestCase):

    def test_file_exists_and_in_sync(self):
        self.assertTrue(SKILL.exists(),
                        "the static skill file must be checked in (OQ-1=A)")
        proc = _check()
        self.assertEqual(proc.returncode, 0,
                         f"SKILL.md drifted from constants:\n{proc.stderr}")

    def test_rendered_output_equals_file_bytes(self):
        self.assertEqual(_render(), SKILL.read_text(encoding="utf-8"))

    def test_tools_catalogue_same_source_as_tools_list(self):
        from qsa.cli_json import TOOLS
        text = SKILL.read_text(encoding="utf-8")
        for t in TOOLS:
            self.assertIn(f"`{t['name']}(", text)

    def test_no_version_strings(self):
        """SKILL.md writes capabilities, not versions — a version bump
        must produce a zero-diff skill file."""
        import re
        text = SKILL.read_text(encoding="utf-8")
        self.assertFalse(
            re.search(r"\bv?\d+\.\d+\.\d+\b", text),
            "version string leaked into SKILL.md")
        self.assertNotIn("__version__", text)

    def test_research_only_boundary_stated(self):
        text = SKILL.read_text(encoding="utf-8")
        self.assertIn("research-only", text)
        self.assertIn("zero API keys", text)

    def test_console_and_demo_commands_present(self):
        text = SKILL.read_text(encoding="utf-8")
        for fragment in ("qsa ask", "qsa watch", "qsa board [--port N]",
                         "qsa open", "python examples/run_overnight_team.py",
                         "qsa team demo"):
            self.assertIn(fragment, text)


if __name__ == "__main__":
    unittest.main()

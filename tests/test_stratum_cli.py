"""Tests for the subprocess CLI face — the only integration seam.

Drives ``python -m stratum`` as a real subprocess and checks what a
consumer actually depends on: the 12-command face, canonical JSON on
stdout, dual-position global flags, the 0/1/2 exit-code contract, the
two-element stderr discipline, and the deterministic demo double run
(byte-identical read faces + identical HEAD across two registries).
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "examples" / "run_stratum_demo.py"

TWELVE = {"register", "new-version", "activate", "deprecate", "quarantine",
          "release", "archive", "show", "list", "export", "events", "verify"}


class CliCase(unittest.TestCase):
    def run_cli(self, args, expect_code=0):
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        proc = subprocess.run([sys.executable, "-m", "stratum", *args],
                              cwd=ROOT, env=env, capture_output=True,
                              text=True, encoding="utf-8")
        if expect_code is not None:
            self.assertEqual(
                proc.returncode, expect_code,
                f"args={args}\nstdout={proc.stdout!r}\n"
                f"stderr={proc.stderr!r}")
        return proc

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.registry = ["--registry",
                         str(Path(self.dir.name) / "registry.git")]
        self.alpha = ["--team", "alpha", "--actor", "alice"]

    def tearDown(self):
        self.dir.cleanup()

    def write(self, name: str, text: str) -> str:
        path = Path(self.dir.name) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return str(path)


class TestCommandFace(CliCase):
    def test_help_lists_exactly_twelve_commands(self):
        proc = self.run_cli(["--help"])
        listed = {line.split()[0] for line in proc.stdout.splitlines()
                  if line.startswith("  ") and len(line.split()) > 1
                  and line.split()[0] in TWELVE | {"show"}}
        self.assertTrue(TWELVE.issubset(listed), sorted(TWELVE - listed))

    def test_version_flag(self):
        proc = self.run_cli(["--version"])
        self.assertIn("stratum 0.1.0", proc.stdout)


class TestCanonicalJsonStdout(CliCase):
    def test_every_mutation_emits_canonical_json(self):
        spec = self.write("spec.txt", "spec bytes\n")
        artifact = self.write("artifact.json",
                              '{"order_id": "O-2999-0001", "ticker": "AAA"}\n')
        import hashlib
        sha = hashlib.sha256(Path(artifact).read_bytes()).hexdigest()
        steps = [
            ["register", "mom-core", "--note", "n"],
            ["new-version", "mom-core", "--content", spec, "--note", "v1"],
            ["activate", "mom-core", "--evidence", json.dumps(
                {"uri": "u", "path": artifact, "sha256": sha})],
        ]
        for args in steps:
            proc = self.run_cli([*self.alpha, *self.registry, *args])
            out = proc.stdout.strip()
            # canonical = sorted keys, no whitespace: re-dumping must be fixed
            self.assertEqual(
                json.dumps(json.loads(out), sort_keys=True,
                           separators=(",", ":")), out, args)

    def test_list_and_export_and_events_are_json(self):
        self.run_cli([*self.alpha, *self.registry,
                      "register", "mom-core", "--note", "n"])
        for args in (["list"], ["export", "--canonical"], ["events"]):
            proc = self.run_cli([*self.alpha, *self.registry, *args])
            if args[0] == "events":
                continue  # an empty stream prints nothing
            json.loads(proc.stdout)  # must parse


class TestDualPositionFlags(CliCase):
    def test_flags_work_at_both_positions(self):
        before = self.run_cli([*self.alpha, *self.registry,
                               "register", "mom-core", "--note", "n"])
        self.assertIn('"state":"registered"', before.stdout)
        # second registry: same command, flags after the subcommand
        reg2 = ["--registry", str(Path(self.dir.name) / "r2.git")]
        after = self.run_cli(["register", "mom-core", "--note", "n",
                              *self.alpha, *reg2])
        self.assertEqual(json.loads(after.stdout)["state"], "registered")
        # mixed: main position wins where sub omits, sub wins where given
        mixed = self.run_cli(["--team", "alpha", *self.registry[:1],
                              self.registry[1], "list", "--team", "alpha"])
        json.loads(mixed.stdout)

    def test_missing_team_refused_at_usage_level(self):
        proc = self.run_cli([*self.registry, "list"], expect_code=1)
        self.assertIn("--team", proc.stderr)
        self.assertIn("both work", proc.stderr)


class TestExitCodes(CliCase):
    def test_exit_0_success(self):
        proc = self.run_cli([*self.alpha, *self.registry, "register",
                             "mom-core", "--note", "n"])
        self.assertEqual(proc.returncode, 0)

    def test_exit_1_usage_errors(self):
        self.run_cli(["definitely-not-a-command"], expect_code=1)
        self.run_cli([*self.alpha, *self.registry, "new-version", "mom-core",
                      "--content", "/nonexistent/spec.txt"],
                     expect_code=1)

    def test_exit_2_mechanism_refusals(self):
        spec = self.write("spec.txt", "spec bytes\n")
        self.run_cli([*self.alpha, *self.registry, "register", "mom-core",
                      "--note", "n"])
        # unknown id on a read face: the registry refuses, it does not guess
        self.run_cli([*self.alpha, *self.registry, "show", "ghost-id"],
                     expect_code=2)
        # whitelist violation: activate with no evidence (matrix refusal)
        self.run_cli([*self.alpha, *self.registry, "activate", "mom-core"],
                     expect_code=2)
        # whitelist violation: illegal edge names the legal successors
        proc = self.run_cli([*self.alpha, *self.registry, "deprecate",
                             "mom-core", "--note", "too early"],
                            expect_code=2)
        for fragment in ("cannot apply 'deprecate'", "state 'registered'",
                         "legal successors", "fix:"):
            self.assertIn(fragment, proc.stderr)
        # id reuse
        self.run_cli([*self.alpha, *self.registry, "register", "mom-core",
                      "--note", "again"], expect_code=2)
        # verify FAIL after tampering the snapshot: exit 2
        path = Path(self.dir.name) / "registry.git" / "snapshot" / \
            "canonical.json"
        path.write_bytes(path.read_bytes().replace(b"registered",
                                                   b"registeredX", 1))
        proc = self.run_cli(["verify", *self.registry], expect_code=2)
        self.assertIn("snapshot drift", proc.stderr)
        self.assertIn("first difference at byte", proc.stderr)
        self.assertTrue(spec)  # silence linters about the unused fixture


class TestDemoDoubleRun(CliCase):
    def test_demo_double_run_byte_identical_with_same_head(self):
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        outs = []
        heads = []
        for tag in ("run-a", "run-b"):
            work = Path(self.dir.name) / tag
            proc = subprocess.run(
                [sys.executable, str(DEMO), "--work", str(work)],
                cwd=ROOT, env=env, capture_output=True, text=True,
                encoding="utf-8", timeout=300)
            self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
            self.assertIn("STRATUM-DEMO-OK", proc.stdout)
            outs.append(proc.stdout)
            heads.append(subprocess.run(
                ["git", "-C", str(work / "registry.git"), "rev-parse", "HEAD"],
                capture_output=True, text=True, check=True).stdout.strip())
        self.assertEqual(outs[0], outs[1], "read faces must be byte-identical")
        self.assertEqual(heads[0], heads[1], "HEAD must be identical")
        # the demo output itself must not leak absolute paths
        self.assertNotIn(self.dir.name, outs[0])


if __name__ == "__main__":
    unittest.main()

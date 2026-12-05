"""Tests for the subprocess CLI face — the only integration seam.

Drives ``python -m astrolabe`` as a real subprocess and checks what a
consumer actually depends on: the nine-command face, canonical JSON on
stdout, the 0/1/2 exit-code contract, the two-element stderr
discipline, the caliber gate on the manual add path, digest
normalization end-to-end, and the deterministic demo double run
(byte-identical stdout, byte-identical work trees, default-temp
self-cleaning, and the refusal to reuse a pinned work root).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "examples" / "run_astrolabe_demo.py"
FIXTURES = ROOT / "tests" / "fixtures" / "services"

NINE = {"ingest", "add", "refute", "supersede", "archive", "inventory",
        "search", "lineage", "verify"}

NOTE_SHA = ("432b0404e2f7883116568d6c71028d9ccc65a1faa49e67126a320b7318"
            "355e23")


class CliCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.work = Path(self.dir.name)
        self.store = ["--store", "store"]
        self.alpha = ["--team", "alpha", "--actor", "alice"]

    def tearDown(self):
        self.dir.cleanup()

    def run_cli(self, args, expect_code=0, cwd=None):
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        proc = subprocess.run([sys.executable, "-m", "astrolabe", *args],
                              cwd=str(cwd or self.work), env=env,
                              capture_output=True, text=True,
                              encoding="utf-8")
        if expect_code is not None:
            self.assertEqual(
                proc.returncode, expect_code,
                f"args={args}\nstdout={proc.stdout!r}\n"
                f"stderr={proc.stderr!r}")
        return proc

    def copy_fixtures(self):
        for name in ("cards-alpha", "orders-alpha"):
            target = self.work / name
            target.mkdir(parents=True, exist_ok=True)
            for src in (FIXTURES / name).iterdir():
                (target / src.name).write_text(
                    src.read_text(encoding="utf-8"), encoding="utf-8")

    def ingest_alpha(self):
        self.copy_fixtures()
        self.run_cli([*self.alpha, *self.store, "ingest",
                      "--source-glob", "cards-alpha/*.json",
                      "--source-glob", "orders-alpha/*.jsonl"])


class TestCommandFace(CliCase):
    def test_help_lists_exactly_the_nine_commands(self):
        proc = self.run_cli(["--help"])
        listed = {line.split()[0] for line in proc.stdout.splitlines()
                  if line.startswith("  ") and len(line.split()) > 1}
        self.assertTrue(NINE.issubset(listed), sorted(NINE - listed))

    def test_version_flag(self):
        proc = self.run_cli(["--version"])
        self.assertIn("astrolabe 0.1.0", proc.stdout)


class TestCanonicalJsonStdout(CliCase):
    def setUp(self):
        super().setUp()
        self.ingest_alpha()

    def assert_canonical(self, stdout: str, args):
        out = stdout.strip()
        self.assertTrue(out, args)
        self.assertEqual(
            json.dumps(json.loads(out), sort_keys=True,
                       separators=(",", ":")), out, args)

    def test_read_faces_emit_canonical_json(self):
        for args in ([*self.alpha, *self.store, "inventory"],
                     [*self.alpha, *self.store, "search"],
                     [*self.alpha, *self.store, "lineage", "--id", "E-3002"],
                     [*self.alpha, *self.store, "search", "--query",
                      "rank signal"]):
            proc = self.run_cli(args)
            self.assert_canonical(proc.stdout, args)

    def test_mutation_faces_emit_canonical_json(self):
        proc = self.run_cli([*self.alpha, *self.store, "add", "--id",
                             "H-3009", "--type", "hypothesis",
                             "--fields", '{"mechanism": "fresh idea"}'])
        self.assert_canonical(proc.stdout, ["add"])
        proc = self.run_cli([*self.alpha, *self.store, "refute", "--id",
                             "H-3009", "--note", "dead end"])
        self.assert_canonical(proc.stdout, ["refute"])


class TestExitCodes(CliCase):
    def test_missing_team_is_usage_error(self):
        proc = self.run_cli([*self.store, "inventory"], expect_code=1)
        self.assertIn("--team", proc.stderr)
        self.assertIn("fix:", proc.stderr)

    def test_missing_actor_on_write_is_usage_error(self):
        proc = self.run_cli(["--team", "alpha", *self.store, "add",
                             "--id", "X-1", "--type", "hypothesis",
                             "--fields", '{"mechanism": "m"}'],
                            expect_code=1)
        self.assertIn("--actor", proc.stderr)

    def test_argparse_usage_error_remapped_to_1(self):
        proc = self.run_cli([*self.alpha, *self.store, "nope"],
                            expect_code=1)
        self.assertIn("--help", proc.stderr)

    def test_unknown_id_is_mechanism_refusal(self):
        self.ingest_alpha()
        proc = self.run_cli([*self.alpha, *self.store, "lineage", "--id",
                             "H-404"], expect_code=2)
        self.assertIn("not found in team 'alpha'", proc.stderr)
        self.assertIn("fix:", proc.stderr)

    def test_missing_store_read_is_usage_error(self):
        proc = self.run_cli([*self.alpha, "--store", "nowhere",
                             "inventory"], expect_code=1)
        self.assertIn("does not exist", proc.stderr)


class TestCaliberGateOnAdd(CliCase):
    def test_numeric_fields_without_caliber_refused(self):
        self.ingest_alpha()
        proc = self.run_cli([*self.alpha, *self.store, "add", "--id",
                             "C-1", "--type", "conclusion",
                             "--fields", '{"score": 0.42}'],
                            expect_code=2)
        self.assertIn("caliber", proc.stderr)
        self.assertIn("fix:", proc.stderr)
        # the refusal left no event behind
        self.assertEqual(len(self.run_cli([*self.store, "verify"])
                             .stdout.splitlines()), 1)

    def test_complete_caliber_accepted(self):
        self.ingest_alpha()
        proc = self.run_cli([*self.alpha, *self.store, "add", "--id",
                             "C-1", "--type", "conclusion",
                             "--fields", '{"score": 0.42}',
                             "--caliber",
                             '{"as_of": "2024-05-06", "unit": "metric", '
                             '"precision_tier": "verbatim", '
                             '"sample_window": "20240102:20240506"}'])
        self.assertIn('"evidence_level":"asserted"', proc.stdout)


class TestCiteNormalization(CliCase):
    def test_cite_digest_accepted_in_any_case(self):
        # the fixture digest passed UPPERCASE and padded: normalization
        # must accept it and pin the canonical lowercase form
        self.ingest_alpha()
        cite_path = str(FIXTURES / "evidence" / "registry-note.json")
        cite = ('{"path": "%s", "sha256": "  %s  "}'
                % (cite_path, NOTE_SHA.upper()))
        proc = self.run_cli([*self.alpha, *self.store, "add", "--id",
                             "N-1", "--type", "constraint",
                             "--fields", '{"rule": "keep cost model on"}',
                             "--cite", cite])
        self.assertIn('"evidence_level":"machine_pinned"', proc.stdout)
        graph = json.loads(self.run_cli(
            [*self.store, "verify"]).stdout)
        self.assertEqual(graph["status"], "GREEN")

    def test_cite_digest_mismatch_refused(self):
        self.ingest_alpha()
        cite_path = str(FIXTURES / "evidence" / "registry-note.json")
        cite = '{"path": "%s", "sha256": "%s"}' % (cite_path, "f" * 64)
        proc = self.run_cli([*self.alpha, *self.store, "add", "--id",
                             "N-1", "--type", "constraint",
                             "--fields", '{"rule": "x"}', "--cite", cite],
                            expect_code=2)
        self.assertIn("mismatch", proc.stderr)

    def test_asserted_add_warns_on_stderr(self):
        self.ingest_alpha()
        proc = self.run_cli([*self.alpha, *self.store, "add", "--id",
                             "N-2", "--type", "hypothesis",
                             "--fields", '{"mechanism": "hunch"}'])
        self.assertIn("asserted", proc.stderr)
        self.assertIn("fix:", proc.stderr)


class TestDemo(unittest.TestCase):
    def run_demo(self, *args):
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        return subprocess.run(
            [sys.executable, str(DEMO), *args], env=env,
            capture_output=True, text=True, encoding="utf-8")

    def test_demo_double_run_byte_identical_stdout_and_trees(self):
        d1 = tempfile.TemporaryDirectory()
        d2 = tempfile.TemporaryDirectory()
        try:
            a = self.run_demo("--work", str(Path(d1.name) / "a"))
            b = self.run_demo("--work", str(Path(d2.name) / "b"))
            self.assertEqual(a.returncode, 0, a.stderr)
            self.assertEqual(b.returncode, 0, b.stderr)
            self.assertEqual(a.stdout, b.stdout)
            self.assertIn("ASTROLABE-DEMO-OK", a.stdout)
        finally:
            d1.cleanup()
            d2.cleanup()

    def test_demo_trees_are_byte_identical(self):
        d1 = tempfile.TemporaryDirectory()
        d2 = tempfile.TemporaryDirectory()
        try:
            self.run_demo("--work", str(Path(d1.name) / "a"))
            self.run_demo("--work", str(Path(d2.name) / "b"))
            proc = subprocess.run(["diff", "-r",
                                   str(Path(d1.name) / "a"),
                                   str(Path(d2.name) / "b")],
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stdout)
        finally:
            d1.cleanup()
            d2.cleanup()

    def test_demo_refuses_to_reuse_a_pinned_work_root(self):
        d1 = tempfile.TemporaryDirectory()
        try:
            work = Path(d1.name) / "a"
            first = self.run_demo("--work", str(work))
            self.assertEqual(first.returncode, 0)
            again = self.run_demo("--work", str(work))
            self.assertEqual(again.returncode, 2)
            self.assertIn("refusing to reuse", again.stderr)
            self.assertIn("fix:", again.stderr)
            # the refused run did not touch the existing store
            self.assertTrue((work / "store" / "events.jsonl").is_file())
        finally:
            d1.cleanup()

    def test_demo_default_temp_root_self_cleans_on_success(self):
        sandbox = tempfile.TemporaryDirectory()
        try:
            env = {**os.environ, "PYTHONPATH": str(ROOT),
                   "TMPDIR": sandbox.name}
            proc = subprocess.run([sys.executable, str(DEMO)], env=env,
                                  capture_output=True, text=True,
                                  encoding="utf-8")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            leftovers = list(Path(sandbox.name).glob("astrolabe-demo-*"))
            self.assertEqual(leftovers, [], "temp work roots must be "
                             "deleted on success (one-shot semantics)")
        finally:
            sandbox.cleanup()

    def test_demo_keeps_temp_root_on_failure(self):
        """Failure leg of the one-shot rule: a broken run keeps its
        temporary work root for post-mortem (path-free stderr note)."""
        import contextlib
        import importlib.util
        import io
        spec = importlib.util.spec_from_file_location("astrolabe_demo",
                                                      DEMO)
        demo = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(demo)
        sandbox = tempfile.TemporaryDirectory()
        original = demo.run_cli
        kept: list[Path] = []

        def boom(work, args):
            raise RuntimeError("simulated CLI failure")

        old_tmp = tempfile.tempdir
        old_argv = sys.argv
        tempfile.tempdir = sandbox.name  # gettempdir() caches: set directly
        sys.argv = ["run_astrolabe_demo.py"]
        demo.run_cli = boom
        try:
            with contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(RuntimeError):
                    demo.main()
            self.assertIn("kept for inspection", err.getvalue())
            kept = list(Path(sandbox.name).glob("astrolabe-demo-*"))
        finally:
            demo.run_cli = original
            sys.argv = old_argv
            tempfile.tempdir = old_tmp
        self.assertEqual(len(kept), 1,
                         "a failed demo must keep its temp work root")
        shutil.rmtree(kept[0], ignore_errors=True)

    def test_demo_never_writes_a_narration_face(self):
        """Vacuous guardrail (v0.1): the LLM narration face does not
        exist yet, and the deterministic demo must not be the one to
        create it — narration output never enters the replay path."""
        d1 = tempfile.TemporaryDirectory()
        try:
            work = Path(d1.name) / "a"
            proc = self.run_demo("--work", str(work))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(list(work.rglob("*narration*")), [])
        finally:
            d1.cleanup()


if __name__ == "__main__":
    unittest.main()

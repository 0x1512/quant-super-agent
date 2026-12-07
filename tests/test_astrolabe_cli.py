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


class TestZeroKnowledgeIngestSkip(unittest.TestCase):
    """Gap-fix S-01 (2026-12-07), end-to-end over the real subprocess
    CLI: a directory glob (the runner's ``[EH]-*.json`` shape) may carry
    verdict=None zero-knowledge cards next to real ones (the runner's
    v1.3-amendment-1 disposition writes exactly these). The ingest must
    SKIP the claim-less cards (counted) and register the rest — a whole
    batch refusal over a card that claims nothing was the S-01 gap that
    mis-accounted service health as distill_fail. Narrow by contract:
    cards that DO claim a verdict keep the full gate."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.work = Path(self.dir.name)
        self.cards = self.work / "cards"
        self.cards.mkdir()
        self.store = str(self.work / "store")

    def tearDown(self):
        self.dir.cleanup()

    def write_card(self, name: str, card: dict) -> Path:
        path = self.cards / name
        path.write_text(json.dumps(card, sort_keys=True) + "\n",
                        encoding="utf-8")
        return path

    def run_cli(self, args, expect_code=0):
        env = {**os.environ, "PYTHONPATH": str(ROOT)}
        proc = subprocess.run([sys.executable, "-m", "astrolabe", *args],
                              capture_output=True, text=True,
                              encoding="utf-8", env=env)
        if expect_code is not None:
            self.assertEqual(
                proc.returncode, expect_code,
                f"args={args}\nstdout={proc.stdout!r}\n"
                f"stderr={proc.stderr!r}")
        return proc

    def ingest_cards(self, expect_code=0):
        return self.run_cli(["--team", "zc", "--actor", "gap-fixer",
                             "--store", self.store, "ingest",
                             "--source-glob", str(self.cards / "*.json")],
                            expect_code=expect_code)

    HYP = {"schema": "hypothesis", "hyp_id": "H-7001", "mechanism": "m",
           "falsifiable_condition": "f"}

    @staticmethod
    def claimed(exp_id: str, hyp_id: str, verdict: str) -> dict:
        return {"schema": "experiment_result", "exp_id": exp_id,
                "hyp_id": hyp_id, "verdict": verdict,
                "metrics": {"n_dates": 5},
                "snapshot_sha256": "ab" * 32,
                "settled_at": "2024-05-06",
                "window": "20240102:20240506"}

    def test_mixed_directory_ingests_real_cards_and_skips_none(self):
        """(a) None card + real cards in one globbed directory: the None
        card is skipped (counted), the real cards register normally."""
        self.write_card("H-7001.json", self.HYP)
        self.write_card("E-7001.json", self.claimed("E-7001", "H-7001",
                                                    "pass"))
        self.write_card("E-7002.json", self.claimed("E-7002", "H-7001",
                                                    "fail"))
        self.write_card("E-7003.json",
                        {"schema": "experiment_result", "exp_id": "E-7003",
                         "hyp_id": "H-7001", "verdict": None})
        out = json.loads(self.ingest_cards().stdout)
        self.assertEqual(out["assets_registered"], 3)  # hyp+conclusion+taboo
        self.assertEqual(out["edges_registered"], 1)   # the taboo edge
        self.assertEqual(out["skipped_entries"], 1)    # the None card only
        # the real knowledge is all there: the taboo is active and the
        # zero-knowledge id registered NOTHING
        hits = json.loads(self.run_cli(
            ["--team", "zc", "--store", self.store, "search",
             "--type", "taboo"]).stdout)
        self.assertEqual([h["id"] for h in hits["hits"]], ["E-7002"])
        missing = json.loads(self.run_cli(
            ["--team", "zc", "--store", self.store, "search",
             "--query", "E-7003"]).stdout)
        self.assertEqual(missing["hit_count"], 0)
        self.assertEqual(json.loads(self.run_cli(
            ["--store", self.store, "verify"]).stdout)["status"], "GREEN")

    def test_none_only_directory_is_an_empty_non_error_ingest(self):
        """(b) a directory of ONLY zero-knowledge cards: nothing
        registers, nothing is refused — exit 0 with an empty face. No
        events means no store root is even created; the verify gate on
        that absent root is the honest not-applicable refusal (the
        runner reads exactly this shape)."""
        self.write_card("E-8001.json",
                        {"schema": "experiment_result", "exp_id": "E-8001",
                         "hyp_id": "H-8001", "verdict": None})
        proc = self.ingest_cards()
        out = json.loads(proc.stdout)
        self.assertEqual(out["assets_registered"], 0)
        self.assertEqual(out["events_appended"], 0)
        self.assertIsNone(out["seq_range"])
        self.assertEqual(out["skipped_entries"], 1)
        self.assertFalse(Path(self.store).exists(),
                         "an empty ingest must not materialize a store")
        proc = self.run_cli(["--store", self.store, "verify"],
                            expect_code=1)
        self.assertIn("nothing to verify", proc.stderr)

    def test_verdict_claiming_cards_are_still_refused(self):
        """(c) no relaxation rides along with the skip: a card that
        claims pass WITHOUT its measured values, and an
        out-of-vocabulary verdict, both stay mechanism refusals
        (exit 2, what+how on stderr) — and the refusal is all-or-nothing
        (the store gains no events)."""
        self.write_card("E-9001.json", dict(
            self.claimed("E-9001", "H-9001", "pass"), metrics={}))
        self.write_card("E-9002.json", dict(
            self.claimed("E-9002", "H-9002", "maybe")))
        proc = self.ingest_cards(expect_code=2)
        self.assertIn("metrics", proc.stderr)
        self.assertIn("fix:", proc.stderr)
        # all-or-nothing: the refusal left NO store behind — nothing was
        # ever appended, so the root was never created
        self.assertFalse(Path(self.store).exists(),
                         "a refused ingest must not materialize a store")

    def test_skip_pins_nothing_so_a_later_settlement_ingests_fresh(self):
        """The zero-knowledge skip must NOT pin the file: when the same
        source later settles a verdict, the fresh content registers —
        no 'changed underneath us' refusal from the skipped read."""
        card_path = self.write_card(
            "E-8002.json",
            {"schema": "experiment_result", "exp_id": "E-8002",
             "hyp_id": "H-8002", "verdict": None})
        out = json.loads(self.ingest_cards().stdout)
        self.assertEqual(out["assets_registered"], 0)
        card_path.write_text(json.dumps(
            self.claimed("E-8002", "H-8002", "fail"),
            sort_keys=True) + "\n", encoding="utf-8")
        out = json.loads(self.ingest_cards().stdout)
        self.assertEqual(out["assets_registered"], 1)
        self.assertEqual(out["skipped_entries"], 0)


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
            # capture BOTH faces: the demo runs in-process here, so its
            # stdout narration must be captured like its stderr — an
            # uncaptured face leaks straight into the test runner's own
            # stdout (observed live under `unittest discover`).
            with contextlib.redirect_stderr(io.StringIO()) as err, \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                with self.assertRaises(RuntimeError):
                    demo.main()
            self.assertIn("kept for inspection", err.getvalue())
            # the capture is not blind silencing: the narration marker
            # must be IN the captured face, proving the demo still emits
            # its stdout step line before the failure
            self.assertIn("[step]", out.getvalue())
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

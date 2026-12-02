"""Offline replay-parity tests for the LLM-LOOP-LIVE-01 runner (P2b).

The P2b promise: once the LLM face is REPLACED by a recorded transcript
(a run log replayed as a ScriptedLLM queue, each prompt hash-checked
against the recording), the mining loop's output is BYTE-IDENTICAL for
any dispatch width K — the numbers don't move, only the clock. These
tests pin that promise on a small fixed transcript with K ∈ {1,2,4,8},
plus the harness mechanics that make the claim honest:

* prompt-hash mismatch and queue exhaustion must fail loudly, never
  silently desync the replay;
* tree digests must move when a byte moves;
* the runner's offline-default gate (missing env → SystemExit);
* the p3 key-scan red line as a mechanical check.

Everything here is offline: the transcript itself is recorded from a
ScriptedLLM mining run on the deterministic snapshot builder — no
network, no key, no cost.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "run_llmloop_live", ROOT / "examples" / "run_llmloop_live.py")
runner = importlib.util.module_from_spec(_spec)
# registered so the fork pool can pickle runner functions by reference
sys.modules.setdefault("run_llmloop_live", runner)
_spec.loader.exec_module(runner)

from qsa.llm import LLMError, ScriptedLLM          # noqa: E402
from qsa.mining import run_order                    # noqa: E402
from qsa.snapshot import build_snapshot, sha256_bytes  # noqa: E402

# The fixed transcript content: iteration 1 proposes an unmeetable bar
# (threshold_miss → attribution feeds round 2), round 2 repeats — a
# deterministic 4-call conversation per unit, fail/fail with a
# continuous attribution chain.
H_FAIL = ('{"mechanism": "m: fixed parity fixture", '
          '"falsifiable_condition": "f", '
          '"admission": {"required_metrics": ["rankic_mean"], '
          '"thresholds": {"rankic_mean": {"op": ">=", "value": 0.99}}, '
          '"min_observations": 5}}')
CODE = '''def factor(closes, tickers, dates, i):
    if i < 3:
        return {}
    out = {}
    lag = dates[i - 3]
    for tk in tickers:
        row = closes[tk]
        a = row.get(dates[i])
        b = row.get(lag)
        if a is None or b is None or b == 0:
            continue
        out[tk] = a / b - 1.0
    return out
'''
ORDER = "Mine one cross-sectional factor (parity fixture)."
FAMILY = "llmloop_parity"
BUDGET = 2
K_LADDER = (1, 2, 4, 8)


class ReplayParity(unittest.TestCase):
    """One recorded transcript, replayed through dispatch K tiers —
    byte-identical for every K."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        build_snapshot(cls.root / "snapshot", seed=42, tickers=8, days=60)
        rec = cls.root / "rec_unit"
        llm = ScriptedLLM([H_FAIL, CODE, H_FAIL, CODE],
                          run_log=rec / "run_log.jsonl")
        run_order(rec, cls.root / "snapshot", ORDER, llm, budget=BUDGET,
                  family=FAMILY, debate_rounds=0, verbose=False)
        cls.pairs = runner.load_transcript(rec / "run_log.jsonl")
        cls.n_units = 4

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _replay(self, k: int, tag: str = "parity") -> list[str]:
        # every invocation lands in a FRESH tree: mining requires a
        # fresh start per unit (determinism), so no directories are
        # ever reused across tests or K tiers
        jobs = [{"unit_dir": str(self.root / f"{tag}_k{k}" / f"unit_{i:02d}"),
                 "snapshot": str(self.root / "snapshot"), "order": ORDER,
                 "budget": BUDGET, "debate_rounds": 0, "family": FAMILY,
                 "pairs": self.pairs}
                for i in range(self.n_units)]
        return runner._replay_map(jobs, min(k, self.n_units))

    def test_transcript_records_the_full_conversation(self):
        self.assertEqual(len(self.pairs), 4)      # 2 iterations × 2 calls
        # sha256 fields are real digests, responses carried verbatim
        for sha, response in self.pairs:
            self.assertEqual(len(sha), 64)
            self.assertTrue(response)

    def test_byte_identical_for_every_k(self):
        per_k = {k: self._replay(k) for k in K_LADDER}
        reference = per_k[1]
        for k, digests in per_k.items():
            self.assertEqual(digests, reference,
                             f"K={k} diverged from the K=1 reference")

    def test_k_trees_are_byte_identical_on_disk(self):
        self._replay(1, tag="disk")
        self._replay(8, tag="disk")
        probe = subprocess.run(
            ["diff", "-r", str(self.root / "disk_k1"),
             str(self.root / "disk_k8")], capture_output=True, text=True)
        self.assertEqual(probe.returncode, 0, probe.stdout[:400])

    def test_replayed_attribution_chain_matches_the_recording(self):
        self._replay(1, tag="chain")
        reg = json.loads((self.root / "chain_k1" / "unit_00"
                          / "registry.jsonl").read_text("utf-8")
                         .splitlines()[0])
        self.assertEqual(reg["family"], FAMILY)


class ReplayHarness(unittest.TestCase):
    """The mechanics that make the P2b claim honest."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        build_snapshot(self.root / "snapshot", seed=7, tickers=6, days=40)
        rec = self.root / "rec_unit"
        llm = ScriptedLLM([H_FAIL, CODE], run_log=rec / "run_log.jsonl")
        run_order(rec, self.root / "snapshot", ORDER, llm, budget=1,
                  family=FAMILY, debate_rounds=0, verbose=False)
        self.pairs = runner.load_transcript(rec / "run_log.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def test_prompt_mismatch_fails_loudly(self):
        poisoned = [(sha + "0" if i == 0 else sha, resp)
                    for i, (sha, resp) in enumerate(self.pairs)]
        llm = runner.ReplayScriptedLLM(poisoned)
        with self.assertRaises(LLMError) as ctx:
            llm._complete("system", "user")
        self.assertIn("mismatch", str(ctx.exception))

    def test_queue_exhaustion_fails_loudly(self):
        # the prompt hash must be the REAL digest of the prompt the
        # loop will ask — the checker rejects synthetic prompts by design
        prompt_sha = sha256_bytes(b"system\x00user")
        pairs = [(prompt_sha, "first"), (prompt_sha, "second")]
        llm = runner.ReplayScriptedLLM(pairs)
        llm._complete("system", "user")
        llm._complete("system", "user")
        with self.assertRaises(LLMError) as ctx:
            llm._complete("system", "user")
        self.assertIn("exhausted", str(ctx.exception))

    def test_tree_digest_moves_when_a_byte_moves(self):
        a, b = self.root / "tree_a", self.root / "tree_b"
        a.mkdir()
        b.mkdir()
        (a / "card.json").write_bytes(b'{"x": 1}\n')
        (b / "card.json").write_bytes(b'{"x": 1}\n')
        self.assertEqual(runner.tree_digest(a), runner.tree_digest(b))
        (b / "card.json").write_bytes(b'{"x": 2}\n')
        self.assertNotEqual(runner.tree_digest(a), runner.tree_digest(b))

    def test_load_transcript_preserves_sequence_order(self):
        log = self.root / "manual.jsonl"
        rows = [{"seq": 1, "model": "scripted", "prompt_sha256": "a" * 64,
                 "response_sha256": "b" * 64, "system": "s", "user": "u",
                 "response": "first"},
                {"seq": 2, "model": "scripted", "prompt_sha256": "c" * 64,
                 "response_sha256": "d" * 64, "system": "s", "user": "u",
                 "response": "second"}]
        log.write_text("".join(json.dumps(r) + "\n" for r in rows),
                       encoding="utf-8")
        self.assertEqual(runner.load_transcript(log),
                         [("a" * 64, "first"), ("c" * 64, "second")])


class OfflineGates(unittest.TestCase):
    """The red lines enforced by the runner itself."""

    ENV_NAMES = ("QSA_LLM_BASE_URL", "QSA_LLM_API_KEY", "QSA_LLM_MODEL")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name) / "work"
        self.work.mkdir(parents=True)
        self.saved = {k: os.environ.get(k) for k in self.ENV_NAMES}
        for k in self.ENV_NAMES:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_live_phase_without_required_env_is_a_systemexit(self):
        with self.assertRaises(SystemExit):
            runner.require_env()
        # The keyless gateway needs no credential: only base URL and
        # model are required, and the API key stays optional (env-only
        # when present).
        os.environ["QSA_LLM_BASE_URL"] = "http://127.0.0.1:8787/v1"
        os.environ["QSA_LLM_MODEL"] = "gateway-model"
        env = runner.require_env()
        self.assertEqual(env["QSA_LLM_MODEL"], "gateway-model")
        self.assertEqual(env["QSA_LLM_API_KEY"], "")
        with self.assertRaises(SystemExit):
            os.environ.pop("QSA_LLM_MODEL")
            runner.require_env()

    def test_optional_key_travels_via_env_only(self):
        os.environ["QSA_LLM_BASE_URL"] = "http://127.0.0.1:8787/v1"
        os.environ["QSA_LLM_MODEL"] = "gateway-model"
        os.environ["QSA_LLM_API_KEY"] = "sk-whatever"
        env = runner.require_env()
        self.assertEqual(env["QSA_LLM_API_KEY"], "sk-whatever")

    def test_p2b_without_transcripts_is_a_systemexit(self):
        with self.assertRaises(SystemExit):
            runner.main(["--phase", "p2b", "--work", str(self.work)])

    def test_key_scan_catches_a_leaked_key(self):
        secret = "sk-test-secret-value"
        (self.work / "artifact.txt").write_text("clean bytes\n",
                                                encoding="utf-8")
        self.assertEqual(runner.scan_artifacts_for_secret(
            self.work, secret), [])
        (self.work / "artifact.txt").write_text(
            f"Authorization: Bearer {secret}\n", encoding="utf-8")
        hits = runner.scan_artifacts_for_secret(self.work, secret)
        self.assertEqual(hits, ["artifact.txt"])

    def test_p3_manifest_records_key_scan_offline(self):
        state = {"phases": ["p3"], "caps": {"qpm_cap": 30.0,
                 "max_in_flight": 4, "provenance": {}},
                 "timings": {}}
        result = runner.phase_p3(self.work, state, None)
        self.assertTrue(result["key_scan_clean"])
        manifest = json.loads((self.work / "manifest.json")
                              .read_text(encoding="utf-8"))
        self.assertEqual(manifest["key_scan"]["performed"], False)
        self.assertEqual(len(manifest["honest_notes"]), 3)


class P0CapDerivation(unittest.TestCase):
    """Regression: phase_p0's cap-derivation block must stay executable.

    HEAD once shipped a NameError here — the block references the
    module-level DEFAULT_QPM_CAP / DEFAULT_MAX_IN_FLIGHT and the import
    was missing, so the first P0 crashed AFTER all four rungs had been
    probed (offline tests never reach this code). These tests drive
    phase_p0 to completion with a fake probe instrument (no network,
    no threads — _probe_rung is replaced entirely) and assert the
    derivation output; if the two names go missing again, the
    derivation itself raises NameError and the test goes red.
    """

    ENV = {"QSA_LLM_BASE_URL": "http://127.0.0.1:8787/v1",
           "QSA_LLM_API_KEY": "", "QSA_LLM_MODEL": "gateway-model"}

    @staticmethod
    def _fake_probe_rung(rows_factory):
        """Deterministic stand-in for _probe_rung: ``rows_factory``
        maps in_flight -> probe rows; the wall time is fixed so the
        observed QPM is a pure function of the canned rows."""
        def fake(base_url, api_key, model, in_flight, probes_per_thread):
            rows = []
            for _ in range(in_flight * probes_per_thread):
                rows.append(rows_factory(in_flight))
            return rows, 0.05
        return fake

    def test_clean_ladder_completes_and_clamps_to_defaults(self):
        """The exact crash scenario: all four rungs probe cleanly, then
        the cap derivation runs — clamped at the standing defaults."""
        from unittest.mock import patch

        def clean_row(_in_flight):
            return {"ok": True, "status": 200, "latency_s": 0.2,
                    "retry_after": None}

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            with patch.object(runner, "_probe_rung",
                              self._fake_probe_rung(clean_row)), \
                 patch.object(runner, "P0_COOLDOWN_S", 0.0):
                calibration = runner.phase_p0(self.ENV, work,
                                              probes_per_thread=1)
            # derivation executed past the ladder: every rung measured,
            # and the calibration artifact landed on disk
            self.assertEqual([r["in_flight"] for r in calibration["rungs"]],
                             list(runner.P0_RUNGS))
            self.assertFalse(calibration["timeboxed"])
            self.assertFalse(calibration["contested"])
            # quiet-window clamp: a fast gateway may not RAISE the caps
            self.assertEqual(calibration["qpm_cap"], runner.DEFAULT_QPM_CAP)
            self.assertEqual(calibration["max_in_flight"],
                             runner.DEFAULT_MAX_IN_FLIGHT)
            self.assertTrue(calibration["clamped_to_defaults"])
            persisted = json.loads(
                (work / "calibration.json").read_text(encoding="utf-8"))
            self.assertEqual(persisted["qpm_cap"], runner.DEFAULT_QPM_CAP)

    def test_contested_ladder_falls_back_and_floors_in_flight(self):
        """All rungs throttled (the gateway's 503 face): the derivation
        still runs — caps come from the contested rungs, in-flight
        floors at 1 (no clean peak to stand on), and the calibration
        is marked contested."""
        from unittest.mock import patch

        def throttled_row(_in_flight):
            return {"ok": False, "status": 503, "latency_s": 0.2,
                    "retry_after": 1.0}

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            with patch.object(runner, "_probe_rung",
                              self._fake_probe_rung(throttled_row)), \
                 patch.object(runner, "P0_COOLDOWN_S", 0.0):
                calibration = runner.phase_p0(self.ENV, work,
                                              probes_per_thread=1)
        self.assertTrue(calibration["contested"])
        self.assertEqual(calibration["peak_clean_in_flight"], 0)
        self.assertEqual(calibration["max_in_flight"], 1)
        self.assertEqual(calibration["qpm_cap"], runner.DEFAULT_QPM_CAP)
        self.assertTrue(calibration["clamped_to_defaults"])

    def test_default_cap_names_exist_on_the_runner_module(self):
        """The import-face belt: the derivation's two free variables
        must be resolvable as module attributes (the original defect
        was exactly these names missing from the module namespace)."""
        self.assertTrue(hasattr(runner, "DEFAULT_QPM_CAP"))
        self.assertTrue(hasattr(runner, "DEFAULT_MAX_IN_FLIGHT"))


if __name__ == "__main__":
    unittest.main()

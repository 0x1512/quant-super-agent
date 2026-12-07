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
* the p3 key-scan red line as a mechanical check;
* the phase-driven live path itself (p1/p2a/p2b) driven offline with
  the LLM face stubbed — the surface both HEAD live-run defects
  (P0 cap NameError, _unit_metrics tuple rows) leaked through.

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
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "run_llmloop_live", ROOT / "examples" / "run_llmloop_live.py")
runner = importlib.util.module_from_spec(_spec)
# registered so the fork pool can pickle runner functions by reference
# (and so run_plant_experiment's ``from run_llmloop_live import …`` —
# executed AFTER this module registers the name — binds the SAME module
# object; two module instances would break Pool pickling with
# "not the same object" when both test modules run in one session)
sys.modules["run_llmloop_live"] = runner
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


class SignalDegeneracyLoop(unittest.TestCase):
    """amendment-2 (exp-svc-ab-01): the evaluation-layer degenerate-signal
    refusal is a BLOCKED iteration in the mining loop — the same accounting
    class as a sandbox-blocked factor: the budget continues (the loop
    advances to the next iteration and the trial closes normally) and the
    block is recorded honestly. The catch is NARROW: any other ValueError
    source (a real bug) must still propagate out of run_order."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        build_snapshot(cls.root / "snapshot", seed=42, tickers=8, days=60)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    H = ('{"mechanism": "m: degeneracy fixture", "falsifiable_condition": '
         '"f", "admission": {"required_metrics": ["rankic_mean"], '
         '"thresholds": {"rankic_mean": {"op": ">=", "value": 0.99}}, '
         '"min_observations": 5}}')
    # a factor that executes cleanly in the sandbox but scores NOTHING on
    # any evaluation date (the last date is excluded by construction —
    # IC needs a next-day forward return, so a signal on dates[-1] alone
    # yields zero evaluation dates) → SignalDegeneracyError. The sandbox
    # itself is satisfied: the factor runs and returns a valid matrix.
    LASTDAY_CODE = ("def factor(closes, tickers, dates, i):\n"
                    "    last = dates[-1]\n"
                    "    if dates[i] != last:\n"
                    "        return {}\n"
                    "    return {tk: 1.0 for tk in tickers}\n")

    def _run(self, code: str, budget: int, tag: str):
        work = self.root / tag
        llm = ScriptedLLM([self.H, code] * budget,
                          run_log=work / "run_log.jsonl")
        result = run_order(work, self.root / "snapshot", ORDER, llm,
                           budget=budget, family=FAMILY, debate_rounds=0,
                           verbose=False)
        reg_lines = (work / "registry.jsonl").read_text("utf-8").splitlines()
        return result, reg_lines

    def test_degenerate_signal_is_a_blocked_iteration_budget_continues(
            self):
        # (a) + (c): budget=2 ⇒ BOTH iterations land (the loop never dies,
        # never short-circuits), iteration 1 is recorded BLOCKED with the
        # degeneracy stage, and the blocked row is faithfully written into
        # the registry ledger
        result, reg_lines = self._run(self.LASTDAY_CODE, 2, "deg")
        its = result["iterations"]
        self.assertEqual(len(its), 2, "budget must continue past the "
                                       "degenerate-signal block")
        self.assertEqual(its[0]["stage"], "signal_degeneracy")
        self.assertIn("signal too sparse", its[0]["blocked"])
        self.assertNotIn("settled", its[0])
        self.assertEqual(its[1]["iteration"], 2)
        self.assertEqual(result["admitted"], False)
        # (c) honest accounting: a degenerate-signal block is NOT a settled
        # trial — the registry carries BOTH hypothesis registrations (one
        # per iteration, budget did continue) but NO experiment rows: the
        # loop never reached the gate. The block itself lives in the
        # iteration ledger and the issue comment.
        self.assertEqual(len(reg_lines), 2)
        for line in reg_lines:
            self.assertIn('"hypothesis"', line)
            self.assertNotIn('"experiment"', line)
        # the honest summary face: the issue comment counts the block
        state = json.loads((self.root / "deg" / "forge"
                            / "state.json").read_text("utf-8"))
        bodies = [c["body"] for issue in state["issues"]
                  for c in issue["comments"]]
        # BOTH iterations degenerate (the same factor is proposed each
        # round) → the honest count is 2
        self.assertTrue(any("Blocked attempts: 2" in b for b in bodies),
                        bodies)

    def test_other_valueerror_still_propagates(self):
        # (b) narrowness: a real ValueError from OUTSIDE the evaluation
        # refusal (here the loop's own fresh-workdir invariant) must NOT be
        # swallowed by the degeneracy branch — it propagates out of
        # run_order unchanged
        with self.assertRaises(ValueError) as ctx:
            run_order(self.root / "deg", self.root / "snapshot", ORDER,
                      ScriptedLLM([]), budget=1, family=FAMILY,
                      debate_rounds=0, verbose=False)
        from qsa.engine import SignalDegeneracyError
        self.assertNotIsInstance(ctx.exception, SignalDegeneracyError)
        self.assertIn("already exists", str(ctx.exception))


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
        cls.triples = runner.load_transcript(rec / "run_log.jsonl")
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
                 "triples": self.triples}
                for i in range(self.n_units)]
        return runner._replay_map(jobs, min(k, self.n_units))

    def test_transcript_records_the_full_conversation(self):
        self.assertEqual(len(self.triples), 4)    # 2 iterations × 2 calls
        # sha256 fields are real digests, responses carried verbatim,
        # no transport holes in a clean scripted recording
        for sha, response, err in self.triples:
            self.assertEqual(len(sha), 64)
            self.assertTrue(response)
            self.assertIsNone(err)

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
        self.triples = runner.load_transcript(rec / "run_log.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def test_prompt_mismatch_fails_loudly(self):
        poisoned = [(sha + "0" if i == 0 else sha, resp, err)
                    for i, (sha, resp, err) in enumerate(self.triples)]
        llm = runner.ReplayScriptedLLM(poisoned)
        with self.assertRaises(LLMError) as ctx:
            llm._complete("system", "user")
        self.assertIn("mismatch", str(ctx.exception))

    def test_queue_exhaustion_fails_loudly(self):
        # the prompt hash must be the REAL digest of the prompt the
        # loop will ask — the checker rejects synthetic prompts by design
        prompt_sha = sha256_bytes(b"system\x00user")
        triples = [(prompt_sha, "first", None), (prompt_sha, "second", None)]
        llm = runner.ReplayScriptedLLM(triples)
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

    # ------------------------------------------------------------ digest
    # caliber regression: the tool must sort by the UTF-8 BYTES of the
    # relative POSIX path (third-party recomputable), never by PurePath
    # segment order. worlds.json vs worlds/ is the canonical collision —
    # segment order sorts the whole worlds/ directory BEFORE worlds.json
    # ("worlds" < "worlds.json" segmentwise), byte order puts worlds.json
    # first ("." = 0x2E < "/" = 0x2F). A tree carrying both sorts
    # differently under the two orders, so a regression to segment order
    # flips the digest and these assertions fail.

    @staticmethod
    def _reference_digest(root, patterns=(), exclude=()):
        """Independent reimplementation of the declared caliber:
        sha256(rel path UTF-8 + 0x00 + file bytes) over the files
        matching ``patterns`` minus ``exclude`` (fnmatch on the POSIX
        relative path), sorted by relative-path UTF-8 bytes."""
        import fnmatch as _fnmatch
        import hashlib as _hashlib
        items = []
        for p in Path(root).rglob("*"):
            if not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            if patterns and not any(_fnmatch.fnmatch(rel, pat)
                                    for pat in patterns):
                continue
            if any(_fnmatch.fnmatch(rel, pat) for pat in exclude):
                continue
            items.append((rel, p))
        h = _hashlib.sha256()
        for rel, p in sorted(items, key=lambda rp: rp[0].encode("utf-8")):
            h.update(rel.encode("utf-8"))
            h.update(b"\x00")
            h.update(p.read_bytes())
        return h.hexdigest()

    @staticmethod
    def _path_order_digest(root):
        """The OLD buggy order (PurePath segment sort), kept only as a
        discriminator — the tool must never agree with it on a
        colliding layout."""
        import hashlib as _hashlib
        h = _hashlib.sha256()
        for p in sorted(Path(root).rglob("*")):
            if p.is_file():
                h.update(str(p.relative_to(root)).encode("utf-8"))
                h.update(b"\x00")
                h.update(p.read_bytes())
        return h.hexdigest()

    def test_tree_digest_worlds_collision_is_byte_order(self):
        tree = self.root / "collision"
        (tree / "worlds" / "w0" / "snapshot").mkdir(parents=True)
        (tree / "worlds.json").write_bytes(b'{"worlds": true}\n')
        (tree / "worlds" / "w0" / "snapshot" / "prices.csv"
         ).write_bytes(b"date,ticker,close\n")
        self.assertEqual(runner.tree_digest(tree),
                         self._reference_digest(tree))
        # discriminator: the two orders disagree on exactly this layout
        self.assertNotEqual(runner.tree_digest(tree),
                            self._path_order_digest(tree))
        # swapping the payload between the colliding siblings moves the
        # digest exactly as a third party's byte-order recomputation says
        (tree / "worlds.json").write_bytes(b"date,ticker,close\n")
        (tree / "worlds" / "w0" / "snapshot" / "prices.csv"
         ).write_bytes(b'{"worlds": true}\n')
        self.assertEqual(runner.tree_digest(tree),
                         self._reference_digest(tree))

    def test_tree_digest_include_exclude_enumerate_coverage(self):
        tree = self.root / "scoped"
        (tree / "evidence").mkdir(parents=True)
        (tree / "purity_report.json").write_bytes(b"final\n")
        (tree / "metrics.json").write_bytes(b"{}\n")
        (tree / "evidence" / "a.bin").write_bytes(b"A")
        (tree / "evidence" / "b.bin").write_bytes(b"B")
        # empty include = every file (backward-compatible default)
        self.assertEqual(runner.tree_digest(tree),
                         runner.tree_digest(tree, include=()))
        # an explicit include list scopes the enumeration by declaration
        only_evidence = runner.tree_digest(tree, include=("evidence/**",))
        self.assertEqual(only_evidence,
                         self._reference_digest(tree, ("evidence/**",)))
        self.assertNotEqual(only_evidence, runner.tree_digest(tree))
        # exclude drops matches from the enumerated set
        no_b = runner.tree_digest(tree, include=("evidence/**",),
                                  exclude=("evidence/b.bin",))
        self.assertNotEqual(no_b, only_evidence)
        self.assertEqual(no_b, self._reference_digest(
            tree, ("evidence/**",), exclude=("evidence/b.bin",)))
        # sanity counters travel with the digest (coverage drift is
        # detectable without recomputing anything)
        stats = runner.tree_digest_stats(tree, include=("evidence/**",))
        self.assertEqual(stats.n_files, 2)
        self.assertEqual(stats.total_bytes, 2)
        self.assertEqual(stats.digest, only_evidence)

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
                         [("a" * 64, "first", None),
                          ("c" * 64, "second", None)])

    def test_load_transcript_old_format_and_tombstone_rows(self):
        """Backward compatibility (audit 2.4-6-ii): a log with no
        ``transport_error`` key replays unchanged; a tombstone row
        (response=None + transport_error) becomes a (sha, None, err)
        triple at its exact sequence position."""
        log = self.root / "mixed.jsonl"
        rows = [{"seq": 1, "model": "scripted", "prompt_sha256": "a" * 64,
                 "response_sha256": "b" * 64, "system": "s", "user": "u",
                 "response": "answered"},
                {"seq": 2, "model": "scripted", "prompt_sha256": "c" * 64,
                 "response_sha256": None, "system": "s", "user": "u",
                 "response": None,
                 "transport_error": "transport failure (TimeoutError: x)"}]
        log.write_text("".join(json.dumps(r) + "\n" for r in rows),
                       encoding="utf-8")
        self.assertEqual(runner.load_transcript(log),
                         [("a" * 64, "answered", None),
                          ("c" * 64, None,
                           "transport failure (TimeoutError: x)")])


# ------------------------------------------------- tombstone replay (D3)
def _replay_log(path: Path) -> list[dict]:
    return [json.loads(l) for l in
            path.read_text(encoding="utf-8").splitlines() if l.strip()]


class ReplayTombstone(unittest.TestCase):
    """A recording that carries transport tombstones replays with NO
    exemption: the recorded error text is re-raised verbatim at the
    recorded position, the replay's own log gains a tombstone row at
    the same position (response=None, response_sha256=None), and the
    sequence stays aligned — the pw3 'evidence invalid' defect class
    (EXP-PLANT-01: 19 holes / 'replay w2: evidence invalid').
    """

    ERR = "transport failure (TimeoutError: timed out)"

    def _transcript(self, hole_index: int | None) -> list[tuple]:
        """(sha, response, err) triples for a synthetic 3-call script."""
        def sha(n: int) -> str:
            return sha256_bytes(f"system{n}\x00user{n}".encode())
        calls = [(sha(0), f"answer-0", None),
                 (sha(1), f"answer-1", None),
                 (sha(2), f"answer-2", None)]
        if hole_index is not None:
            sha_i, resp, _ = calls[hole_index]
            calls[hole_index] = (sha_i, None, self.ERR)
        return calls

    def _serve(self, triples, tmp: Path):
        """Drive a ReplayScriptedLLM through its own recording VIA THE
        PUBLIC ``complete`` (the logging face — tombstones are booked
        by BaseLLM.complete, not by ``_complete``); returns (results,
        replay_log_rows)."""
        llm = runner.ReplayScriptedLLM(triples, run_log=tmp / "run_log.jsonl")
        results: list = []
        for i, (sha, _resp, _err) in enumerate(triples):
            try:
                results.append(llm.complete(f"system{i}", f"user{i}"))
            except LLMError as exc:
                results.append(f"RAISED:{exc}")
        rows = _replay_log(tmp / "run_log.jsonl") if (
            tmp / "run_log.jsonl").exists() else []
        return results, rows

    def test_middle_tombstone_replays_verbatim_and_rebooks(self):
        with tempfile.TemporaryDirectory() as td:
            triples = self._transcript(1)
            results, rows = self._serve(triples, Path(td))
            self.assertEqual(results[1], f"RAISED:{self.ERR}")
            self.assertEqual(results[0], "answer-0")
            self.assertEqual(results[2], "answer-2")   # later calls aligned
            self.assertEqual(len(rows), 3)
            self.assertIsNone(rows[1]["response"])
            self.assertIsNone(rows[1]["response_sha256"])
            self.assertEqual(rows[1]["transport_error"], self.ERR)
            self.assertEqual([r["prompt_sha256"] for r in rows],
                             [t[0] for t in triples])

    def test_first_call_tombstone_replays_verbatim(self):
        with tempfile.TemporaryDirectory() as td:
            triples = self._transcript(0)
            results, rows = self._serve(triples, Path(td))
            self.assertEqual(results[0], f"RAISED:{self.ERR}")
            self.assertEqual(rows[0]["transport_error"], self.ERR)
            self.assertIsNone(rows[0]["response_sha256"])
            self.assertEqual(len(rows), 3)

    def test_hole_free_recording_replays_unchanged(self):
        # backward compatibility: no transport_error key anywhere ->
        # behavior identical to the pre-tombstone replay face
        with tempfile.TemporaryDirectory() as td:
            triples = self._transcript(None)
            results, rows = self._serve(triples, Path(td))
            self.assertEqual(results, ["answer-0", "answer-1", "answer-2"])
            self.assertEqual([r["response"] for r in rows],
                             ["answer-0", "answer-1", "answer-2"])
            self.assertTrue(all("transport_error" not in r for r in rows))

    def test_tampered_tombstone_prompt_is_caught(self):
        # hash-chain discipline holds on tombstone rows: poison a
        # tombstone's prompt hash -> loud mismatch, never a silent pass
        with tempfile.TemporaryDirectory() as td:
            triples = self._transcript(1)
            poisoned = list(triples)
            sha_i, _resp, err = poisoned[1]
            poisoned[1] = (sha_i[:-1] + ("0" if sha_i[-1] != "0" else "1"),
                           _resp, err)
            llm = runner.ReplayScriptedLLM(poisoned)
            with self.assertRaises(LLMError) as ctx:
                llm._complete("system1", "user1")
            self.assertIn("mismatch", str(ctx.exception))

    def test_corrupt_tombstone_row_without_error_text_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            triples = self._transcript(1)
            sha_i, _resp, _err = triples[1]
            bad = list(triples)
            bad[1] = (sha_i, None, None)     # None response, no error text
            llm = runner.ReplayScriptedLLM(bad)
            llm._complete("system0", "user0")            # reach the hole
            with self.assertRaises(LLMError) as ctx:
                llm._complete("system1", "user1")
            self.assertIn("corrupt recording", str(ctx.exception))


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


# ------------------------------------------------------- live-path drivers
ENV_STUB = {"QSA_LLM_BASE_URL": "http://127.0.0.1:8787/v1",
            "QSA_LLM_API_KEY": "", "QSA_LLM_MODEL": "gateway-model"}
CAPS_STUB = (runner.DEFAULT_QPM_CAP, runner.DEFAULT_MAX_IN_FLIGHT,
             {"source": "defaults"})


class OfflineUnitLLM(ScriptedLLM):
    """ScriptedLLM wearing GovernedFlashLLM's usage-ledger shape.

    ``_unit_metrics`` reads ``llm.usage_totals`` (requests, token
    buckets, latency) — a GovernedFlashLLM attribute the plain
    ScriptedLLM lacks. The offline driver substitutes the network face
    but must keep the ledger contract: a scripted answer carries no
    usage block, so every call lands in ``unreported_calls`` — exactly
    what the live client records when the endpoint sends no usage.
    """

    def __init__(self, responses, run_log=None):
        super().__init__(responses, run_log)
        self.usage_totals = {"requests": 0, "prompt_tokens": 0,
                             "completion_tokens": 0, "total_tokens": 0,
                             "latency_s": 0.0, "unreported_calls": 0}

    def _complete(self, system, user):
        out = super()._complete(system, user)
        self.usage_totals["requests"] += 1
        self.usage_totals["unreported_calls"] += 1
        return out


def _offline_unit_stub(responses):
    """The P0CapDerivation pattern applied to the mining phases: the
    network face (_run_live_unit, LLM client included) is replaced
    ENTIRELY, while run_order, the RateGovernor, the isolation check
    and the whole metrics chain stay the production code. Each unit
    gets a fresh scripted queue on its own run log."""
    def fake(env, governor, unit_dir, snapshot_dir, family, order,
             budget, debate_rounds):
        llm = OfflineUnitLLM(list(responses),
                             run_log=Path(unit_dir) / "run_log.jsonl")
        t0 = time.monotonic()
        res = run_order(Path(unit_dir), Path(snapshot_dir), order, llm,
                        budget=budget, family=family,
                        debate_rounds=debate_rounds, verbose=False)
        return {"res": res, "llm": llm, "wall": time.monotonic() - t0}
    return fake


class P1OfflineDrive(unittest.TestCase):
    """Regression: the p1 live driver must run END-TO-END offline.

    CI never executed the phase-driven path, and both HEAD defects the
    live experiment exposed sat exactly there (the P0 cap-derivation
    NameError before any unit ran; the _unit_metrics tuple-rows
    AttributeError right after the FIRST unit finished). This drives
    the real unit -> _unit_metrics -> summary chain for all four
    families and asserts the product shape on disk.
    """

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.snapshot = cls.root / "snapshot"
        build_snapshot(cls.snapshot, seed=11, tickers=8, days=60)
        cls.work = cls.root / "work"
        cls.work.mkdir()
        stub = _offline_unit_stub([H_FAIL, CODE, H_FAIL, CODE])
        with patch.object(runner, "_run_live_unit", stub):
            cls.summary = runner.phase_p1(
                dict(ENV_STUB), CAPS_STUB, cls.work, cls.snapshot,
                budget=BUDGET, debate_rounds=0)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_phase_p1_drives_the_full_unit_to_summary_chain(self):
        summary = self.summary
        self.assertEqual(summary["phase"], "p1")
        self.assertEqual(summary["workers"], 1)
        self.assertEqual(summary["budget"], BUDGET)
        self.assertFalse(summary["aborted"])
        self.assertEqual(summary["unit_errors"], [])
        self.assertEqual(len(summary["units"]), len(runner.FAMILIES))
        expected_keys = {"family", "budget", "debate_rounds", "iterations",
                         "merged", "budget_exhausted", "verdicts",
                         "final_verdict", "admitted", "attribution_classes",
                         "attribution_chain_audit", "sandbox_attempts",
                         "sandbox_cleared", "sandbox_first_pass_rate",
                         "format_failures", "blocked_stages", "requests",
                         "tokens", "llm_latency_s", "wall_s", "run_log",
                         "run_log_entries"}
        for unit in summary["units"]:
            self.assertTrue(expected_keys.issubset(unit),
                            sorted(expected_keys - set(unit)))
            self.assertEqual(unit["iterations"], BUDGET)
            self.assertEqual(unit["merged"], BUDGET)
            self.assertFalse(unit["budget_exhausted"])
            # the unmeetable-bar fixture merges every iteration as an
            # honest negative: trial 1 is a plain threshold_miss, but
            # trial 2 hits the ledger's Bonferroni floor (N=2) and is
            # classified deflation — the mechanical taxonomy at work
            self.assertEqual(unit["attribution_classes"],
                             ["threshold_miss", "deflation"])
            self.assertEqual(unit["verdicts"], {"fail": BUDGET})
            self.assertEqual(unit["requests"], 2 * BUDGET)
            self.assertEqual(unit["tokens"]["unreported_calls"], 2 * BUDGET)
            self.assertEqual(unit["run_log_entries"], 2 * BUDGET)
            self.assertEqual(unit["run_log"],
                             f"p1/unit_{unit['family']}/run_log.jsonl")
            # iteration 2's prompt carries iteration 1's attribution
            audit = unit["attribution_chain_audit"]
            self.assertTrue(audit["chain_continuous"], audit)
            self.assertEqual(audit["carried_prior_attribution"], BUDGET - 1)

    def test_phase_p1_writes_the_summary_and_replay_index_artifacts(self):
        persisted = json.loads((self.work / "p1" / "summary.json")
                               .read_text(encoding="utf-8"))
        self.assertEqual([u["family"] for u in persisted["units"]],
                         list(runner.FAMILIES))
        index = json.loads((self.work / "p1" / "units.json")
                           .read_text(encoding="utf-8"))
        self.assertEqual([row["family"] for row in index],
                         list(runner.FAMILIES))
        for row in index:
            self.assertEqual(row["order"], runner.ORDERS[row["family"]])
            self.assertEqual(row["budget"], BUDGET)
            self.assertTrue((self.work / row["run_log"]).exists())
        status = (self.work / "phase_status.jsonl").read_text("utf-8")
        self.assertEqual(status.count('"phase":"p1"'), len(runner.FAMILIES))

    def test_phase_p2b_smoke_replays_the_p1_products_offline(self):
        """The p2b phase function itself, driven offline off the p1
        artifacts above (ladder shortened to {1, 2} — the full K-ladder
        byte-identity claim is ReplayParity's job)."""
        with patch.object(runner, "K_LADDER", (1, 2)):
            parity = runner.phase_p2b(self.work, self.snapshot)
        self.assertTrue(parity["byte_identical"])
        self.assertEqual(parity["units"], len(runner.FAMILIES))
        self.assertEqual(sorted(parity["per_k"]), ["1", "2"])
        digests = {k: v["aggregate_digest"] for k, v in parity["per_k"].items()}
        self.assertEqual(digests["1"], digests["2"])
        persisted = json.loads((self.work / "p2b" / "parity.json")
                               .read_text(encoding="utf-8"))
        self.assertTrue(persisted["byte_identical"])
        # cross-phase relay, end to end: a fresh state (the p3-only
        # invocation face) rebuilds both segments from the products
        # written by the p1/p2b phases above — no nulls, no companion
        # bundle needed
        state = {"phases": ["p3"],
                 "caps": {"qpm_cap": runner.DEFAULT_QPM_CAP,
                          "max_in_flight": runner.DEFAULT_MAX_IN_FLIGHT,
                          "provenance": {"source": "defaults"}},
                 "timings": {}}
        runner.phase_p3(self.work, state, None)
        manifest = json.loads((self.work / "manifest.json")
                              .read_text(encoding="utf-8"))
        # the manifest's p1 segment IS the units list (the builder's
        # long-standing contract — null meant "no units" live)
        self.assertEqual([u["family"] for u in manifest["p1"]],
                         list(runner.FAMILIES))
        self.assertTrue(manifest["p2b"]["byte_identical"])
        self.assertEqual(manifest["state_relay"],
                         {"p1": "product-file", "p2a": "not-run",
                          "p2b": "product-file"})
        # the relay fed back into the shared state shape, too
        self.assertEqual(state["p2b"]["phase"], "p2b")


class P2aOfflineDrive(unittest.TestCase):
    """Smoke: the p2a concurrency-ladder phase must complete offline.

    Same stub discipline as P1OfflineDrive (K shortened to {1, 4}, two
    units, budget 1 — smoke level); the REAL governor-per-rung, thread
    pool, zero-tolerance isolation check and speedup summary run.
    """

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.snapshot = cls.root / "snapshot"
        build_snapshot(cls.snapshot, seed=13, tickers=8, days=60)
        cls.work = cls.root / "work"
        cls.work.mkdir()
        stub = _offline_unit_stub([H_FAIL, CODE])
        with patch.object(runner, "_run_live_unit", stub), \
                patch.object(runner, "K_LADDER", (1, 4)):
            cls.summary = runner.phase_p2a(
                dict(ENV_STUB), CAPS_STUB, cls.work, cls.snapshot,
                budget=1, n_units=2, debate_rounds=0)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_ladder_completes_with_curve_isolation_and_summary(self):
        summary = self.summary
        self.assertEqual(summary["phase"], "p2a")
        self.assertFalse(summary["aborted"])
        self.assertEqual(summary["unit_errors"], [])
        self.assertTrue(summary["isolation_clean"])
        self.assertEqual(summary["isolation_errors"], [])
        self.assertEqual([row["k"] for row in summary["curve"]], [1, 4])
        for row in summary["curve"]:
            for key in ("wall_s", "requests", "qpm_observed",
                        "n_throttled", "throttled_by_status",
                        "breaker_trips", "aborted", "units_done",
                        "speedup_vs_k1"):
                self.assertIn(key, row)
            self.assertEqual(row["units_done"], 2)
            self.assertFalse(row["aborted"])
            self.assertEqual(row["n_throttled"], 0)
        self.assertEqual(summary["curve"][0]["speedup_vs_k1"], 1.0)
        self.assertIn(summary["speedup"]["verdict"], ("pass", "below-bar"))
        self.assertIn("bottleneck_note", summary["speedup"])
        self.assertTrue(summary["governor"])
        persisted = json.loads((self.work / "p2a" / "summary.json")
                               .read_text(encoding="utf-8"))
        self.assertEqual([r["k"] for r in persisted["curve"]], [1, 4])

    def test_k1_replay_index_lists_every_p2a_unit(self):
        index = json.loads((self.work / "p2a" / "k1" / "units.json")
                           .read_text(encoding="utf-8"))
        self.assertEqual({row["family"] for row in index},
                         {"llmloop_p2a_u00", "llmloop_p2a_u01"})
        for row in index:
            self.assertIn(row["order"], runner.ORDERS.values())
            self.assertTrue((self.work / row["run_log"]).exists())


class UnitMetricsTranscriptShape(unittest.TestCase):
    """Regression lock for e97aa35: _unit_metrics must parse the run
    log's DICT rows itself.

    The defect shipped load_transcript()'s (sha, response) tuples —
    the replay-pair face — into _audit_attribution_chain, which indexes
    dict fields (system/user); the first live p1 unit crashed right
    after finishing. load_transcript keeps the tuple shape for its
    replay callers; this lock pins the boundary: the SAME log feeds
    both faces, and the metrics path reads the dict rows.
    """

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        build_snapshot(cls.root / "snapshot", seed=5, tickers=6, days=40)
        unit = cls.root / "unit"
        cls.llm = ScriptedLLM([H_FAIL, CODE],
                              run_log=unit / "run_log.jsonl")
        cls.res = run_order(unit, cls.root / "snapshot", ORDER, cls.llm,
                            budget=1, family=FAMILY, debate_rounds=0,
                            verbose=False)
        # usage ledger exactly as the live client carries it
        cls.llm.usage_totals = {"requests": 2, "prompt_tokens": 0,
                                "completion_tokens": 0, "total_tokens": 0,
                                "latency_s": 0.0, "unreported_calls": 2}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_load_transcript_stays_tuple_shaped(self):
        triples = runner.load_transcript(self.root / "unit" / "run_log.jsonl")
        self.assertEqual(len(triples), 2)
        self.assertTrue(all(isinstance(t, tuple) for t in triples))

    def test_unit_metrics_reads_dict_rows_off_the_same_log(self):
        log = self.root / "unit" / "run_log.jsonl"
        metrics = runner._unit_metrics(FAMILY, self.res, self.llm, log,
                                       0.05, self.root, 1, 0)
        self.assertEqual(metrics["family"], FAMILY)
        self.assertEqual(metrics["run_log_entries"], 2)
        # split accounting (audit 2.4-4): a clean log is 2 answered / 0
        self.assertEqual(metrics["run_log_entries_answered"], 2)
        self.assertEqual(metrics["run_log_entries_transport_errors"], 0)
        self.assertEqual(metrics["merged"], 1)
        self.assertEqual(metrics["requests"], 2)
        self.assertEqual(metrics["tokens"]["unreported_calls"], 2)
        audit = metrics["attribution_chain_audit"]
        self.assertEqual(audit["hypothesis_calls"], 1)
        self.assertEqual(audit["audited_calls"], 0)  # nothing after call 1
        # a single-call unit has no prior to carry: honest "n/a"
        self.assertEqual(audit["chain_continuous"], "n/a")


class AttributionChainAuditSemantics(unittest.TestCase):
    """The attribution-chain auditor's verdict semantics, pinned.

    LLM-LOOP-LIVE-01's live report read 0/4 units 'chain-discontinuous'
    — every one a FALSE ALARM: three units merged zero iterations and
    one made a single hypothesis call, so there was no prior
    attribution any prompt could have carried. An empty prior form is
    a vacuous audit ("n/a"), not a discontinuity. Separately, the old
    ``cls in user`` substring test counted a class as carried when the
    prompt merely contained it inside other vocabulary
    (``threshold_missing``, ``deflated_evaluate``).
    """

    HYP = runner.SYSTEM_HYPOTHESIS

    @staticmethod
    def _entries(*users):
        return [{"system": AttributionChainAuditSemantics.HYP,
                 "user": user, "response": "{}"} for user in users]

    @staticmethod
    def _merged(cls, it=1):
        return {"iteration": it, "merged": True, "verdict": "fail",
                "attribution": {"class": cls, "evidence": []}}

    def _audit(self, iterations, users):
        return runner._audit_attribution_chain(
            {"iterations": iterations}, self._entries(*users))

    def test_empty_prior_form_is_n_a_not_a_false_alarm(self):
        """The live 0/4 face: no merged iteration anywhere, so no
        prompt could carry anything — 'n/a', never False."""
        blocked = {"iteration": 1, "stage": "factor_sandbox",
                   "blocked": "sandbox"}
        audit = self._audit([blocked, dict(blocked, iteration=2)],
                            ["first prompt", "carries history…"])
        self.assertEqual(audit["audited_calls"], 1)
        self.assertEqual(audit["carried_prior_attribution"], 0)
        self.assertEqual(audit["broken_calls"], 0)
        self.assertEqual(audit["nothing_to_carry_calls"], 1)
        self.assertEqual(audit["chain_continuous"], "n/a")

    def test_single_hypothesis_call_is_n_a(self):
        audit = self._audit([self._merged("threshold_miss")], ["only call"])
        self.assertEqual(audit["hypothesis_calls"], 1)
        self.assertEqual(audit["audited_calls"], 0)
        self.assertEqual(audit["chain_continuous"], "n/a")

    def test_missing_prior_class_breaks_the_chain(self):
        prompt = ("Prior attempts (do not repeat them):\n"
                  "no attribution mentioned here")
        audit = self._audit([self._merged("threshold_miss")],
                            ["first", prompt])
        self.assertFalse(audit["chain_continuous"])
        self.assertEqual(audit["broken_calls"], 1)
        self.assertEqual(audit["carried_prior_attribution"], 0)

    def test_word_boundary_rejects_substring_vocabulary(self):
        """The substring trap: 'threshold_miss' inside
        'threshold_missing' and 'deflation' inside 'deflated_evaluate'
        must NOT count as carried."""
        audit = self._audit(
            [self._merged("threshold_miss"), self._merged("deflation", 2)],
            ["first",
             "avoid threshold_missing again; the floor deflated_evaluate…"])
        self.assertFalse(audit["chain_continuous"])
        self.assertEqual(audit["broken_calls"], 1)

    def test_exact_whole_word_tokens_carry(self):
        audit = self._audit(
            [self._merged("threshold_miss"), self._merged("deflation", 2)],
            ["first",
             "history: {'verdict': 'fail', 'attribution': "
             "{'class': 'threshold_miss'}} then {'class': 'deflation'}"])
        self.assertTrue(audit["chain_continuous"])
        self.assertEqual(audit["carried_prior_attribution"], 1)
        self.assertEqual(audit["broken_calls"], 0)

    def test_a_broken_call_dominates_carried_ones(self):
        users = ["first",
                 "carries {'class': 'threshold_miss'} properly",
                 "this one drops the attribution entirely"]
        audit = self._audit([self._merged("threshold_miss"),
                             self._merged("deflation", 2)], users)
        self.assertEqual(audit["audited_calls"], 2)
        self.assertEqual(audit["carried_prior_attribution"], 1)
        self.assertEqual(audit["broken_calls"], 1)
        self.assertFalse(audit["chain_continuous"])

    def test_nothing_to_carry_mixes_with_carried_without_veto(self):
        """Call 2 has no prior (iteration 1 blocked at sandbox); call 3
        owes iteration 2's class and carries it — the chain is True
        with the vacuous call recorded separately."""
        blocked = {"iteration": 1, "stage": "factor_sandbox",
                   "blocked": "sandbox"}
        audit = self._audit(
            [blocked, self._merged("threshold_miss", 2)],
            ["first", "second (nothing to carry yet)",
             "history {'class': 'threshold_miss'} present"])
        self.assertEqual(audit["audited_calls"], 2)
        self.assertEqual(audit["nothing_to_carry_calls"], 1)
        self.assertEqual(audit["carried_prior_attribution"], 1)
        self.assertTrue(audit["chain_continuous"])


class P3CrossPhaseRelay(unittest.TestCase):
    """The p3 manifest must be complete even when every phase ran as
    its own process — the split-process mode is a feature (recovery,
    resume), not a defect to paper over. The relay rebuilds the
    p1/p2a/p2b manifest segments from the phases' product files; the
    manifest stands whole on its own and no companion bundle is needed
    to complement it.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name) / "work"
        self.work.mkdir()
        runner._write_json(self.work / "p1" / "summary.json",
                           {"phase": "p1", "units": [{"family": "f1"}]},
                           indent=2)
        runner._write_json(self.work / "p2a" / "summary.json",
                           {"phase": "p2a",
                            "curve": [{"k": 1, "wall_s": 1.0}],
                            "speedup": {"verdict": "pass"},
                            "isolation_clean": True}, indent=2)
        runner._write_json(self.work / "p2b" / "parity.json",
                           {"phase": "p2b", "byte_identical": True,
                            "units": 2}, indent=2)

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def _state():
        return {"phases": ["p3"],
                "caps": {"qpm_cap": 30.0, "max_in_flight": 4,
                         "provenance": {}},
                "timings": {}}

    def _manifest(self):
        return json.loads((self.work / "manifest.json")
                          .read_text(encoding="utf-8"))

    def test_missing_segments_are_relayed_from_product_files(self):
        state = self._state()
        runner.phase_p3(self.work, state, None)
        manifest = self._manifest()
        # the manifest's p1 segment IS the units list (the builder's
        # long-standing contract — null meant "no units" live)
        self.assertEqual(manifest["p1"], [{"family": "f1"}])
        self.assertEqual(manifest["p2a"]["curve"], [{"k": 1, "wall_s": 1.0}])
        self.assertEqual(manifest["p2a"]["speedup"], {"verdict": "pass"})
        self.assertTrue(manifest["p2a"]["isolation_clean"])
        self.assertTrue(manifest["p2b"]["byte_identical"])
        self.assertEqual(manifest["state_relay"],
                         {"p1": "product-file", "p2a": "product-file",
                          "p2b": "product-file"})

    def test_in_memory_state_wins_over_product_files(self):
        state = self._state()
        state["p2b"] = {"byte_identical": False, "units": 9}
        runner.phase_p3(self.work, state, None)
        manifest = self._manifest()
        self.assertEqual(manifest["p2b"],
                         {"byte_identical": False, "units": 9})
        relay = manifest["state_relay"]
        self.assertEqual(relay["p2b"], "memory")
        self.assertEqual(relay["p1"], "product-file")

    def test_unrun_phases_stay_null_and_are_recorded(self):
        (self.work / "p2a" / "summary.json").unlink()
        (self.work / "p2b" / "parity.json").unlink()
        runner.phase_p3(self.work, self._state(), None)
        manifest = self._manifest()
        self.assertIsNone(manifest["p2a"]["curve"])
        self.assertIsNone(manifest["p2b"]["byte_identical"])
        self.assertEqual(manifest["state_relay"],
                         {"p1": "product-file", "p2a": "not-run",
                          "p2b": "not-run"})

    def test_unreadable_product_is_recorded_not_swallowed(self):
        (self.work / "p1" / "summary.json").write_text("{truncated",
                                                       encoding="utf-8")
        runner.phase_p3(self.work, self._state(), None)
        manifest = self._manifest()
        self.assertIsNone(manifest["p1"])
        self.assertEqual(manifest["state_relay"]["p1"],
                         "unreadable-product")
        self.assertEqual(manifest["state_relay"]["p2a"], "product-file")


if __name__ == "__main__":
    unittest.main()

"""Unit tests for the git-backed storage layer (registry invariants).

Every test runs against throwaway registries in temp dirs. The heavy
assertions are the determinism nails (same events -> same HEAD +
byte-identical read faces), the tamper detectors (snapshot drift, blob
edits, chain reordering, post-hoc evidence edits) and team keyspace
isolation. Fully offline; the only subprocess is the local git binary.
"""
import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from stratum.evidence import EvidenceError
from stratum.machine import load_deployment, load_state_machine
from stratum.storage import Registry, StorageError

ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = ROOT / "stratum" / "config"
FIXTURE = ROOT / "tests" / "fixtures" / "services" / "stratum" / \
    "order-artifact-001.json"
# pinned at authoring time; the fixture is static (never generated)
FIXTURE_SHA256 = "ef5e0f681480347113209a5f673f49da7d1bfb1b9ff1fefb28ebbbd92a617a0c"

SPEC = b"strategy under test: deterministic demo spec v1\n"


def evidence_for(path: Path, **overrides) -> dict:
    ev = {"uri": "orders://O-2999-0001/test", "path": str(path),
          "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
          "check_level": "machine_verified"}
    ev.update(overrides)
    return ev


class RegistryCase(unittest.TestCase):
    """Base: one machine + deployment pair, fresh registry per test."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.base = Path(self.dir.name)
        self.machine = load_state_machine(CONFIG_DIR)
        self.deployment = load_deployment(CONFIG_DIR)

    def tearDown(self):
        self.dir.cleanup()

    def registry(self, name: str = "registry.git") -> Registry:
        return Registry(self.base / name, self.machine, self.deployment)

    def walk(self, reg: Registry, sid: str = "mom-core",
             team: str = "alpha", actor: str = "alice",
             artifact: Path | None = None):
        """The full six-edge walk with one content deposit."""
        ev = evidence_for(artifact or FIXTURE)
        reg.mutate("register", strategy_id=sid, team=team, actor=actor,
                   note="core family")
        reg.mutate("new_version", strategy_id=sid, team=team, actor=actor,
                   content_bytes=SPEC, content_note="v1")
        reg.mutate("activate", strategy_id=sid, team=team, actor=actor,
                   evidence=ev)
        reg.mutate("quarantine", strategy_id=sid, team=team, actor=actor,
                   note="drift watch")
        reg.mutate("release", strategy_id=sid, team=team, actor=actor,
                   evidence=ev)
        reg.mutate("deprecate", strategy_id=sid, team=team, actor=actor,
                   note="superseded")
        reg.mutate("archive", strategy_id=sid, team=team, actor=actor)

    def git(self, *args: str, root: Path | None = None) -> str:
        return subprocess.run(
            ["git", "-C", str(root or (self.base / "registry.git")), *args],
            capture_output=True, text=True, encoding="utf-8",
            check=True).stdout


class TestDeterminismNails(RegistryCase):
    def test_same_events_same_head_and_identical_read_faces(self):
        a, b = self.registry("reg-a.git"), self.registry("reg-b.git")
        self.walk(a)
        self.walk(b)
        head_a = self.git("rev-parse", "HEAD", root=self.base / "reg-a.git")
        head_b = self.git("rev-parse", "HEAD", root=self.base / "reg-b.git")
        self.assertEqual(head_a, head_b)
        # the two read faces must be byte-identical, not merely equal JSON
        for face in (lambda r: json.dumps(r.team_snapshot("alpha"),
                                          sort_keys=True,
                                          separators=(",", ":")),
                     lambda r: "".join(
                         json.dumps(e, sort_keys=True,
                                    separators=(",", ":")) + "\n"
                         for e in r.team_events("alpha"))):
            self.assertEqual(face(a), face(b))

    def test_commit_contract_exactly_one_commit_per_event(self):
        reg = self.registry()
        self.walk(reg)
        self.assertEqual(len(reg.events), 7)
        count = int(self.git("rev-list", "--count", "HEAD").strip())
        self.assertEqual(count, 7)
        rows = self.git(
            "log", "--reverse", "--format=%an|%ae|%cn|%ce|%ad|%s",
            "--date=iso-strict").strip().splitlines()
        actor_email = f"alice@{self.deployment['author_email_domain']}"
        for i, row in enumerate(rows, start=1):
            an, ae, cn, ce, ad, subject = row.split("|")
            self.assertEqual((an, ae), ("alice", actor_email), row)
            self.assertEqual((cn, ce),
                             (self.deployment["committer_name"],
                              self.deployment["committer_email"]), row)
            self.assertTrue(ad.endswith("+00:00"), row)   # UTC literal nail
            self.assertIn(f"(seq {i})", subject, row)

    def test_dates_derive_from_sequence_not_wall_clock(self):
        from datetime import datetime, timezone
        reg = self.registry()
        self.walk(reg)
        stamps = self.git("log", "--reverse", "--format=%ad",
                          "--date=iso-strict").strip().splitlines()
        base = 1577836800  # fixed logical epoch, 2020-01-01T00:00:00Z
        for i, stamp in enumerate(stamps, start=1):
            want = datetime.fromtimestamp(base + i, tz=timezone.utc) \
                .isoformat()
            self.assertEqual(stamp, want)

    def test_worktree_clean_and_locks_exempt(self):
        reg = self.registry()
        self.walk(reg)
        junk = reg.root / ".locks" / "stale-lock-dir"
        junk.mkdir(exist_ok=True)
        self.assertEqual(self.git("status", "--porcelain").strip(), "")
        self.assertEqual(reg.verify()[0], "zones")

    def test_fresh_registry_verifies_green(self):
        reg = self.registry()
        self.assertEqual(
            reg.verify(),
            ["zones", "event_chain", "replay_snapshot", "version_blobs",
             "evidence", "git_history", "git_clean"])


class TestTamperDetectors(RegistryCase):
    def test_id_reuse_refused_even_after_archiving(self):
        reg = self.registry()
        self.walk(reg)                       # mom-core archived
        with self.assertRaises(StorageError) as ctx:
            reg.mutate("register", strategy_id="mom-core", team="alpha",
                       actor="alice", note="recycled")
        self.assertIn("never reused", str(ctx.exception))

    def test_duplicate_content_deposit_refused(self):
        reg = self.registry()
        reg.mutate("register", strategy_id="mom-core", team="alpha",
                   actor="alice", note="n")
        reg.mutate("new_version", strategy_id="mom-core", team="alpha",
                   actor="alice", content_bytes=SPEC)
        with self.assertRaises(StorageError) as ctx:
            reg.mutate("new_version", strategy_id="mom-core", team="alpha",
                       actor="alice", content_bytes=SPEC)
        self.assertIn("byte-identical", str(ctx.exception))
        self.assertIn("citing v001", str(ctx.exception))

    def test_in_place_blob_edit_detected(self):
        reg = self.registry()
        self.walk(reg)
        blob = reg.root / "versions" / "mom-core" / "v001" / "blob"
        blob.write_bytes(SPEC.replace(b"v1", b"v2-EDITED"))
        with self.assertRaises(StorageError) as ctx:
            reg.verify()
        self.assertIn("edited in place", str(ctx.exception))
        self.assertIn("new-version", str(ctx.exception))

    def test_snapshot_byte_tamper_locates_offset(self):
        reg = self.registry()
        self.walk(reg)
        path = reg.root / "snapshot" / "canonical.json"
        raw = path.read_bytes()
        path.write_bytes(raw.replace(b'"archived"', b'"arvhived"', 1))
        with self.assertRaises(StorageError) as ctx:
            reg.verify()
        msg = str(ctx.exception)
        self.assertIn("snapshot drift", msg)
        self.assertIn("first difference at byte", msg)

    def test_event_reorder_detected(self):
        reg = self.registry()
        self.walk(reg)
        path = reg.root / "events" / "events.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines()
        lines[2], lines[3] = lines[3], lines[2]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        with self.assertRaises(StorageError) as ctx:
            reg.verify()
        self.assertIn("broken", str(ctx.exception))

    def test_commit_count_mismatch_detected(self):
        reg = self.registry()
        self.walk(reg)
        # simulate a hand-amended history: soft reset keeps the files but
        # unwinds two commits, so commits(5) != events(7)
        self.git("reset", "--soft", "HEAD~2")
        with self.assertRaises(StorageError) as ctx:
            reg.verify()
        self.assertIn("commit count", str(ctx.exception))


class TestEvidenceChain(RegistryCase):
    def test_machine_verified_pins_and_stages_bytes(self):
        reg = self.registry()
        artifact = self.base / "artifact.json"
        shutil.copy(FIXTURE, artifact)
        reg.mutate("register", strategy_id="mom-core", team="alpha",
                   actor="alice", note="n")
        reg.mutate("activate", strategy_id="mom-core", team="alpha",
                   actor="alice", evidence=evidence_for(artifact))
        staged = reg.root / "artifacts" / FIXTURE_SHA256
        self.assertTrue(staged.is_file())
        self.assertEqual(
            hashlib.sha256(staged.read_bytes()).hexdigest(), FIXTURE_SHA256)
        self.assertEqual(reg.verify()[0], "zones")

    def test_fake_sha256_refused(self):
        reg = self.registry()
        reg.mutate("register", strategy_id="mom-core", team="alpha",
                   actor="alice", note="n")
        with self.assertRaises(EvidenceError) as ctx:
            reg.mutate("activate", strategy_id="mom-core", team="alpha",
                       actor="alice",
                       evidence=evidence_for(FIXTURE, sha256="f" * 64))
        self.assertIn("hash mismatch", str(ctx.exception))
        self.assertIn("recompute", str(ctx.exception))

    def test_missing_path_refused(self):
        reg = self.registry()
        reg.mutate("register", strategy_id="mom-core", team="alpha",
                   actor="alice", note="n")
        ghost = self.base / "gone.json"
        ev = evidence_for(FIXTURE)
        ev["path"] = str(ghost)
        with self.assertRaises(EvidenceError) as ctx:
            reg.mutate("activate", strategy_id="mom-core", team="alpha",
                       actor="alice", evidence=ev)
        self.assertIn("does not exist", str(ctx.exception))

    def test_artifact_edited_after_activation_detected(self):
        reg = self.registry()
        artifact = self.base / "artifact.json"
        shutil.copy(FIXTURE, artifact)
        reg.mutate("register", strategy_id="mom-core", team="alpha",
                   actor="alice", note="n")
        reg.mutate("activate", strategy_id="mom-core", team="alpha",
                   actor="alice", evidence=evidence_for(artifact))
        artifact.write_text('{"artifact": "tampered"}\n', encoding="utf-8")
        with self.assertRaises(StorageError) as ctx:
            reg.verify()
        self.assertIn("changed after the fact", str(ctx.exception))

    def test_placeholder_warns_passes_through_and_never_stages(self):
        reg = self.registry()
        reg.mutate("register", strategy_id="mom-core", team="alpha",
                   actor="alice", note="n")
        ev = evidence_for(FIXTURE, check_level="placeholder")
        reg.mutate("activate", strategy_id="mom-core", team="alpha",
                   actor="alice", evidence=ev)
        self.assertFalse(
            (reg.root / "artifacts" / FIXTURE_SHA256).exists())
        exported = json.dumps(reg.team_snapshot("alpha"), sort_keys=True)
        self.assertIn("placeholder", exported)   # annotation never stripped
        self.assertEqual(reg.verify()[0], "zones")

    def test_default_check_level_comes_from_deployment(self):
        from stratum.evidence import parse_evidence
        raw = json.dumps({"uri": "u", "path": "p", "sha256": "a" * 64})
        ev = parse_evidence(raw, self.deployment["default_check_level"])
        self.assertEqual(ev["check_level"], "machine_verified")
        ev = parse_evidence(raw, "placeholder")
        self.assertEqual(ev["check_level"], "placeholder")
        with self.assertRaises(EvidenceError):
            parse_evidence("not json", "machine_verified")
        with self.assertRaises(EvidenceError):
            parse_evidence('{"uri": "u"}', "machine_verified")


class TestTeamIsolation(RegistryCase):
    def test_keyspaces_are_mutually_invisible(self):
        reg = self.registry()
        self.walk(reg)                                   # alpha / mom-core
        reg.mutate("register", strategy_id="beta-strat", team="beta",
                   actor="bob", note="beta asset")
        # alpha reads never see the beta asset
        self.assertNotIn("beta-strat",
                         json.dumps(reg.team_snapshot("alpha")))
        self.assertNotIn("beta-strat",
                         json.dumps(reg.list("alpha")))
        self.assertEqual([e["strategy_id"] for e in reg.team_events("alpha")],
                         ["mom-core"] * 7)
        # beta reads never see the alpha asset
        self.assertNotIn("mom-core", json.dumps(reg.team_snapshot("beta")))
        self.assertEqual(reg.list("beta")["count"], 1)
        # mutations cannot reach across the keyspace either
        with self.assertRaises(StorageError) as ctx:
            reg.mutate("quarantine", strategy_id="mom-core", team="beta",
                       actor="bob", note="cross-team reach")
        self.assertIn("not found in team", str(ctx.exception))
        with self.assertRaises(StorageError):
            reg.show("beta-strat", "alpha")
        self.assertEqual(reg.verify()[0], "zones")

    def test_actor_enters_event_and_git_author(self):
        reg = self.registry()
        reg.mutate("register", strategy_id="mom-core", team="alpha",
                   actor="alice", note="n")
        self.assertEqual(reg.events[0]["actor"], "alice")
        self.assertEqual(
            self.git("log", "--format=%an|%ae").strip().split("|"),
            ["alice", f"alice@{self.deployment['author_email_domain']}"])

    def test_slug_rules_guard_paths_and_identities(self):
        reg = self.registry()
        for bad in ("Mom-Core", "mom core", "../escape", "a" * 65):
            with self.assertRaises(StorageError):
                reg.mutate("register", strategy_id=bad, team="alpha",
                           actor="alice", note="n")
            with self.assertRaises(StorageError):
                reg.mutate("register", strategy_id="ok-id", team="alpha",
                           actor=bad, note="n")


class TestReadFaces(RegistryCase):
    def test_events_face_is_seq_monotonic(self):
        reg = self.registry()
        self.walk(reg)
        seqs = [e["seq"] for e in reg.team_events("alpha")]
        self.assertEqual(seqs, list(range(1, 8)))
        for a, b in zip(seqs, seqs[1:]):
            self.assertEqual(b, a + 1)

    def test_show_history_surfaces_old_version_hashes(self):
        reg = self.registry()
        reg.mutate("register", strategy_id="mom-core", team="alpha",
                   actor="alice", note="n")
        reg.mutate("new_version", strategy_id="mom-core", team="alpha",
                   actor="alice", content_bytes=SPEC)
        reg.mutate("new_version", strategy_id="mom-core", team="alpha",
                   actor="alice", content_bytes=SPEC + b"patched\n",
                   content_note="patch")
        shown = reg.show("mom-core", "alpha", with_history=True)
        self.assertEqual([v["version"] for v in shown["versions"]],
                         ["v001", "v002"])
        self.assertNotEqual(shown["versions"][0]["content_sha256"],
                            shown["versions"][1]["content_sha256"])
        self.assertEqual(len(shown["history"]), 3)
        # the superseded v001 hash remains auditable in the snapshot
        self.assertEqual(shown["versions"][0]["content_sha256"],
                         hashlib.sha256(SPEC).hexdigest())


if __name__ == "__main__":
    unittest.main()

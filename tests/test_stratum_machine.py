"""Unit tests for the stratum whitelist state machine and event grammar.

Pure-replay focus: the machine must refuse everything outside the
whitelist, name the legal successors on refusal, keep the hash chain
tamper-evident, and fail closed on the frozen timed-transition slot.
"""
import unittest
from pathlib import Path

from stratum.machine import (GENESIS_HASH, MachineError, StateMachine,
                             entry_hash, load_state_machine, replay)

CONFIG_DIR = Path(__file__).resolve().parents[1] / "stratum" / "config"


def make_machine() -> StateMachine:
    return load_state_machine(CONFIG_DIR)


def ev(seq, prev, etype, sid, payload=None, team="alpha", actor="alice"):
    event = {"seq": seq, "type": etype, "team": team, "actor": actor,
             "strategy_id": sid, "payload": payload or {}, "prev_hash": prev}
    event["entry_hash"] = entry_hash(event)
    return event


def chain(*events):
    out = []
    prev = GENESIS_HASH
    for i, (etype, sid, payload) in enumerate(events, start=1):
        e = ev(i, prev, etype, sid, payload)
        out.append(e)
        prev = e["entry_hash"]
    return out


EVIDENCE = {"uri": "orders://O-2999-0001", "path": "work/a.json",
            "sha256": "a" * 64, "check_level": "machine_verified"}


class TestConfig(unittest.TestCase):
    def test_default_six_states_six_edges(self):
        m = make_machine()
        self.assertEqual(
            set(m.states),
            {"draft", "registered", "active", "deprecated", "quarantined",
             "archived"})
        self.assertEqual(
            set(m.transitions),
            {"register", "activate", "deprecate", "quarantine", "release",
             "archive"})
        self.assertEqual(set(m.content_edges), {"new_version"})

    def test_requires_matrix(self):
        m = make_machine()
        self.assertEqual(m.transitions["register"]["requires"], "note")
        self.assertEqual(m.transitions["activate"]["requires"], "evidence")
        self.assertEqual(m.transitions["deprecate"]["requires"], "note")
        self.assertEqual(m.transitions["quarantine"]["requires"], "note")
        self.assertEqual(m.transitions["release"]["requires"], "evidence")
        self.assertEqual(m.transitions["archive"]["requires"], "none")
        self.assertEqual(m.transitions["register"]["to"], "registered")
        self.assertEqual(m.transitions["release"]["to"], "origin")
        self.assertEqual(m.transitions["archive"]["from"], ["deprecated"])

    def test_timed_transition_frozen_off(self):
        import json
        cfg = json.loads((CONFIG_DIR / "statemachine.json").read_text())
        self.assertIn("quarantine_auto_archive_days", cfg)
        self.assertIsNone(cfg["quarantine_auto_archive_days"])

    def test_timer_enable_fails_closed(self):
        import json
        cfg = json.loads((CONFIG_DIR / "statemachine.json").read_text())
        cfg["quarantine_auto_archive_days"] = 30
        with self.assertRaises(MachineError) as ctx:
            StateMachine(cfg)
        self.assertIn("frozen OFF", str(ctx.exception))
        self.assertIn("null", str(ctx.exception))

    def test_unknown_format_refused(self):
        with self.assertRaises(MachineError):
            StateMachine({"format": "someone-elses.v9", "states": ["draft"],
                          "transitions": {}})

    def test_bad_edge_target_refused(self):
        import json
        cfg = json.loads((CONFIG_DIR / "statemachine.json").read_text())
        cfg["transitions"]["activate"]["to"] = "valhalla"
        with self.assertRaises(MachineError) as ctx:
            StateMachine(cfg)
        self.assertIn("activate", str(ctx.exception))


class TestWhitelist(unittest.TestCase):
    def test_unknown_id_is_implicitly_draft(self):
        m = make_machine()
        # activate on an unknown id refuses naming the draft successors
        with self.assertRaises(MachineError) as ctx:
            m.check("activate", None)
        msg = str(ctx.exception)
        for fragment in ("cannot apply 'activate'", "state 'draft'",
                         "legal successors of 'draft'", "register", "fix:"):
            self.assertIn(fragment, msg)

    def test_six_illegal_edges_each_refused(self):
        m = make_machine()
        illegal = [
            ("activate", "draft"),          # draft has no activate edge
            ("deprecate", "registered"),    # only active deprecates
            ("release", "active"),          # only quarantined releases
            ("archive", "active"),          # archive only from deprecated
            ("activate", "active"),         # re-activation is not an edge
            ("quarantine", "quarantined"),  # already quarantined
        ]
        for edge, state in illegal:
            origin = "registered" if edge == "release" else None
            with self.assertRaises(MachineError) as ctx:
                m.check(edge, state, origin=origin)
            msg = str(ctx.exception)
            self.assertIn(f"cannot apply '{edge}'", msg, (edge, state))
            self.assertIn(f"state '{state}'", msg, (edge, state))
            self.assertIn("legal successors of", msg)
            self.assertIn("fix:", msg)

    def test_activate_on_unknown_id_names_draft_successors(self):
        m = make_machine()
        with self.assertRaises(MachineError) as ctx:
            m.check("activate", None)  # unknown id == implicit draft
        msg = str(ctx.exception)
        self.assertIn("state 'draft'", msg)
        self.assertIn("register (to registered)", msg)

    def test_requires_matrix_refusals_name_the_flag(self):
        m = make_machine()
        with self.assertRaises(MachineError) as ctx:
            m.check_requires("register", note=None, evidence=None)
        self.assertIn("--note", str(ctx.exception))
        with self.assertRaises(MachineError) as ctx:
            m.check_requires("register", note="   ", evidence=None)
        self.assertIn("--note", str(ctx.exception))
        with self.assertRaises(MachineError) as ctx:
            m.check_requires("activate", note=None, evidence=None)
        self.assertIn("--evidence", str(ctx.exception))
        # archive takes no evidence: extra attachments keep the matrix clean
        with self.assertRaises(MachineError) as ctx:
            m.check_requires("archive", note=None, evidence=EVIDENCE)
        self.assertIn("takes no evidence", str(ctx.exception))
        # the happy sides pass silently
        m.check_requires("register", note="why", evidence=None)
        m.check_requires("activate", note=None, evidence=EVIDENCE)
        m.check_requires("archive", note=None, evidence=None)

    def test_release_needs_a_replayed_origin(self):
        m = make_machine()
        with self.assertRaises(MachineError) as ctx:
            m.check("release", "quarantined", origin=None)
        self.assertIn("origin", str(ctx.exception))
        self.assertEqual(
            m.check("release", "quarantined", origin="active"), "active")
        self.assertEqual(
            m.check("release", "quarantined", origin="registered"),
            "registered")


class TestReplay(unittest.TestCase):
    def test_full_walk_reaches_archived_and_release_replays_origin(self):
        m = make_machine()
        events = chain(
            ("register", "mom", {"note": "n"}),
            ("activate", "mom", {"evidence": dict(EVIDENCE)}),
            ("quarantine", "mom", {"note": "drift"}),
            ("release", "mom", {"evidence": dict(EVIDENCE)}),
            ("deprecate", "mom", {"note": "old"}),
            ("archive", "mom", {}),
        )
        snap = m.replay(events)
        st = snap["strategies"]["mom"]
        self.assertEqual(st["state"], "archived")
        self.assertEqual(st["team"], "alpha")
        self.assertIsNone(st["pre_quarantine_state"])
        self.assertEqual([e["seq"] for e in st["evidence"]], [2, 4])
        self.assertEqual(st["event_seqs"], [1, 2, 3, 4, 5, 6])

    def test_quarantine_from_archived_then_release_returns_archived(self):
        m = make_machine()
        events = chain(
            ("register", "old", {"note": "n"}),
            ("activate", "old", {"evidence": dict(EVIDENCE)}),
            ("deprecate", "old", {"note": "old"}),
            ("archive", "old", {}),
            ("quarantine", "old", {"note": "recheck"}),
            ("release", "old", {"evidence": dict(EVIDENCE)}),
        )
        st = m.replay(events)["strategies"]["old"]
        self.assertEqual(st["state"], "archived")
        self.assertEqual(st["pre_quarantine_state"], None)

    def test_id_reuse_refused_in_replay(self):
        m = make_machine()
        events = chain(("register", "mom", {"note": "n"}),
                       ("register", "mom", {"note": "again"}))
        with self.assertRaises(MachineError) as ctx:
            m.replay(events)
        self.assertIn("cannot apply 'register'", str(ctx.exception))

    def test_seq_gap_detected(self):
        m = make_machine()
        e1 = ev(1, GENESIS_HASH, "register", "mom", {"note": "n"})
        e3 = ev(3, e1["entry_hash"], "quarantine", "mom", {"note": "x"})
        with self.assertRaises(MachineError) as ctx:
            m.replay([e1, e3])
        self.assertIn("sequence broken", str(ctx.exception))

    def test_prev_hash_break_detected(self):
        m = make_machine()
        e1 = ev(1, GENESIS_HASH, "register", "mom", {"note": "n"})
        e2 = ev(2, GENESIS_HASH, "quarantine", "mom", {"note": "x"})
        with self.assertRaises(MachineError) as ctx:
            m.replay([e1, e2])
        self.assertIn("prev_hash", str(ctx.exception))

    def test_edited_event_detected(self):
        m = make_machine()
        events = chain(("register", "mom", {"note": "n"}))
        events[0]["payload"]["note"] = "rewritten history"
        with self.assertRaises(MachineError) as ctx:
            m.replay(events)
        self.assertIn("entry_hash", str(ctx.exception))

    def test_reordered_events_detected(self):
        m = make_machine()
        events = chain(("register", "mom", {"note": "n"}),
                       ("quarantine", "mom", {"note": "x"}))
        swapped = [events[1], events[0]]
        with self.assertRaises(MachineError) as ctx:
            m.replay(swapped)
        msg = str(ctx.exception)
        self.assertIn("broken", msg)   # sequence or hash link, either way dead
        self.assertIn("restore the original events file", msg)

    def test_unknown_event_type_refused(self):
        m = make_machine()
        events = chain(("resurrect", "mom", {}))
        with self.assertRaises(MachineError) as ctx:
            m.replay(events)
        self.assertIn("unknown event type", str(ctx.exception))

    def test_team_stamp_frozen_at_registration(self):
        m = make_machine()
        events = chain(("register", "mom", {"note": "n"}),
                       ("quarantine", "mom", {"note": "x"}))
        events[1]["team"] = "beta"
        events[1]["entry_hash"] = entry_hash(events[1])
        with self.assertRaises(MachineError) as ctx:
            m.replay(events)
        self.assertIn("team", str(ctx.exception))

    def test_version_ledger_monotonic_with_parent(self):
        m = make_machine()
        events = chain(
            ("register", "mom", {"note": "n"}),
            ("new_version", "mom", {"version": "v001",
                                    "content_sha256": "b" * 64,
                                    "content_path": "versions/mom/v001/blob",
                                    "note": "", "parent_version": None}),
            ("new_version", "mom", {"version": "v002",
                                    "content_sha256": "c" * 64,
                                    "content_path": "versions/mom/v002/blob",
                                    "note": "", "parent_version": "v001"}),
        )
        st = m.replay(events)["strategies"]["mom"]
        self.assertEqual([v["version"] for v in st["versions"]],
                         ["v001", "v002"])
        # a forged version label breaks the ledger
        events[2]["payload"]["version"] = "v007"
        events[2]["entry_hash"] = entry_hash(events[2])
        with self.assertRaises(MachineError) as ctx:
            m.replay(events)
        self.assertIn("append-only", str(ctx.exception))

    def test_new_version_on_unknown_id_refused(self):
        m = make_machine()
        events = chain(("new_version", "ghost",
                        {"version": "v001", "content_sha256": "b" * 64,
                         "content_path": "x", "note": "",
                         "parent_version": None}))
        with self.assertRaises(MachineError) as ctx:
            m.replay(events)
        self.assertIn("unknown strategy", str(ctx.exception))

    def test_content_edge_never_changes_state(self):
        m = make_machine()
        events = chain(
            ("register", "mom", {"note": "n"}),
            ("new_version", "mom", {"version": "v001",
                                    "content_sha256": "b" * 64,
                                    "content_path": "p", "note": "",
                                    "parent_version": None}),
        )
        st = m.replay(events)["strategies"]["mom"]
        self.assertEqual(st["state"], "registered")


if __name__ == "__main__":
    unittest.main()

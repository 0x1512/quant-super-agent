"""State machine and replay: whitelist edges, immutability guarantees,
replay determinism, and the negative controls the graph must refuse.

Negative-control mapping:

* state forgery is structurally impossible to replay: an event whose
  ``from`` disagrees with the replayed state fails loudly;
* type laundering is structurally impossible: no event vocabulary
  carries a type or field mutation, so a refuted line of knowledge can
  never be silently relabeled into a conclusion;
* refuted knowledge is never deleted — it stays in the graph with its
  state, and the history stays in the stream.
"""
import unittest

from astrolabe.schema import SchemaError
from astrolabe.state import (GRAPH_FORMAT, STATES, StateError,
                             legal_successors, replay, team_graph)

TEAM = "alpha"


def reg_event(seq: int, asset_id: str, *, team: str = TEAM,
              asset_type: str = "hypothesis", fields=None, edges=None,
              caliber=None) -> dict:
    return {"seq": seq, "type": "asset_registered", "team": team,
            "actor": "alice",
            "asset": {"id": asset_id, "type": asset_type,
                      "fields": fields if fields is not None
                      else {"mechanism": "m"},
                      "caliber": caliber,
                      "evidence_level": "asserted",
                      "origin": None, "cite": None},
            "edges": edges or []}


def state_event(seq: int, asset_id: str, edge: str, from_state: str,
                to_state: str, *, note="reason", successor=None,
                team: str = TEAM) -> dict:
    return {"seq": seq, "type": "state_changed", "team": team,
            "actor": "alice", "id": asset_id, "edge": edge,
            "from": from_state, "to": to_state, "note": note,
            "successor": successor}


class TestWhitelist(unittest.TestCase):
    def test_states_frozen(self):
        self.assertEqual(STATES, ("active", "refuted", "superseded",
                                  "archived"))

    def test_legal_successors_table(self):
        self.assertEqual(legal_successors("active"),
                         ("refuted", "superseded", "archived"))
        self.assertEqual(legal_successors("refuted"), ("archived",))
        self.assertEqual(legal_successors("superseded"), ("archived",))
        self.assertEqual(legal_successors("archived"), ())

    def test_lifecycle_walk(self):
        events = [reg_event(1, "H-1"),
                  state_event(2, "H-1", "refute", "active", "refuted"),
                  state_event(3, "H-1", "archive", "refuted", "archived")]
        graph = replay(events)
        asset = graph["teams"][TEAM]["assets"]["H-1"]
        self.assertEqual(asset["state"], "archived")

    def test_refuted_never_deleted(self):
        events = [reg_event(1, "H-1"),
                  state_event(2, "H-1", "refute", "active", "refuted")]
        asset = replay(events)["teams"][TEAM]["assets"]["H-1"]
        self.assertEqual(asset["state"], "refuted")   # still in the graph
        self.assertEqual(asset["type"], "hypothesis")  # unchanged


class TestWhitelistRefusals(unittest.TestCase):
    def test_refute_of_refuted_lists_legal_successors(self):
        events = [reg_event(1, "H-1"),
                  state_event(2, "H-1", "refute", "active", "refuted"),
                  state_event(3, "H-1", "refute", "refuted", "refuted")]
        with self.assertRaises(StateError) as ctx:
            replay(events)
        message = str(ctx.exception)
        self.assertIn("archived", message)   # the only legal successor
        self.assertIn("fix:", message)

    def test_archive_of_archived_is_terminal(self):
        events = [reg_event(1, "H-1"),
                  state_event(2, "H-1", "archive", "active", "archived"),
                  state_event(3, "H-1", "archive", "archived", "archived")]
        with self.assertRaises(StateError):
            replay(events)

    def test_supersede_without_successor_refused(self):
        events = [reg_event(1, "H-1"),
                  state_event(2, "H-1", "supersede", "active",
                              "superseded", successor=None)]
        with self.assertRaises(StateError) as ctx:
            replay(events)
        self.assertIn("--successor", str(ctx.exception))

    def test_supersede_of_missing_successor_refused(self):
        events = [reg_event(1, "H-1"),
                  state_event(2, "H-1", "supersede", "active",
                              "superseded", successor="H-9")]
        with self.assertRaises(StateError):
            replay(events)

    def test_supersede_of_inactive_successor_refused(self):
        events = [reg_event(1, "H-1"), reg_event(2, "H-2"),
                  state_event(3, "H-2", "refute", "active", "refuted"),
                  state_event(4, "H-1", "supersede", "active",
                              "superseded", successor="H-2")]
        with self.assertRaises(StateError) as ctx:
            replay(events)
        self.assertIn("not active", str(ctx.exception))

    def test_self_supersede_refused(self):
        events = [reg_event(1, "H-1"),
                  state_event(2, "H-1", "supersede", "active",
                              "superseded", successor="H-1")]
        with self.assertRaises(StateError):
            replay(events)

    def test_refute_without_note_refused(self):
        events = [reg_event(1, "H-1"),
                  state_event(2, "H-1", "refute", "active", "refuted",
                              note=None)]
        with self.assertRaises(StateError):
            replay(events)

    def test_supersede_appends_supersedes_edge_successor_first(self):
        events = [reg_event(1, "H-1"), reg_event(2, "H-2"),
                  state_event(3, "H-1", "supersede", "active",
                              "superseded", successor="H-2")]
        edges = replay(events)["teams"][TEAM]["edges"]
        self.assertEqual(edges, [{"src": "H-2", "dst": "H-1",
                                  "type": "supersedes"}])


class TestReplayIntegrity(unittest.TestCase):
    def test_from_state_forgery_refused(self):
        events = [reg_event(1, "H-1"),
                  state_event(2, "H-1", "refute", "superseded", "refuted")]
        with self.assertRaises(StateError) as ctx:
            replay(events)
        self.assertIn("diverges", str(ctx.exception))

    def test_target_state_forgery_refused(self):
        events = [reg_event(1, "H-1"),
                  state_event(2, "H-1", "refute", "active", "zombie")]
        with self.assertRaises(StateError):
            replay(events)

    def test_seq_not_monotonic_refused(self):
        events = [reg_event(1, "H-1"), reg_event(1, "H-2")]
        with self.assertRaises(StateError) as ctx:
            replay(events)
        self.assertIn("seq-monotonic", str(ctx.exception))

    def test_duplicate_registration_refused(self):
        events = [reg_event(1, "H-1"), reg_event(2, "H-1")]
        with self.assertRaises(StateError) as ctx:
            replay(events)
        self.assertIn("re-registers", str(ctx.exception))

    def test_unknown_event_type_refused(self):
        events = [{"seq": 1, "type": "rewrite_history", "team": TEAM,
                   "actor": "mallory"}]
        with self.assertRaises(StateError):
            replay(events)

    def test_foreign_team_asset_is_invisible_to_state_edges(self):
        events = [reg_event(1, "H-1", team="beta"),
                  state_event(2, "H-1", "refute", "active", "refuted")]
        with self.assertRaises(StateError) as ctx:
            replay(events)
        self.assertIn("does not exist in team 'alpha'", str(ctx.exception))

    def test_malformed_asset_in_stream_refused(self):
        events = [reg_event(1, "H-1", asset_type="rumor")]
        with self.assertRaises(SchemaError):
            replay(events)

    def test_type_laundering_is_structurally_impossible(self):
        # every legal event shape either creates (asset_registered) or
        # moves state (state_changed): neither carries a type/field
        # mutation, so no event sequence can turn a taboo into a
        # conclusion — re-registration is refused outright
        events = [reg_event(1, "E-1", asset_type="taboo",
                            fields={"verdict": "fail"}),
                  reg_event(2, "E-1", asset_type="conclusion",
                            fields={"verdict": "pass"})]
        with self.assertRaises(StateError):
            replay(events)

    def test_replay_is_deterministic_in_edge_order(self):
        # registration order legitimately assigns seq (the creating
        # event's position is part of an asset); the EDGE FACE must not
        # depend on that order — it is sorted at rebuild time
        taboo_first = [
            reg_event(1, "E-1", asset_type="taboo",
                      edges=[{"src": "E-1", "dst": "H-1",
                              "type": "contradicts"}]),
            reg_event(2, "H-1")]
        hypothesis_first = [
            reg_event(1, "H-1"),
            reg_event(2, "E-1", asset_type="taboo",
                      edges=[{"src": "E-1", "dst": "H-1",
                              "type": "contradicts"}])]
        edges_a = replay(taboo_first)["teams"][TEAM]["edges"]
        edges_b = replay(hypothesis_first)["teams"][TEAM]["edges"]
        self.assertEqual(edges_a, edges_b)

    def test_replayed_assets_carry_their_creating_seq(self):
        events = [reg_event(i, f"G-{i}") for i in range(1, 7)]
        events.append(reg_event(7, "H-1"))
        asset = replay(events)["teams"][TEAM]["assets"]["H-1"]
        self.assertEqual(asset["seq"], 7)


class TestTeamScoping(unittest.TestCase):
    def test_team_graph_returns_only_its_keyspace(self):
        graph = replay([reg_event(1, "H-1", team=TEAM),
                        reg_event(2, "H-2", team="beta")])
        scoped = team_graph(graph, TEAM)
        self.assertEqual(scoped["format"], GRAPH_FORMAT)
        self.assertEqual(sorted(scoped["assets"]), ["H-1"])
        self.assertEqual(sorted(team_graph(graph, "beta")["assets"]), ["H-2"])
        self.assertEqual(team_graph(graph, "gamma")["assets"], {})


if __name__ == "__main__":
    unittest.main()

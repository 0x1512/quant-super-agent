"""mcp_bridge — the stdio JSON-RPC 2.0 minimal face (Phase 4 §1.4).

Protocol tests by PIPE INJECTION: real frames go into a subprocess's
stdin, expected frames come out of stdout byte-for-byte (golden bytes,
``sort_keys`` format). Notifications answer silence, unknown methods
answer -32601, garbage answers -32700, tool errors answer isError
results — and stdout stays pure protocol (stderr carries no frames).
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import qsa
from qsa.mcp_bridge import _wire, handle_message, serve


def _msg(**kw) -> str:
    kw.setdefault("jsonrpc", "2.0")
    return json.dumps(kw, ensure_ascii=False)


def _run_bridge(stdin_text: str, root: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "qsa.mcp_bridge", "--root", str(root)],
        input=stdin_text, capture_output=True, text=True, timeout=120)


class ProtocolSubprocessTest(unittest.TestCase):
    """§1.4-1: initialize → tools/list → tools/call×N → unknown →
    notification, all through a real subprocess."""

    def test_full_session_golden_bytes(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            frames = "\n".join([
                _msg(id=1, method="initialize",
                     params={"protocolVersion": "2024-11-05"}),
                _msg(method="notifications/initialized"),      # ACK: silence
                _msg(id=2, method="tools/list"),
                _msg(id=3, method="tools/call",
                     params={"name": "qsa_submit_order",
                             "arguments": {"goal": "动量策略测试"}}),
                _msg(id=4, method="tools/call",
                     params={"name": "qsa_watch_snapshot",
                             "arguments": {}}),
                _msg(id=5, method="tools/call",
                     params={"name": "qsa_order_status",
                             "arguments": {"order_id": "ORD-ef795e0c74"}}),
                _msg(id=6, method="tools/call",
                     params={"name": "qsa_nonexistent", "arguments": {}}),
                _msg(id=7, method="bogus/method"),
                _msg(id=8, method="ping"),
                "{not json",
            ]) + "\n"
            proc = _run_bridge(frames, root)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            lines = proc.stdout.splitlines()
            # 9 frames out: notifications and the notification-ish
            # garbage line each consume one input line without answering
            self.assertEqual(len(lines), 9)
            decoded = [json.loads(ln) for ln in lines]   # every line = JSON
            self.assertTrue(all(ln and ln == ln.strip() for ln in lines))

            # initialize: echo protocolVersion + dynamic serverInfo
            self.assertEqual(decoded[0]["id"], 1)
            self.assertEqual(decoded[0]["result"]["protocolVersion"],
                             "2024-11-05")
            self.assertEqual(decoded[0]["result"]["capabilities"],
                             {"tools": {}})
            self.assertEqual(decoded[0]["result"]["serverInfo"],
                             {"name": "qsa-mcp-bridge",
                              "version": qsa.__version__})
            # the frame is byte-stable (sort_keys golden face)
            self.assertEqual(lines[0], _wire({
                "jsonrpc": "2.0", "id": 1,
                "result": decoded[0]["result"]}).rstrip("\n"))

            # tools/list: the six names, verbatim, from the TOOLS table
            self.assertEqual(decoded[1]["id"], 2)
            from qsa.cli_json import TOOLS
            self.assertEqual(decoded[1]["result"],
                             {"tools": json.loads(json.dumps(TOOLS))})

            # submit: result envelope + the receipt inside content[0].text
            self.assertEqual(decoded[2]["id"], 3)
            self.assertFalse(decoded[2]["result"]["isError"])
            receipt = json.loads(decoded[2]["result"]["content"][0]["text"])
            self.assertEqual(receipt["order_id"], "ORD-ef795e0c74")
            self.assertEqual(receipt["status"], "admitted")
            self.assertIn("qsa watch", receipt["watch"])

            # snapshot: identical to the liveboard face on the same root
            self.assertEqual(decoded[3]["id"], 4)
            from qsa import liveboard
            snap = json.loads(decoded[3]["result"]["content"][0]["text"])
            direct = liveboard.snapshot(root)
            self.assertEqual(
                json.dumps(snap, sort_keys=True),
                json.dumps(direct, sort_keys=True))

            # order status of the submitted order: admitted, slots empty
            self.assertEqual(decoded[4]["id"], 5)
            status = json.loads(decoded[4]["result"]["content"][0]["text"])
            self.assertEqual(status["status"], "admitted")

            # unknown tool → isError result (no dropped connection)
            self.assertEqual(decoded[5]["id"], 6)
            self.assertTrue(decoded[5]["result"]["isError"])
            self.assertIn("unknown tool",
                          decoded[5]["result"]["content"][0]["text"])

            # unknown method + ping → -32601, byte-golden
            for idx, mid in ((6, 7), (7, 8)):
                self.assertEqual(decoded[idx]["id"], mid)
                self.assertEqual(decoded[idx]["error"]["code"], -32601)
            self.assertEqual(
                lines[7], _wire({"jsonrpc": "2.0", "id": 8,
                                 "error": {"code": -32601,
                                           "message": decoded[7]["error"]
                                           ["message"]}}).rstrip("\n"))

            # garbage line → -32700 with null id
            self.assertEqual(decoded[8]["id"], None)
            self.assertEqual(decoded[8]["error"]["code"], -32700)

            # stderr carries no protocol frames (stdout-only discipline)
            self.assertNotIn('"jsonrpc"', proc.stderr)
            self.assertNotIn('"result"', proc.stderr)
        finally:
            tmp.cleanup()

    def test_double_run_same_root_bytes_identical(self):
        """§1.4-4: same tmp root, two runs of the READ-ONLY frame set
        (initialize / tools/list / watch_snapshot), stdout diff = 0.
        (submit is the one write tool — it is pinned in the session
        test above, not in this replay pin.)"""
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            run_tool_sub = subprocess.run(
                [sys.executable, "-m", "qsa.cli_json", "call",
                 "qsa_submit_order",
                 json.dumps({"goal": "动量策略测试"}),
                 "--root", str(root)],
                capture_output=True, text=True, timeout=60)
            self.assertEqual(run_tool_sub.returncode, 0, run_tool_sub.stderr)
            frames = "\n".join([
                _msg(id=1, method="initialize",
                     params={"protocolVersion": "2024-11-05"}),
                _msg(id=2, method="tools/list"),
                _msg(id=3, method="tools/call",
                     params={"name": "qsa_watch_snapshot",
                             "arguments": {}}),
                _msg(id=4, method="tools/call",
                     params={"name": "qsa_order_status",
                             "arguments": {"order_id": "ORD-ef795e0c74"}}),
            ]) + "\n"
            first = _run_bridge(frames, root)
            second = _run_bridge(frames, root)
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(first.stdout, second.stdout)
            self.assertEqual(
                first.stdout.encode("utf-8"),
                second.stdout.encode("utf-8"))
        finally:
            tmp.cleanup()


class InProcessTest(unittest.TestCase):
    """Loop mechanics without a subprocess: EOF exit 0, notification
    silence, and the stdout-purity of the serve() writer."""

    def test_serve_eof_exit_zero_and_ack_silence(self):
        import io as _io
        stdin = _io.StringIO(_msg(method="notifications/initialized")
                             + "\n" + "\n"        # blank line tolerated
                             + _msg(id=1, method="tools/list") + "\n")
        out = _io.StringIO()
        rc = serve(stdin, out, root="work")
        self.assertEqual(rc, 0)
        frames = out.getvalue().splitlines()
        self.assertEqual(len(frames), 1)          # notification = silence
        self.assertEqual(json.loads(frames[0])["id"], 1)

    def test_handle_message_notification_returns_none(self):
        self.assertIsNone(handle_message(
            {"jsonrpc": "2.0", "method": "notifications/cancelled"},
            root="work"))

    def test_invalid_request_shape(self):
        frame = json.loads(handle_message({"method": 42}, root="work"))
        self.assertEqual(frame["error"]["code"], -32600)


if __name__ == "__main__":
    unittest.main()

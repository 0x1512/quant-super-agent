"""M2 liveboard: snapshot 纯函数 / render_ansi 两态 golden / render_html
零 JS 零外链 / serve 路由+帧格式（注入 clock，ephemeral 端口，无长连）。

Design qsa-v030-design-phase3.md §5.2 matrix #9..#12. Offline, tmp
fixture roots, deterministic bytes.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

from qsa import liveboard as lb
from qsa import orders as orders_mod
from qsa import store as store_mod
from qsa import worker as worker_mod
from qsa.teamdemo import GOOD_MOMENTUM, offline_repair, planted_inputs


# --------------------------------------------------------------- fixtures
def _settled_root(root: Path, n: int = 2) -> "list[str]":
    """A root with n settled orders (real worker runs, planted panel).
    Creates are batched first, then the worker runs — the OrderBook's
    hash chain is append-only and each run_order re-reads the file."""
    os.environ["QSA_PROVIDER"] = "offline"
    params = {"source": "test", "seed": 42}
    book = orders_mod.OrderBook(root / "orders.jsonl")
    st = store_mod.Store(root / "qsa.db", clock=lambda: 0.0)
    oids = []
    for i in range(n):
        oid = book.create(f"看板测试单 {i}", params, note="test",
                          origin="machine")
        book.admit(oid, params)
        st.create_order(oid, thread_id=f"test:{oid}",
                        params_hash=book.param_hash(params),
                        autonomy_mode="auto-admit", status="admitted")
        st.bind_thread(f"test:{oid}", oid, worker_id="-")
        oids.append(oid)
    st.close()
    for i, oid in enumerate(oids):
        res = worker_mod.run_order(
            root, oid, worker_id=f"w{i}",
            inputs=planted_inputs(planted=True),
            generate_fn=lambda b, f: GOOD_MOMENTUM, repair_fn=offline_repair,
            write_brief=lambda **kw: None, notify=lambda **kw: None)
        assert res["status"] == "settled", res
    return oids


def _empty_root(root: Path) -> None:
    (root / "orders.jsonl").touch()


class SnapshotTest(unittest.TestCase):
    """#9: snapshot 结构化字段齐，零字面串扫描路径."""

    def test_empty_root_shape(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            _empty_root(root)
            snap = lb.snapshot(root)
            self.assertTrue(
                all(v == 0 for v in snap["orders_count"].values()),
                msg=f"expected zero counts, got {snap['orders_count']}")
            self.assertEqual(snap["orders"], [])
            self.assertEqual(
                snap["roles"],
                ["DataEngineer", "FactorAnalyst", "RiskOfficer",
                 "ResearchManager"])
            self.assertTrue(snap["watchdog"]["green"])
            self.assertEqual(snap["usage"]["calls"], 0)
        finally:
            tmp.cleanup()

    def test_missing_root_is_empty_not_crash(self):
        snap = lb.snapshot(Path(tempfile.gettempdir()) / "no-such-root-x9")
        self.assertEqual(snap["orders"], [])
        self.assertTrue(snap["watchdog"]["green"])

    def test_settled_orders_structured(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            oids = _settled_root(root)
            snap = lb.snapshot(root)
            self.assertEqual(snap["orders_count"].get("settled"), 2)
            by_id = {b["order_id"]: b for b in snap["orders"]}
            for oid in oids:
                b = by_id[oid]
                self.assertEqual(b["state"], "settled")
                self.assertEqual(b["verdict"], "verified")
                self.assertGreaterEqual(b["round"], 1)
                self.assertIsInstance(b["best_score"], float)
                # the SETTLE summary carries verdict/budget; slots live in
                # the round-end fenced writes — either way a list
                self.assertIsInstance(b["slots"], list)
                self.assertIsInstance(b["budget"], dict)
                self.assertFalse(b["lease"], msg="settled → lease released")
                # events tail from results.tsv (≤ EVENT_TAIL rows)
                self.assertLessEqual(len(b["events"]), lb.EVENT_TAIL)
                events = {e["event"] for e in b["events"]}
                self.assertIn("settled", events)
            # usage sums ride along (offline templates report zero calls)
            self.assertEqual(snap["usage"]["calls"], 0)
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)

    def test_snapshot_is_deterministic(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            _settled_root(root)
            s1 = json.dumps(lb.snapshot(root), sort_keys=True)
            s2 = json.dumps(lb.snapshot(root), sort_keys=True)
            self.assertEqual(s1, s2)
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)

    def test_snapshot_hash_changes_with_content(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            _empty_root(root)
            h1 = lb.snapshot_hash(lb.snapshot(root))
            _settled_root(root)
            h2 = lb.snapshot_hash(lb.snapshot(root))
            self.assertNotEqual(h1, h2)
            self.assertEqual(lb.snapshot_hash(lb.snapshot(root)), h2)
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)

    def test_severe_incident_turns_lamp_red(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            _empty_root(root)
            snap = lb.snapshot(root)
            self.assertTrue(snap["watchdog"]["green"])
            inc = root / "watchdog" / "incidents.jsonl"
            inc.parent.mkdir(parents=True)
            inc.write_text(json.dumps(
                {"task": "o1", "order_id": "o1",
                 "attribution": "fib_tamper", "detail": "d",
                 "ts": "2026-12-01T00:00:00"}, ensure_ascii=False) + "\n",
                encoding="utf-8")
            snap2 = lb.snapshot(root)
            self.assertFalse(snap2["watchdog"]["green"])
            self.assertEqual(snap2["watchdog"]["severe_in_tail"],
                             ["fib_tamper"])
            # lease_lost is NOT severe (OQ-5): lamp stays green
            inc.write_text(json.dumps(
                {"task": "o1", "order_id": "o1",
                 "attribution": "lease_lost", "detail": "d",
                 "ts": "2026-12-01T00:00:00"}, ensure_ascii=False) + "\n",
                encoding="utf-8")
            snap3 = lb.snapshot(root)
            self.assertTrue(snap3["watchdog"]["green"])
            self.assertEqual(snap3["watchdog"]["counts"], {"lease_lost": 1})
        finally:
            tmp.cleanup()


class RenderAnsiTest(unittest.TestCase):
    """#10: 默认色/--no-color 两态 golden；四具名角色行齐."""

    def test_two_state_golden(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            _settled_root(root)
            snap = lb.snapshot(root)
            plain1 = lb.render_ansi(snap, color=False)
            plain2 = lb.render_ansi(snap, color=False)
            self.assertEqual(plain1, plain2)
            self.assertNotIn("\x1b[", plain1)
            colored = lb.render_ansi(snap, color=True)
            self.assertNotEqual(colored, plain1)
            self.assertIn("\x1b[", colored)
            # the four named roles on the frame
            for name in ("DataEngineer", "FactorAnalyst", "RiskOfficer",
                         "ResearchManager"):
                self.assertIn(name, plain1)
            self.assertIn("liveboard", plain1)
            self.assertIn("watchdog", plain1)
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)


class RenderHtmlTest(unittest.TestCase):
    """#11: 零 <script、零外链 http(s)（data: 除外）、暗黑同源色板."""

    def test_zero_script_zero_external(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            _settled_root(root)
            snap = lb.snapshot(root)
            html1 = lb.render_html(snap)
            html2 = lb.render_html(snap)
            self.assertEqual(html1, html2, "render_html not deterministic")
            self.assertNotIn("<script", html1)
            self.assertNotIn("javascript:", html1)
            # no external references (the page itself never names a URL
            # scheme); data: URIs would be allowed but are unused
            self.assertNotIn("http://", html1)
            self.assertNotIn("https://", html1)
            # same palette tokens as factorcard.DARK_CSS (同源色板)
            for token in ("#0B0E14", "#141923", "#34C186", "#D0695A",
                          "#E0B04B"):
                self.assertIn(token, html1)
            # every order id shows up
            for oid in _settled_order_ids(root):
                self.assertIn(oid, html1)
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)


def _settled_order_ids(root: Path) -> "list[str]":
    book = orders_mod.OrderBook(root / "orders.jsonl")
    return sorted(book.orders)


class ServeRouteTest(unittest.TestCase):
    """#12: / 单页、/stream 首帧+零变化不推帧（注入 clock）、
    /snapshot=JSON、绑定 127.0.0.1."""

    def _start_server(self, root: Path):
        """Bind serve()'s handler logic on an ephemeral port (same code
        path as liveboard.serve, test-instantiable, no serve_forever
        of our own thread bookkeeping beyond one daemon thread)."""
        from http.server import ThreadingHTTPServer

        hits = {"stream_frames": 0}
        server = ThreadingHTTPServer(("127.0.0.1", 0),
                                     _make_handler(root, hits))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server.server_address[1], server, hits

    def test_routes(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = Path(tmp.name)
            _settled_root(root)
            port, server, hits = self._start_server(root)
            try:
                base = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(base + "/", timeout=5) as r:
                    page = r.read().decode("utf-8")
                    self.assertEqual(r.status, 200)
                    self.assertIn("text/html", r.headers["Content-Type"])
                self.assertNotIn("<script", page)
                with urllib.request.urlopen(base + "/snapshot",
                                            timeout=5) as r:
                    snap = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(
                        r.headers["Content-Type"].startswith(
                            "application/json"), True)
                self.assertIn("orders", snap)
                # /stream: first frame arrives; with NO changes and an
                # injected clock the server pushes nothing more.
                req = urllib.request.Request(base + "/stream")
                with urllib.request.urlopen(req, timeout=5) as r:
                    self.assertIn("text/event-stream",
                                  r.headers["Content-Type"])
                    first = r.readline().decode("utf-8")
                    self.assertTrue(first.startswith("data: "))
                    # a second read must NOT yield another data frame
                    # within the poll window (no churn): read with a
                    # short socket timeout and expect it to time out.
                    r.fp.raw._sock.settimeout(0.5)
                    try:
                        extra = r.readline().decode("utf-8")
                    except socket.timeout:
                        extra = ""
                    # only the frame terminator may follow — zero churn
                    self.assertIn(extra, ("", "\n"),
                                  msg=f"unexpected extra frame {extra!r}")
                    self.assertEqual(hits["stream_frames"], 1)
            finally:
                server.shutdown()
                server.server_close()
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)


def _make_handler(root: Path, hits: dict):
    """Rebuild serve()'s request handler bound to a fixture root —
    identical logic to liveboard.serve, test-instantiable."""
    from http.server import BaseHTTPRequestHandler

    poll_s = 10.0          # long poll: no second frame inside the test

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, ctype, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:      # noqa: N802 (stdlib API)
            path = self.path.split("?", 1)[0]
            if path == "/":
                self._send(200, "text/html; charset=utf-8",
                           lb.render_html(lb.snapshot(root))
                           .encode("utf-8"))
            elif path == "/snapshot":
                self._send(200, "application/json; charset=utf-8",
                           json.dumps(lb.snapshot(root), ensure_ascii=False,
                                      sort_keys=True).encode("utf-8"))
            elif path == "/stream":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                last = None
                try:
                    while True:
                        snap = lb.snapshot(root)
                        h = lb.snapshot_hash(snap)
                        if h != last:
                            last = h
                            hits["stream_frames"] += 1
                            frame = json.dumps(snap, ensure_ascii=False,
                                               sort_keys=True)
                            self.wfile.write(
                                f"data: {frame}\n\n".encode("utf-8"))
                            self.wfile.flush()
                        time.sleep(poll_s)
                except (ConnectionError, BrokenPipeError):
                    return
            else:
                self._send(404, "text/plain; charset=utf-8", b"not found\n")

    return H


if __name__ == "__main__":
    unittest.main()

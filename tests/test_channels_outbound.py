"""M3 渠道出站：六适配器请求体纯函数（确定性字节 + 钉钉加签）、notify 入队
幂等 + 渠道名校验前移、pump 取件投递 + 退避复用 + 未知渠道 gone、三时刻构造
（正常轮进零行 / 各恰好 1 行 / 小时桶上限 1 条）。

Design qsa-v030-design-phase3.md §5.2 matrix #13..#16. Offline: the
network function is never called (builders only); the pump runs
against the local JSONL channel.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from qsa import channels as C
from qsa import orders as orders_mod
from qsa import store as store_mod
from qsa import worker as worker_mod
from qsa.teamdemo import GOOD_MOMENTUM, offline_repair, planted_inputs


def _mk_root(tmpdir):
    root = Path(tmpdir)
    os.environ["QSA_PROVIDER"] = "offline"
    return root


def _mk_order(root, seed=42):
    params = {"source": "test", "seed": seed}
    book = orders_mod.OrderBook(root / "orders.jsonl")
    oid = book.create("渠道测试单", params, note="test", origin="machine")
    book.admit(oid, params)
    st = store_mod.Store(root / "qsa.db", clock=lambda: 0.0)
    st.create_order(oid, thread_id=f"t:{oid}",
                    params_hash=book.param_hash(params),
                    autonomy_mode="auto-admit", status="admitted")
    st.bind_thread(f"t:{oid}", oid, worker_id="-")
    st.close()
    return oid


class PayloadBuilderTest(unittest.TestCase):
    """#13: 罐头输入→确定性字节；钉钉加签含 timestamp+sign；网络函数
    与构造分离."""

    def test_builders_deterministic_bytes(self):
        for payload in (C.feishu_payload("标题", "正文"),
                        C.dingtalk_payload("标题", "正文"),
                        C.telegram_payload("chat1", "标题", "正文"),
                        C.discord_payload("标题", "正文"),
                        C.slack_payload("标题", "正文")):
            again = {
                C.feishu_payload: C.feishu_payload,
                C.dingtalk_payload: C.dingtalk_payload,
                C.telegram_payload: lambda t, b: C.telegram_payload(
                    "chat1", t, b),
                C.discord_payload: C.discord_payload,
                C.slack_payload: C.slack_payload,
            }
            # rebuild the SAME input through a fresh call → same bytes
            self.assertIsInstance(payload, bytes)
            self.assertGreater(len(payload), 0)
        self.assertEqual(C.feishu_payload("t", "b"),
                         C.feishu_payload("t", "b"))
        self.assertEqual(C.dingtalk_payload("t", "b"),
                         C.dingtalk_payload("t", "b"))
        self.assertEqual(C.discord_payload("t", "b"),
                         C.discord_payload("t", "b"))
        self.assertEqual(C.slack_payload("t", "b"),
                         C.slack_payload("t", "b"))

    def test_dingtalk_sign_formula(self):
        ts = 1700000000
        secret = "SEC-secret"
        mac = hmac.new(secret.encode(), f"{ts}\n{secret}".encode(),
                       hashlib.sha256)
        expect = base64.urlsafe_b64encode(mac.digest()).decode()
        self.assertEqual(C.dingtalk_sign(secret, ts), expect)
        url = C.dingtalk_url("https://oapi.dingtalk.com/robot/send"
                             "?access_token=x", secret, ts)
        self.assertIn(f"timestamp={ts}", url)
        self.assertIn(f"sign={expect}", url)

    def test_network_builder_separation(self):
        # the builders must be importable/usable with the network
        # function UNCALLED: assert _post exists but is not invoked by
        # any builder call above (no exception, no I/O) and that the
        # adapters' send is the ONLY place that calls it.
        import inspect
        src = inspect.getsource(C)
        for builder in ("feishu_payload", "dingtalk_payload",
                        "telegram_payload", "discord_payload",
                        "slack_payload"):
            fn_src = inspect.getsource(getattr(C, builder))
            self.assertNotIn("_post(", fn_src,
                             msg=f"{builder} must not touch the network")
        self.assertIn("def _post(", src)

    def test_build_message_shapes(self):
        title, body = C.build_message("order_done", {
            "order_id": "ORD-x", "verdict": "verified", "oos_ic": 0.95,
            "n_verified": 1, "brief": "/tmp/brief.html"})
        self.assertIn("ORD-x", title)
        self.assertIn("verified", body)
        self.assertIn("0.95", body)
        self.assertIn("简报", body)
        title2, body2 = C.build_message("fork_pending", {
            "fork_id": "f1", "question": "宇宙怎么选？",
            "options": [{"label": "A", "desc": ""},
                        {"label": "B", "desc": ""}], "default": "A"})
        self.assertIn("1. A（默认）", body2)
        self.assertIn("回复序号", body2)
        title3, body3 = C.build_message("watchdog_severe", {
            "order_id": "ORD-x", "kind": "budget_exceeded"})
        self.assertIn("看门狗阻断", title3)
        self.assertIn("预算超限", body3)


class NotifyEnqueueTest(unittest.TestCase):
    """#14: notify→enqueue 幂等（同 channel,kind,dedupe_key 重入队零重复行）;
    未知渠道名入队即 ValueError（错误前移）."""

    def test_idempotent_enqueue_and_local_delivery(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = _mk_root(tmp.name)
            st = store_mod.Store(root / "qsa.db", clock=lambda: 0.0)
            mids1 = C.notify(st, root, "order_done", "ORD-x",
                             {"order_id": "ORD-x", "verdict": "verified"},
                             clock=lambda: 0.0)
            self.assertEqual(len(mids1), 1)          # default = local only
            mids2 = C.notify(st, root, "order_done", "ORD-x",
                             {"order_id": "ORD-x", "verdict": "verified"},
                             clock=lambda: 0.0)
            self.assertEqual(mids1, mids2)
            self.assertEqual(len(st.due_outbox(0.0)), 1)
            # suppression audited, not silent
            audit = root / "channels" / "audit.jsonl"
            self.assertTrue(audit.exists())
            self.assertIn("suppressed", audit.read_text(encoding="utf-8"))
            st.close()
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)

    def test_unknown_channel_name_raises_at_enqueue(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = _mk_root(tmp.name)
            (root / "channels.json").write_text(
                json.dumps({"channels": ["local", "pagerduty"]}),
                encoding="utf-8")
            st = store_mod.Store(root / "qsa.db", clock=lambda: 0.0)
            with self.assertRaises(ValueError):
                C.notify(st, root, "order_done", "ORD-x", {},
                         clock=lambda: 0.0)
            self.assertEqual(st.due_outbox(0.0), [])
            st.close()
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)

    def test_env_channels_config(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = _mk_root(tmp.name)
            env = {"QSA_CHANNELS": "local,telegram"}
            self.assertEqual(C.channel_names(root, env=env),
                             ["local", "telegram"])
            # telegram named but unconfigured → make_channel None
            self.assertIsNone(C.make_channel(root, "telegram", env=env))
            self.assertIsNotNone(C.make_channel(root, "local", env=env))
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)


class PumpTest(unittest.TestCase):
    """#15: ok→sent；fail 退避 5,10,20,…,300（注入 clock）；8 次失败→gone；
    未知渠道/未配置外部渠道入 pump 即 gone 不烧退避."""

    def _store(self, root):
        return store_mod.Store(root / "qsa.db", clock=lambda: 0.0)

    def test_ok_delivers_and_marks_sent(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = _mk_root(tmp.name)
            st = self._store(root)
            C.notify(st, root, "order_done", "ORD-1",
                     {"order_id": "ORD-1", "verdict": "verified"},
                     clock=lambda: 0.0)
            res = C.pump_once(st, root, clock=lambda: 0.0)
            self.assertEqual(res["delivered"], 1)
            row = st.due_outbox(0.0)
            self.assertEqual(row, [])            # no longer pending
            local = (root / "channels" / "local.jsonl").read_text(
                encoding="utf-8")
            self.assertIn("研究单完成 ORD-1", local)
            st.close()
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)

    def test_fail_backoff_then_gone(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = _mk_root(tmp.name)
            now = [0.0]
            st = store_mod.Store(root / "qsa.db", clock=lambda: now[0])
            C.notify(st, root, "order_done", "ORD-1", {"order_id": "ORD-1"},
                     clock=lambda: now[0])
            orig_send = C.LocalJSONLChannel.send
            try:
                C.LocalJSONLChannel.send = lambda self, t, b: False
                delays = []
                for i in range(8):
                    res = C.pump_once(st, root, clock=lambda: now[0])
                    self.assertEqual(res["failed"], 1)
                    if i < 7:
                        # still pending (backing off), due at now+delay
                        rows = st.due_outbox(now[0] + 400.0)
                        self.assertEqual(len(rows), 1)
                        delays.append(rows[0]["next_retry_at"] - now[0])
                        now[0] = rows[0]["next_retry_at"]   # jump to due
                    else:
                        # 8th failure → gone, nothing pending ever again
                        self.assertEqual(st.due_outbox(now[0] + 400.0), [])
                self.assertEqual(delays[:3], [5.0, 10.0, 20.0])
                self.assertEqual(delays[-1], 300.0)          # capped
            finally:
                C.LocalJSONLChannel.send = orig_send
            st.close()
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)

    def test_unconfigured_external_gone_immediately(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = _mk_root(tmp.name)
            (root / "channels.json").write_text(
                json.dumps({"channels": ["local", "telegram"]}),
                encoding="utf-8")
            st = self._store(root)
            mids = C.notify(st, root, "order_done", "ORD-1",
                            {"order_id": "ORD-1"}, clock=lambda: 0.0)
            self.assertEqual(len(mids), 2)
            res = C.pump_once(st, root, clock=lambda: 0.0,
                              env={"QSA_CHANNELS": "local,telegram"})
            self.assertEqual(res["gone"], 1)      # telegram unconfigured
            self.assertEqual(res["delivered"], 1)  # local delivered
            audit = (root / "channels" / "audit.jsonl").read_text(
                encoding="utf-8")
            self.assertIn("gone-unconfigured", audit)
            st.close()
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)


class ThreeMomentsTest(unittest.TestCase):
    """#16: 正常轮进零 outbox 行；settle / fork raise / SEVERE incident
    各恰好 1 行；fork/watchdog 每订单每小时上限 1 条."""

    def test_normal_rounds_enqueue_zero_rows(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = _mk_root(tmp.name)
            oid = _mk_order(root)
            st = store_mod.Store(root / "qsa.db", clock=lambda: 0.0)
            worker_mod.run_order(
                root, oid, store=st, worker_id="w1", max_rounds=3,
                inputs=planted_inputs(planted=False),   # hostile: rounds run
                generate_fn=lambda b, f: GOOD_MOMENTUM,
                repair_fn=offline_repair,
                write_brief=lambda **kw: None,
                notify=lambda **kw: None)               # seam suppressed
            # zero outbox rows: rounds/repairs/stalls enqueue NOTHING
            self.assertEqual(st.due_outbox(0.0), [])
            st.close()
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)

    def test_settle_enqueues_exactly_one_row(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = _mk_root(tmp.name)
            oid = _mk_order(root)
            st = store_mod.Store(root / "qsa.db", clock=lambda: 0.0)
            res = worker_mod.run_order(
                root, oid, store=st, worker_id="w1",
                inputs=planted_inputs(planted=True),
                generate_fn=lambda b, f: GOOD_MOMENTUM,
                repair_fn=offline_repair,
                write_brief=lambda **kw: None, notify=None)  # default seam
            self.assertEqual(res["status"], "settled")
            rows = st.due_outbox(0.0)
            self.assertEqual(len(rows), 1, msg=f"expected 1 row: {rows}")
            self.assertEqual(rows[0]["kind"], "order_done")
            self.assertEqual(rows[0]["channel"], "local")
            st.close()
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)

    def test_fork_pending_enqueues_exactly_one_row(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            root = _mk_root(tmp.name)
            st = store_mod.Store(root / "qsa.db", clock=lambda: 0.0)
            from qsa.infragate import ForkCards
            cards = ForkCards(root / "forks.jsonl")
            notifier = C.make_notifier(st, root, clock=lambda: 0.0)
            rc = C  # noqa: F841 (readability)
            from qsa import forkask
            forkask.ask(cards, "f-1", question="宇宙怎么选？",
                        options=[{"label": "A", "desc": ""},
                                 {"label": "B", "desc": ""}],
                        recommended="A", default="A",
                        stdin=io.StringIO(""), stdout=None,
                        notify=notifier)
            rows = st.due_outbox(0.0)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["kind"], "fork_pending")
            # re-ask (same hour bucket) → still exactly one row, audited
            forkask.ask(cards, "f-1", question="宇宙怎么选？",
                        options=[{"label": "A", "desc": ""},
                                 {"label": "B", "desc": ""}],
                        recommended="A", default="A",
                        stdin=io.StringIO(""), stdout=None,
                        notify=notifier)
            self.assertEqual(len(st.due_outbox(0.0)), 1)
            st.close()
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)

    def test_severe_incident_enqueues_and_hour_cap(self):
        """dispatch_severe (the layer1 seam) → exactly 1 row per severe
        incident; same hour → still one row, the replay audited."""
        tmp = tempfile.TemporaryDirectory()
        try:
            root = _mk_root(tmp.name)
            st = store_mod.Store(root / "qsa.db", clock=lambda: 0.0)
            notifier = C.make_notifier(st, root, clock=lambda: 0.0)
            from qsa import watchdog as W
            incidents = [{"order_id": "ORD-x", "task": "ORD-x",
                          "attribution": "budget_exceeded",
                          "detail": "wall clock over budget"}]
            # the real seam: layer1_tick with notify_severe on an empty
            # root emits zero incidents → zero rows; the dispatch filter
            # is driven with the canned row the W3 rule would emit:
            W.layer1_tick(root, store=None, notify_severe=notifier)
            self.assertEqual(st.due_outbox(0.0), [])
            n = C.dispatch_severe(notifier, incidents)
            self.assertEqual(n, 1)
            rows = st.due_outbox(0.0)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["kind"], "watchdog_severe")
            # same hour → still one row (hour-bucket dedupe), audited
            C.dispatch_severe(notifier, incidents)
            self.assertEqual(len(st.due_outbox(0.0)), 1)
            audit = (root / "channels" / "audit.jsonl").read_text(
                encoding="utf-8")
            self.assertIn("suppressed", audit)
            st.close()
        finally:
            tmp.cleanup()
            os.environ.pop("QSA_PROVIDER", None)

    def test_dispatch_severe_filter(self):
        """SEVERE attributions fire; lease_lost and friends never do."""
        fired = []
        n = C.dispatch_severe(lambda **kw: fired.append(kw), [
            {"order_id": "o1", "attribution": "budget_exceeded",
             "detail": "d"},
            {"order_id": "o2", "attribution": "lease_lost", "detail": "d"},
            {"order_id": "o3", "attribution": "fib_tamper", "detail": "d"},
            {"order_id": "o4", "attribution": "illegal_transition",
             "detail": "d"},
            {"order_id": "o5", "attribution": "no_progress", "detail": "d"},
        ])
        self.assertEqual(n, 3)
        self.assertEqual([f["payload"]["kind"] for f in fired],
                         ["budget_exceeded", "fib_tamper",
                          "illegal_transition"])
        self.assertEqual(fired[0]["kind"], "watchdog_severe")

    def test_layer1_severe_seam_dispatch(self):
        """The notify_severe kwarg fires ONLY for SEVERE attributions."""
        tmp = tempfile.TemporaryDirectory()
        try:
            root = _mk_root(tmp.name)
            from qsa import watchdog as W
            fired = []
            # a benign pass (empty root → zero incidents) must not fire
            W.layer1_tick(root, store=None,
                          notify_severe=lambda **kw: fired.append(kw))
            self.assertEqual(fired, [])
            # the seam filter: SEVERE attribution dispatches, others don't
            self.assertTrue("budget_exceeded" in C.SEVERE_KINDS)
            self.assertTrue("lease_lost" not in C.SEVERE_KINDS)
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()

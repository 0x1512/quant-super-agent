"""Channels — SUPERAGENT_PLAN #8 (continuity across channels).

The same conversation continues whether the human is at the terminal,
dropping files into an inbox directory, or POSTing a webhook: every
channel funnels into the same handler, which CHAINS the previous run's
leaderboard (memory lives on the blackboard + run artifacts, not in
the channel). A follow-up asked over CLI and over inbox therefore
reuses the SAME leaderboard and produces the SAME verdict — asserted
in tests.

Adapters:

* CLIChannel     — direct call, response returned as text;
* InboxChannel   — poll <root>/inbox/*.json, reply to <root>/outbox/;
* WebhookChannel — stdlib http server; POST /message appends to the
  inbox dir (so webhook degrades to the inbox path), GET /health.

Message JSON: {"id": "...", "text": "把门槛收紧到 0.05"}.
Reply JSON: {"id", "mode", "summary", "report", "channel"}.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import followup


def handle(text: str, prev_dir: Path, channel: str = "cli") -> dict:
    """One message in, one verdict out — chained to the last run."""
    res = followup.run(Path(prev_dir), text)
    if res["mode"] == "refuse":
        return {"mode": "refuse", "summary": res["reason"],
                "report": None, "channel": channel}
    n = len(res.get("winners", res.get("kept", [])))
    return {"mode": res["mode"],
            "summary": (f"{res['mode']}: {n} 个候选留在新门槛下"
                        f"（零重算，链式复用上次 leaderboard）"),
            "report": res.get("report"), "channel": channel}


class CLIChannel:
    """The human is here, right now."""

    name = "cli"

    def __init__(self, prev_dir: Path):
        self.prev_dir = Path(prev_dir)

    def deliver(self, text: str) -> dict:
        return handle(text, self.prev_dir, channel=self.name)


class InboxChannel:
    """The human drops JSON files; replies land next to them."""

    name = "inbox"

    def __init__(self, root: Path, prev_dir: Path):
        self.root = Path(root)
        self.prev_dir = Path(prev_dir)
        (self.root / "inbox").mkdir(parents=True, exist_ok=True)
        (self.root / "outbox").mkdir(parents=True, exist_ok=True)

    def poll(self) -> list[dict]:
        """Process every pending message once; returns the replies."""
        replies = []
        for p in sorted((self.root / "inbox").glob("*.json")):
            if (self.root / "outbox" / p.name).exists():
                continue                        # already answered
            try:
                msg = json.loads(p.read_text("utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            reply = handle(msg.get("text", ""), self.prev_dir,
                           channel=self.name)
            reply["id"] = msg.get("id", p.stem)
            out = self.root / "outbox" / p.name
            out.write_text(json.dumps(reply, ensure_ascii=False,
                                      indent=1), encoding="utf-8")
            replies.append(reply)
        return replies


class WebhookChannel:
    """POST /message {"text": "..."} -> inbox file -> poll for reply.

    Deliberately thin: the webhook never runs research inline. It
    appends to the inbox and the same poll loop answers every channel.
    """

    name = "webhook"

    def __init__(self, root: Path, prev_dir: Path, host: str = "127.0.0.1",
                 port: int = 8788):
        self.root = Path(root)
        self.prev_dir = Path(prev_dir)
        self.inbox = InboxChannel(root, prev_dir)
        self.port = port
        chan = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):          # silence per-request noise
                pass

            def do_GET(self):
                if self.path == "/health":
                    body = b'{"ok": true}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_POST(self):
                if self.path != "/message":
                    self.send_response(404)
                    self.end_headers()
                    return
                n = int(self.headers.get("Content-Length", 0))
                try:
                    msg = json.loads(self.rfile.read(n) or b"{}")
                except json.JSONDecodeError:
                    self.send_response(400)
                    self.end_headers()
                    return
                mid = msg.get("id") or f"wh-{time.strftime('%H%M%S')}"
                (chan.inbox.root / "inbox" / f"{mid}.json").write_text(
                    json.dumps({"id": mid, "text": msg.get("text", "")},
                               ensure_ascii=False), encoding="utf-8")
                # answer synchronously through the SAME poll path
                replies = chan.inbox.poll()
                reply = next((r for r in replies if r["id"] == mid),
                             {"id": mid, "mode": "queued"})
                body = json.dumps(reply, ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._srv = ThreadingHTTPServer((host, port), Handler)
        self._thread: threading.Thread | None = None

    def start(self) -> "WebhookChannel":
        self._thread = threading.Thread(target=self._srv.serve_forever,
                                        daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()

    def deliver(self, text: str, msg_id: str | None = None) -> dict:
        msg_id = msg_id or f"wh-{time.strftime('%H%M%S')}"
        payload = json.dumps({"id": msg_id, "text": text}).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/message", data=payload,
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())


# ====================================================================
# Outbound (Phase 3 §3, dimension 5): webhook adapters + outbox pump
# + the three restrained notify moments. The INBOUND trio above is
# untouched. Red lines: stdlib only, network functions physically
# separated from payload builders (CI never hits the network), the
# outbox store semantics (INSERT OR IGNORE dedup, backoff 5→300s,
# gone at 8 failures) are reused — never re-implemented.
# ====================================================================
from typing import Callable

import base64                                   # noqa: E402 (section import)
import hashlib                                  # noqa: E402
import hmac                                     # noqa: E402

#: OQ-5 default (card 2026N0005) — the incident attributions worth a
#: push. Same set liveboard renders red; lease_lost is NOT here
#: (routine self-heal, the patrol owns it).
SEVERE_KINDS = frozenset(
    {"fib_tamper", "illegal_transition", "budget_exceeded"})

#: plain-language hint per severe kind (offline rule template — the
#: same spirit as watchdog.explain, one sentence, no jargon).
SEVERE_HINT = {
    "fib_tamper": "证据面疑似被篡改——合并已阻断，请人工核对工作树",
    "illegal_transition": "订单账本出现非法状态迁移——已阻断，请查账本",
    "budget_exceeded": "预算超限（轮数/墙钟/模型调用）——循环已强制结算",
}

#: the two capped moments: at most ONE enqueue per order per wall-clock
#: hour (the cap is CONSTRUCTED: the dedupe_key carries the hour
#: bucket, so the store's INSERT OR IGNORE dedup does the limiting).
CAPPED_KINDS = frozenset({"fork_pending", "watchdog_severe"})

#: known adapter names — a name outside this set is a permanent config
#: error, rejected AT ENQUEUE TIME (ValueError), never burned in the
#: pump's backoff.
REGISTRY = ("local", "github", "feishu", "dingtalk", "telegram",
            "discord", "slack")

CHANNELS_FILENAME = "channels.json"
CHANNELS_ENV = "QSA_CHANNELS"
AUDIT_FILENAME = "audit.jsonl"


# ------------------------------------------------------ payload builders
def feishu_payload(title: str, body: str) -> bytes:
    """Feishu custom-bot text message — deterministic bytes."""
    return json.dumps({"msg_type": "text",
                       "content": {"text": f"{title}\n{body}"}},
                      ensure_ascii=False, sort_keys=True).encode("utf-8")


def dingtalk_sign(secret: str, ts: int) -> str:
    """DingTalk signed-webhook signature: base64(hmac-sha256(secret,
    f"{ts}\\n{secret}")) urlsafe — the documented formula, stdlib only."""
    mac = hmac.new(secret.encode("utf-8"),
                   f"{ts}\n{secret}".encode("utf-8"), hashlib.sha256)
    return base64.urlsafe_b64encode(mac.digest()).decode("ascii")


def dingtalk_url(url: str, secret: str, ts: int) -> str:
    return url + f"&timestamp={ts}&sign={dingtalk_sign(secret, ts)}"


def dingtalk_payload(title: str, body: str) -> bytes:
    return json.dumps({"msgtype": "text",
                       "text": {"content": f"{title}\n{body}"}},
                      ensure_ascii=False, sort_keys=True).encode("utf-8")


def telegram_url(token: str) -> str:
    return f"https://api.telegram.org/bot{token}/sendMessage"


def telegram_payload(chat_id: str, title: str, body: str) -> bytes:
    return json.dumps({"chat_id": chat_id,
                       "text": f"{title}\n{body}"},
                      ensure_ascii=False, sort_keys=True).encode("utf-8")


def discord_payload(title: str, body: str) -> bytes:
    return json.dumps({"content": f"**{title}**\n{body}"},
                      ensure_ascii=False, sort_keys=True).encode("utf-8")


def slack_payload(title: str, body: str) -> bytes:
    return json.dumps({"text": f"*{title}*\n{body}"},
                      ensure_ascii=False, sort_keys=True).encode("utf-8")


def _post(url: str, payload: bytes, *, timeout: float = 10.0) -> str:
    """THE network function — urllib POST, returns the body text,
    raises on any non-2xx/transport error. Only ever called from the
    six adapters' send(); the builders above never import network."""
    req = urllib.request.Request(url, data=payload,
                                 headers={"Content-Type":
                                          "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


# ------------------------------------------------------------ adapters
class LocalJSONLChannel:
    """<root>/channels/<name>.jsonl append — the always-available
    simulate/test channel (零配置 default; 绝不外发)."""

    name = "local"

    def __init__(self, root: Path, name: str = "local"):
        self.root = Path(root)
        self.fname = name
        (self.root / "channels").mkdir(parents=True, exist_ok=True)

    def send(self, title: str, body: str) -> bool:
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "channel": self.fname, "title": title, "body": body}
        p = self.root / "channels" / f"{self.fname}.jsonl"
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True


class GitHubCommentChannel:
    """Simulated GitHub comment (the gh-fake precedent): records the
    comment payload as JSONL. Explicitly enabled via config."""

    name = "github"

    def __init__(self, root: Path, repo: str = "", issue: str = ""):
        self.root = Path(root)
        self.repo = repo
        self.issue = issue
        (self.root / "channels").mkdir(parents=True, exist_ok=True)

    def send(self, title: str, body: str) -> bool:
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "channel": self.name, "repo": self.repo,
               "issue": self.issue, "title": title, "body": body}
        p = self.root / "channels" / "github-comments.jsonl"
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        return True


class FeishuWebhook:
    name = "feishu"

    def __init__(self, url: str):
        self.url = url

    def send(self, title: str, body: str) -> bool:
        try:
            _post(self.url, feishu_payload(title, body))
            return True
        except Exception:                       # noqa: BLE001 — ok/fail 二值
            return False


class DingTalkWebhook:
    name = "dingtalk"

    def __init__(self, url: str, secret: str = ""):
        self.url = url
        self.secret = secret

    def send(self, title: str, body: str) -> bool:
        try:
            url = (dingtalk_url(self.url, self.secret, int(time.time()))
                   if self.secret else self.url)
            _post(url, dingtalk_payload(title, body))
            return True
        except Exception:                       # noqa: BLE001
            return False


class TelegramBot:
    name = "telegram"

    def __init__(self, token: str, chat_id: str):
        self.token = token
        self.chat_id = chat_id

    def send(self, title: str, body: str) -> bool:
        try:
            _post(telegram_url(self.token),
                  telegram_payload(self.chat_id, title, body))
            return True
        except Exception:                       # noqa: BLE001
            return False


class DiscordWebhook:
    name = "discord"

    def __init__(self, url: str):
        self.url = url

    def send(self, title: str, body: str) -> bool:
        try:
            _post(self.url, discord_payload(title, body))
            return True
        except Exception:                       # noqa: BLE001
            return False


class SlackWebhook:
    name = "slack"

    def __init__(self, url: str):
        self.url = url

    def send(self, title: str, body: str) -> bool:
        try:
            _post(self.url, slack_payload(title, body))
            return True
        except Exception:                       # noqa: BLE001
            return False


# --------------------------------------------------------------- config
def channel_names(root: Path, *, env: "dict | None" = None) -> "list[str]":
    """The configured channel list: <root>/channels.json
    {"channels": [...]} → env QSA_CHANNELS (comma list) → default
    ["local"] (缺省仅 LocalJSONL，绝不外发). Validation of NAMES
    happens in notify() (hard error at enqueue)."""
    env = os.environ if env is None else env
    cfg = Path(root) / CHANNELS_FILENAME
    if cfg.exists():
        try:
            obj = json.loads(cfg.read_text(encoding="utf-8"))
            names = obj.get("channels")
            if isinstance(names, list) and names:
                return [str(n) for n in names]
        except (OSError, json.JSONDecodeError):
            pass
    raw = str(env.get(CHANNELS_ENV, "")).strip()
    if raw:
        return [n.strip() for n in raw.split(",") if n.strip()]
    return ["local"]


def make_channel(root: Path, name: str, *,
                 env: "dict | None" = None):
    """Build one adapter by name; None when an EXTERNAL channel is
    named but not configured (no URL/token in env) — the pump treats
    that as a permanent config error (gone), never a retry."""
    env = os.environ if env is None else env
    if name == "local":
        return LocalJSONLChannel(root)
    if name == "github":
        return GitHubCommentChannel(
            root, repo=str(env.get("QSA_CHANNEL_GITHUB_REPO", "")),
            issue=str(env.get("QSA_CHANNEL_GITHUB_ISSUE", "")))
    if name == "feishu":
        url = env.get("QSA_CHANNEL_FEISHU_URL", "")
        return FeishuWebhook(url) if url else None
    if name == "dingtalk":
        url = env.get("QSA_CHANNEL_DINGTALK_URL", "")
        if not url:
            return None
        return DingTalkWebhook(url,
                               secret=str(env.get(
                                   "QSA_CHANNEL_DINGTALK_SECRET", "")))
    if name == "telegram":
        token = env.get("QSA_CHANNEL_TELEGRAM_TOKEN", "")
        chat = env.get("QSA_CHANNEL_TELEGRAM_CHAT_ID", "")
        if not (token and chat):
            return None
        return TelegramBot(token, chat)
    if name == "discord":
        url = env.get("QSA_CHANNEL_DISCORD_URL", "")
        return DiscordWebhook(url) if url else None
    if name == "slack":
        url = env.get("QSA_CHANNEL_SLACK_URL", "")
        return SlackWebhook(url) if url else None
    return None


def _audit(root: Path, row: dict) -> None:
    """One audit line for anything that did NOT become a push
    (suppressed by the hour cap, unknown/unconfigured channel at
    pump). Facts are recorded, never dropped silently."""
    d = Path(root) / "channels"
    d.mkdir(parents=True, exist_ok=True)
    row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), **row}
    with (d / AUDIT_FILENAME).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True)
                 + "\n")


def build_message(kind: str, payload: dict) -> "tuple[str, str]":
    """kind+payload → (title, body) — the ≤3-line message shapes,
    pure function, deterministic bytes."""
    if kind == "order_done":
        oos = payload.get("oos_ic")
        oos_s = format(oos, ".4g") if isinstance(oos, (int, float)) else "—"
        n = payload.get("n_verified")
        n_s = str(n) if n is not None else "—"
        title = f"研究单完成 {payload.get('order_id', '-')}"
        body = (f"结论：{payload.get('verdict', '-')}（oos_ic={oos_s}）"
                f"· 存活候选 {n_s}\n"
                f"简报：{payload.get('brief') or '-'}")
    elif kind == "fork_pending":
        opts = payload.get("options") or []
        default = payload.get("default", "")
        lines = [f"{i + 1}. {o.get('label', '-')}"
                 + ("（默认）" if o.get("label") == default else "")
                 for i, o in enumerate(opts)]
        title = f"拍板待选 {payload.get('fork_id', '-')}"
        body = (f"{payload.get('question', '')}\n" + "\n".join(lines)
                + "\n回复序号或运行 qsa 说明")
    elif kind == "watchdog_severe":
        k = payload.get("kind", "-")
        title = (f"看门狗阻断 "
                 f"{payload.get('order_id') or payload.get('task', '-')}")
        body = f"{k}：{SEVERE_HINT.get(k, '严重事件，已阻断，请人工核查')}"
    else:
        title = f"{kind} {payload.get('order_id', '')}".strip()
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return title, body


def notify(store, root: Path, kind: str, dedupe_key: str, payload: dict,
           *, clock: "Callable[[], float] | None" = None,
           env: "dict | None" = None) -> "list[str]":
    """THE enqueue mouth (§3.2): one call → one outbox row per
    CONFIGURED channel (INSERT OR IGNORE idempotency; the message_id
    hashes [channel, kind, dedupe_key]). The two capped moments get
    the hour bucket folded into the dedupe_key — the store's own
    dedup IS the anti-spam cap. An unknown channel NAME raises
    ValueError here, at enqueue time (error moved forward)."""
    root = Path(root)
    now = (clock or time.time)()
    names = channel_names(root, env=env)
    for n in names:
        if n not in REGISTRY:
            raise ValueError(
                f"unknown channel name {n!r} (one of {REGISTRY}) — "
                f"配置错误在入队时硬错，不在 pump 里烧退避")
    mids = []
    key = dedupe_key
    if kind in CAPPED_KINDS:
        key = f"{dedupe_key}:{int(now // 3600)}"
    for name in names:
        # pre-check BEFORE enqueue: INSERT OR IGNORE dedups the write,
        # so the only way to know "replay" is to look first.
        existed = store.outbox_status(
            store.outbox_message_id(name, kind, key)) is not None
        mid = store.enqueue_outbox(name, kind, key, payload)
        if existed:
            # idempotent replay WITHIN this hour bucket: silently
            # deduped by the store, but the fact is audited (不丢事实，
            # 只不推送)
            _audit(root, {"event": "suppressed", "channel": name,
                          "kind": kind, "dedupe_key": key,
                          "message_id": mid})
        mids.append(mid)
    return mids


def dispatch_severe(notifier: Callable, incidents: list) -> int:
    """The layer1 seam's filter (§3.3 moment ③): fire the notifier for
    every incident whose attribution is in SEVERE_KINDS — nothing else
    enqueues. Returns the number fired. ``incidents`` are the rule
    rows as emitted by watchdog.layer1_tick."""
    fired = 0
    for row in incidents or []:
        attribution = str(row.get("attribution") or "")
        if attribution not in SEVERE_KINDS:
            continue
        oid = str(row.get("order_id") or row.get("task") or "-")
        notifier(kind="watchdog_severe", order_id=oid,
                 payload={"kind": attribution, "order_id": oid,
                          "detail": row.get("detail", "")})
        fired += 1
    return fired


def make_notifier(store, root: Path, *,
                  clock: "Callable[[], float] | None" = None,
                  env: "dict | None" = None):
    """The worker seam default (§1.2): a callable(kind, order_id,
    payload) that funnels into notify()."""
    def _notify(kind: str, order_id: str, payload: dict) -> None:
        notify(store, root, kind, str(order_id),
               {"order_id": order_id, **(payload or {})}, clock=clock,
               env=env)
    return _notify


def pump_once(store, root: Path, *,
              clock: "Callable[[], float] | None" = None,
              env: "dict | None" = None) -> dict:
    """One due-sweep pass (§3.2): due rows → adapter send →
    record_outbox_result. Unknown channel names AND named-but-
    unconfigured externals are permanent config errors — marked gone
    immediately (never burning the 8-attempt ladder), audited."""
    root = Path(root)
    env = os.environ if env is None else env
    delivered = gone = failed = 0
    for row in store.due_outbox(clock() if clock else None):
        ch = make_channel(root, row["channel"], env=env)
        if ch is None:
            store.mark_outbox_gone(row["message_id"])
            _audit(root, {"event": "gone-unconfigured",
                          "channel": row["channel"], "kind": row["kind"],
                          "message_id": row["message_id"]})
            gone += 1
            continue
        try:
            payload = json.loads(row["payload_json"])
        except json.JSONDecodeError:
            payload = {}
        title, body = build_message(row["kind"],
                                    payload if isinstance(payload, dict)
                                    else {})
        ok = ch.send(title, body)
        store.record_outbox_result(row["message_id"], ok)
        delivered += 1 if ok else 0
        failed += 0 if ok else 1
    return {"delivered": delivered, "failed": failed, "gone": gone}


def pump_loop(root: Path, *, interval: float = 5.0,
              clock: "Callable[[], float] | None" = None,
              env: "dict | None" = None) -> None:
    """The daemon opt-in service / standalone pump: due → deliver,
    forever (Ctrl-C stops). Store handle lives for the loop."""
    from .store import Store
    root = Path(root)
    store = Store(root / "qsa.db")
    try:
        while True:
            pump_once(store, root, clock=clock, env=env)
            time.sleep(interval)
    except KeyboardInterrupt:
        pass
    finally:
        store.close()


def main(argv: "list[str] | None" = None) -> int:
    """`python -m qsa.channels --pump --root work [--interval 5]` —
    the standalone pump (§3.2); daemon opt-in wires the same
    pump_once into its tick."""
    import argparse
    import sys
    ap = argparse.ArgumentParser(
        prog="python -m qsa.channels",
        description="inbound trio (legacy) + outbound pump (Phase 3)")
    ap.add_argument("--pump", action="store_true")
    ap.add_argument("--root", default="work")
    ap.add_argument("--interval", type=float, default=5.0)
    ap.add_argument("--once", action="store_true",
                    help="one pump sweep and exit")
    a = ap.parse_args(argv)
    if not a.pump:
        ap.print_help()
        return 2
    if a.once:
        from .store import Store
        store = Store(Path(a.root) / "qsa.db")
        try:
            res = pump_once(store, Path(a.root))
        finally:
            store.close()
        print(f"[channels] pump: {res['delivered']} delivered, "
              f"{res['failed']} failed, {res['gone']} gone")
        return 0
    pump_loop(Path(a.root), interval=a.interval)
    return 0


if __name__ == "__main__":                       # pragma: no cover
    raise SystemExit(main())

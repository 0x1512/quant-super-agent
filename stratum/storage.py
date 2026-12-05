"""Git-backed four-zone storage — artifacts/ versions/ events/ snapshot/.

Every mutation appends exactly one hash-chained event to
``events/events.jsonl``, rewrites the derived snapshot
``snapshot/canonical.json`` from a full replay, and lands exactly one
commit. The events file is the single authority; the snapshot is a
derived cache that mutations rewrite (self-healing) — ``verify`` is the
gate that detects drift, because silent repair would hide tampering.

Determinism nails (the whole point of this module — the same event
history must yield the same ``git rev-parse HEAD`` and byte-identical
read faces on every machine):

1. **committer identity is a fixed service constant** — never the
   machine's ``git config user.*``; the author is the ``--actor`` (part
   of the event history) with a fixed service domain;
2. **every git subprocess runs under a scrubbed contract** — global and
   system config disabled, hooks disabled, gpg signing off, autocrlf
   off, explicit branch at init, ``TZ=UTC``;
3. **commit dates derive from the event sequence** — a fixed logical
   epoch plus ``seq`` seconds, written as UTC offset literals. The
   ``.git`` directory itself makes no byte-level promise (index stat
   data and pack layout are environment details); the invariant is HEAD
   plus the two read faces (``export --canonical`` / ``events``);
4. **rendered dates compare as UTC time values, never as strings** —
   git's strict-ISO renderings of the same UTC instant differ across
   git builds (``Z`` tail on git >= 2.42, ``+00:00`` on older git), so
   every date read back from git is parsed through ``parse_git_iso``
   (tail-normalized, converted to UTC) before the contract compares it;
5. **the write side is explicit about identity and dates** — the
   committer is a fixed service constant passed via ``-c user.*``,
   the author via ``--author``, both commit dates via
   ``GIT_AUTHOR_DATE``/``GIT_COMMITTER_DATE``, and every git
   subprocess runs with ambient ``GIT_*`` identity/date/location
   variables scrubbed (environment variables outrank config files, so
   an inherited ``GIT_COMMITTER_NAME`` would otherwise hijack the
   contract).

``.locks/`` holds the single-writer lock. It is excluded from the
worktree via ``.git/info/exclude`` so the cleanliness checks see a
pristine tree; it is not one of the four zones and never enters the
ledger.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .evidence import EvidenceError, check_and_stage, recheck
from .machine import (GENESIS_HASH, MachineError, StateMachine,
                      canonical_json, entry_hash, parse_git_iso,
                      seq_to_datetime, seq_to_git_date, sha256_bytes,
                      sha256_file)

ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
EVENTS_RELPATH = "events/events.jsonl"
SNAPSHOT_RELPATH = "snapshot/canonical.json"
ZONES = ("artifacts", "versions", "events", "snapshot")
COMMON_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_TERMINAL_PROMPT": "0",
    "TZ": "UTC",
}
# Ambient git env vars that must never reach a registry subprocess: the
# identity/date variables outrank config files and our explicit ``-c``
# settings (git reads GIT_COMMITTER_NAME before user.name), and the
# location variables would redirect the repository itself — inheriting
# any of them would make HEAD depend on the caller's shell.
SCRUBBED_GIT_KEYS = (
    "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL",
    "GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE",
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
)


class StorageError(Exception):
    """Mechanism refusals from the storage layer (exit code 2)."""


class GitUnavailable(StorageError):
    """Environment failure: git missing or too old (exit code 1)."""


class Registry:
    """One git-backed registry root holding every team's keyspaces."""

    def __init__(self, root: Path, machine: StateMachine, deployment: dict):
        self.root = Path(root)
        self.machine = machine
        self.deployment = deployment
        self._require_git()
        self._init_tree()
        self.events = self._load_events()
        self.snapshot = self.machine.replay(self.events)

    # -- bootstrap -----------------------------------------------------------

    def _require_git(self) -> None:
        major, minor = self.deployment["git_min_version"]
        try:
            proc = subprocess.run(
                ["git", "--version"], capture_output=True, text=True,
                encoding="utf-8", env={**os.environ, **COMMON_ENV})
        except FileNotFoundError:
            raise GitUnavailable(
                "git is not on PATH — the registry is git-backed; fix: "
                "install git and retry")
        if proc.returncode != 0:
            raise GitUnavailable(
                f"git --version failed ({proc.stderr.strip()}) — the "
                "registry needs a working git; fix: repair the git install")
        m = re.search(r"git version (\d+)\.(\d+)", proc.stdout)
        if not m or (int(m.group(1)), int(m.group(2))) < (major, minor):
            found = f"{m.group(1)}.{m.group(2)}" if m else proc.stdout.strip()
            raise GitUnavailable(
                f"git >= {major}.{minor} is required (found {found}) — "
                "`git init -b <branch>` needs it; fix: upgrade git")

    def _init_tree(self) -> None:
        for zone in ZONES:
            (self.root / zone).mkdir(parents=True, exist_ok=True)
        (self.root / ".locks").mkdir(exist_ok=True)
        if not (self.root / ".git").exists():
            self._git("init", "-b", self.deployment["branch"])
        exclude = self.root / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        text = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
        if ".locks/" not in text:
            exclude.write_text(text + ".locks/\n", encoding="utf-8")

    # -- git plumbing ----------------------------------------------------------

    def _git(self, *args: str, dates_for_seq: int | None = None) -> str:
        env = {k: v for k, v in os.environ.items()
               if k not in SCRUBBED_GIT_KEYS}
        env.update(COMMON_ENV)
        if dates_for_seq is not None:
            # explicit on every commit: both dates derive from the event
            # sequence, never from the clock or an inherited environment
            stamp = seq_to_git_date(dates_for_seq)
            env["GIT_AUTHOR_DATE"] = stamp
            env["GIT_COMMITTER_DATE"] = stamp
        full = ["git",
                "-c", "commit.gpgsign=false",
                "-c", "core.hooksPath=" + os.devnull,
                "-c", "core.autocrlf=false",
                "-c", f"user.name={self.deployment['committer_name']}",
                "-c", f"user.email={self.deployment['committer_email']}"]
        proc = subprocess.run(full + list(args), cwd=self.root, env=env,
                              capture_output=True, text=True, encoding="utf-8")
        if proc.returncode != 0:
            raise StorageError(
                f"git {' '.join(args[:2])} failed: {proc.stderr.strip()} — "
                "the registry worktree may be in an unexpected state; fix: "
                "run 'stratum verify' and repair the reported check")
        return proc.stdout

    # -- events / snapshot ------------------------------------------------------

    def _load_events(self) -> list[dict]:
        path = self.root / EVENTS_RELPATH
        if not path.is_file():
            return []
        events: list[dict] = []
        for lineno, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                events.append(json.loads(line))
            except ValueError as exc:
                raise StorageError(
                    f"{EVENTS_RELPATH} line {lineno} is not valid JSON "
                    f"({exc}) — the event stream is corrupt; fix: restore "
                    "the original file") from exc
        return events

    # -- mutations ------------------------------------------------------------

    @contextmanager
    def _lock(self) -> Iterator[None]:
        lock = self.root / ".locks" / "write"
        try:
            lock.mkdir()
        except FileExistsError:
            raise StorageError(
                "registry is locked (.locks/write exists) — another stratum "
                "writer may be running; fix: if no writer is active, remove "
                ".locks/write and retry")
        try:
            yield
        finally:
            lock.rmdir()

    def _precheck_write(self) -> None:
        dirty = self._git("status", "--porcelain").strip()
        if dirty:
            raise StorageError(
                f"registry worktree is dirty before the write (first entry "
                f"{dirty.splitlines()[0]!r}) — hand edits would be committed "
                "as if they were ledger events; fix: run 'stratum verify' "
                "and repair the reported drift first")

    def mutate(self, edge: str, *, strategy_id: str, team: str, actor: str,
               note: str | None = None, evidence: dict | None = None,
               content_bytes: bytes | None = None,
               content_note: str | None = None) -> dict:
        """Apply one whitelist edge as exactly one event + one commit."""
        _check_slug("strategy_id", strategy_id)
        _check_slug("team", team)
        _check_slug("actor", actor)
        with self._lock():
            self._precheck_write()
            st = self.snapshot["strategies"].get(strategy_id)
            seq = len(self.events) + 1
            payload: dict[str, Any] = {}

            if edge in self.machine.content_edges:
                if st is None:
                    raise _not_found(strategy_id, team)
                self.machine.check_content(edge, st["state"])
                self.machine.check_requires(edge, note=content_note,
                                            evidence=None)
                payload = self._write_version_blob(
                    strategy_id, st, content_bytes, content_note)
            else:
                if st is not None and self.machine.is_unique_id_edge(edge):
                    raise StorageError(
                        f"strategy id '{strategy_id}' already exists (state "
                        f"{st['state']!r}) — ids are never reused, not even "
                        "after archiving; fix: register under a fresh id")
                if st is not None and st["team"] != team:
                    # foreign keyspaces are invisible, not forbidden
                    raise _not_found(strategy_id, team)
                origin = st["pre_quarantine_state"] if st is not None else None
                self.machine.check(edge, st["state"] if st is not None else None,
                                   origin=origin)
                self.machine.check_requires(edge, note=note, evidence=evidence)
                if note is not None:
                    payload["note"] = note
                if evidence is not None:
                    check_and_stage(evidence, self.root / "artifacts")
                    payload["evidence"] = evidence

            event = self._event(edge, seq, team, actor, strategy_id, payload)
            self.events.append(event)
            self._append_event(event)
            self._rewrite_snapshot()
            self._commit(event)
            return {"type": edge, "strategy_id": strategy_id, "team": team,
                    "seq": seq,
                    "state": self.snapshot["strategies"][strategy_id]["state"]}

    def _event(self, etype: str, seq: int, team: str, actor: str,
               strategy_id: str, payload: dict) -> dict:
        event = {"seq": seq, "type": etype, "team": team, "actor": actor,
                 "strategy_id": strategy_id, "payload": payload,
                 "prev_hash": self._last_hash()}
        event["entry_hash"] = entry_hash(event)
        return event

    def _last_hash(self) -> str:
        return self.events[-1]["entry_hash"] if self.events else GENESIS_HASH

    def _append_event(self, event: dict) -> None:
        path = self.root / EVENTS_RELPATH
        with path.open("a", encoding="utf-8") as fh:
            fh.write(canonical_json(event).decode("utf-8") + "\n")

    def _rewrite_snapshot(self) -> None:
        snapshot = self.machine.replay(self.events)
        (self.root / SNAPSHOT_RELPATH).write_bytes(
            canonical_json(snapshot) + b"\n")
        self.snapshot = snapshot

    def _write_version_blob(self, strategy_id: str, st: dict,
                            content_bytes: bytes | None,
                            note: str | None) -> dict:
        if content_bytes is None:
            raise StorageError(
                "edge 'new_version' needs content — pass --content <file>; "
                "a version is a content deposit, not a label")
        if not content_bytes:
            raise StorageError(
                "version content is empty — an empty deposit would pin "
                "nothing; fix: pass --content <file> with the strategy "
                "definition")
        csha = sha256_bytes(content_bytes)
        if st["versions"] and st["versions"][-1]["content_sha256"] == csha:
            prev = st["versions"][-1]["version"]
            raise StorageError(
                f"content is byte-identical to {prev} — versions are "
                "content deposits and re-depositing the same bytes would "
                "fake progress; fix: change the strategy content, or keep "
                f"citing {prev}")
        version = f"v{len(st['versions']) + 1:03d}"
        vdir = self.root / "versions" / strategy_id / version
        vdir.mkdir(parents=True, exist_ok=False)
        (vdir / "blob").write_bytes(content_bytes)
        return {"version": version, "content_sha256": csha,
                "content_path": f"versions/{strategy_id}/{version}/blob",
                "note": note or "",
                "parent_version":
                    st["versions"][-1]["version"] if st["versions"] else None}

    def _commit(self, event: dict) -> None:
        seq = event["seq"]
        actor = event["actor"]
        author = f"{actor} <{actor}@{self.deployment['author_email_domain']}>"
        message = f"stratum: {event['type']} {event['strategy_id']} (seq {seq})"
        self._git("add", "-A")
        self._git("commit", "--no-gpg-sign", f"--author={author}",
                  "-m", message, dates_for_seq=seq)

    # -- read faces -------------------------------------------------------------

    def team_snapshot(self, team: str) -> dict:
        subset = {sid: st for sid, st in self.snapshot["strategies"].items()
                  if st["team"] == team}
        return {"format": self.snapshot["format"], "team": team,
                "strategies": subset}

    def team_events(self, team: str) -> list[dict]:
        return [ev for ev in self.events if ev["team"] == team]

    def show(self, strategy_id: str, team: str,
             with_history: bool = False) -> dict:
        """One team-scoped strategy (never a foreign keyspaces's asset)."""
        st = self.snapshot["strategies"].get(strategy_id)
        if st is None or st["team"] != team:
            raise StorageError(
                f"strategy '{strategy_id}' not found in team '{team}' — team "
                "keyspaces are isolated and foreign assets are invisible; "
                "fix: check --team, or list the team with 'stratum list "
                "--team <team>'")
        out = {k: v for k, v in st.items()}
        if with_history:
            out["history"] = [ev for ev in self.events
                              if ev["strategy_id"] == strategy_id]
        return out

    def list(self, team: str) -> dict:
        rows = [
            {"strategy_id": sid, "state": st["state"],
             "versions": len(st["versions"])}
            for sid, st in sorted(self.snapshot["strategies"].items())
            if st["team"] == team]
        return {"team": team, "count": len(rows), "strategies": rows}


    # -- verify -------------------------------------------------------------------

    def verify(self) -> list[str]:
        """Full-repo self-check. Returns the list of passed check names;
        raises StorageError with a locating detail on the first failure."""
        try:
            self._check_zones()
            self.machine.replay(self._reload_events_for_verify())
            self._check_replay_and_snapshot()
        except MachineError as exc:
            raise StorageError(str(exc)) from None
        self._check_version_blobs()
        self._check_evidence()
        self._check_git_history()
        self._check_git_clean()
        return ["zones", "event_chain", "replay_snapshot", "version_blobs",
                "evidence", "git_history", "git_clean"]

    def _reload_events_for_verify(self) -> list[dict]:
        """Verify must judge the FILE, not the in-memory cache — a registry
        mutated by another process (or hand-edited) differs on disk."""
        self.events = self._load_events()
        self.snapshot = self.machine.replay(self.events)
        return self.events

    def _check_zones(self) -> None:
        missing = [z for z in ZONES if not (self.root / z).is_dir()]
        has_events = (self.root / EVENTS_RELPATH).is_file()
        has_snapshot = (self.root / SNAPSHOT_RELPATH).is_file()
        if has_events != has_snapshot:
            # a skeleton registry (no ledger yet) is fine; half a ledger is not
            missing.append("events/snapshot pair is half-written")
        if missing:
            raise StorageError(
                f"four-zone structure broken: missing {', '.join(missing)} — "
                "a registry is artifacts/ + versions/ + events/ + snapshot/; "
                "fix: restore the missing zone(s) or rebuild the registry by "
                "replaying the events you still have")

    def _check_replay_and_snapshot(self) -> None:
        snapshot_path = self.root / SNAPSHOT_RELPATH
        if not (self.root / EVENTS_RELPATH).is_file() and \
                not snapshot_path.is_file():
            return  # skeleton registry: nothing to reconcile yet
        expected = canonical_json(self.machine.replay(self.events)) + b"\n"
        actual = snapshot_path.read_bytes()
        if expected != actual:
            raise StorageError(
                "snapshot drift: " + _byte_diff(expected, actual) +
                " — snapshot/canonical.json is derived data and must equal "
                "a fresh replay of the events; fix: investigate who edited "
                "it, then restore the file (any stratum mutation rewrites "
                "it from the events)")

    def _check_version_blobs(self) -> None:
        for sid, st in self.snapshot["strategies"].items():
            for ver in st["versions"]:
                blob = self.root / ver["content_path"]
                if not blob.is_file():
                    raise StorageError(
                        f"version blob '{ver['content_path']}' is missing — "
                        "the versions zone lost a deposit; fix: restore the "
                        "file or rebuild the registry")
                actual = sha256_file(blob)
                if actual != ver["content_sha256"]:
                    raise StorageError(
                        f"version blob '{ver['content_path']}' was edited in "
                        f"place (ledger {ver['content_sha256']}, file "
                        f"{actual}) — deposited versions are immutable; "
                        "fix: never rewrite a version; record the correction "
                        "as a new version with 'stratum new-version'")

    def _check_evidence(self) -> None:
        for st in self.snapshot["strategies"].values():
            for ev in st["evidence"]:
                try:
                    recheck(ev, self.root / "artifacts")
                except EvidenceError as exc:
                    raise StorageError(
                        f"evidence check failed for strategy "
                        f"'{st['strategy_id']}' (seq {ev['seq']}): {exc}") from None

    def _check_git_history(self) -> None:
        try:
            count = int(self._git("rev-list", "--count", "HEAD").strip())
        except StorageError:
            count = 0
        if count != len(self.events):
            raise StorageError(
                f"commit count {count} != event count {len(self.events)} — "
                "exactly one commit per event is the invariant; fix: "
                "rebuild the registry by replaying the events into a fresh "
                "root (the replay must reproduce HEAD byte-for-byte)")
        if not self.events:
            return
        raw = self._git("log", "--reverse",
                        "--format=%an%x00%ae%x00%cn%x00%ce%x00%aI%x00%cI%x00%s")
        rows = [r.split("\x00") for r in raw.strip().splitlines()]
        if len(rows) != len(self.events):
            raise StorageError(
                f"git log returned {len(rows)} identity rows for "
                f"{len(self.events)} events — exactly one commit per event "
                "is the invariant; fix: rebuild the registry by replaying "
                "the events into a fresh root")
        for i, (ev, row) in enumerate(zip(self.events, rows), start=1):
            actor = ev["actor"]
            want = [actor, f"{actor}@{self.deployment['author_email_domain']}",
                    self.deployment["committer_name"],
                    self.deployment["committer_email"],
                    seq_to_datetime(i), seq_to_datetime(i),
                    f"stratum: {ev['type']} {ev['strategy_id']} (seq {i})"]
            if self._normalized_row(row, i) != want:
                raise StorageError(
                    f"commit #{i} diverges from the deterministic contract "
                    f"(found {row!r}) — committer identity, dates and the "
                    "message derive from the event, never from the machine "
                    "(dates compare as UTC time values: the 'Z' and '+00:00' "
                    "renderings of the same instant are both accepted); "
                    "fix: rebuild the registry (a diverging HEAD breaks the "
                    "cross-machine reproducibility promise)")

    @staticmethod
    def _normalized_row(row: list[str], i: int) -> list:
        """Identity/message cells verbatim, date cells as canonical UTC
        values — a git-version-dependent rendering must not flip the
        contract verdict (Z vs +00:00 denote the same instant)."""
        if len(row) != 7:
            raise StorageError(
                f"commit #{i} log row has {len(row)} fields (expected 7) — "
                "the git history face is corrupt; fix: rebuild the registry "
                "by replaying the events into a fresh root")
        try:
            return [row[0], row[1], row[2], row[3],
                    parse_git_iso(row[4]), parse_git_iso(row[5]), row[6]]
        except ValueError as exc:
            raise StorageError(
                f"commit #{i} carries an unparsable date rendering "
                f"(found {row[4:6]!r}: {exc}) — the git history face must "
                "hold ISO-8601 stamps; fix: rebuild the registry") from None

    def _check_git_clean(self) -> None:
        dirty = self._git("status", "--porcelain").strip()
        if dirty:
            raise StorageError(
                f"worktree not clean: {dirty.splitlines()[:3]} — every write "
                "must land as exactly one ledger commit; fix: repair the "
                "unexpected files (never hand-commit inside the registry; "
                ".locks/ is excluded via .git/info/exclude)")


def _not_found(strategy_id: str, team: str) -> StorageError:
    return StorageError(
        f"strategy '{strategy_id}' not found in team '{team}' — team "
        "keyspaces are isolated and foreign assets are invisible; fix: "
        "check --team, or list the team with 'stratum list --team <team>'")


def _check_slug(what: str, value: str) -> None:
    if not ID_RE.match(value):
        raise StorageError(
            f"{what} {value!r} must match ^[a-z][a-z0-9_-]{{0,63}}$ — slugs "
            "become directory names and git identities; fix: use a lowercase "
            "slug like 'alpha' or 'mom-core-001'")


def _byte_diff(expected: bytes, actual: bytes) -> str:
    n = min(len(expected), len(actual))
    offset = next((i for i in range(n) if expected[i] != actual[i]), n)
    lo = max(0, offset - 16)
    return (f"first difference at byte {offset} "
            f"(expected {expected[lo:offset + 16]!r}, "
            f"found {actual[lo:offset + 16]!r}; "
            f"len {len(expected)} vs {len(actual)})")

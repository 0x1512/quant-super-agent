"""Research report layering — v1.4 ⑨.

The v1.3 report was one flat leaderboard. The showcase promised a
LAYERED read instead — a reader should get the answer in the first
screen and the receipts in the appendix:

* 档案条 (archive strip): one glance — run id, window, universe,
  basis, candidates, winners, elapsed, workers. The run as a file card.
* 前 3 四行卡 (top-3 four-line cards): each winner in exactly four
  lines — 是什么 / 多强 / 凭什么信 / 下一步. If it doesn't fit in
  four lines it isn't understood well enough to report.
* 正文 leaderboard (top 20) then appendices: full factor library
  manifest, sandbox-forge log, honesty statement.

Pure functions of run data; golden-testable byte-for-byte.

Phase 3 §4 (dim 7) adds the PER-ORDER single-page brief:
:func:`render_brief_html` turns one fully-structured brief dict into
a self-contained dark HTML page (zero JS, zero CDN, zero external
references — the file is complete with scripting off), and
:func:`collect_brief` gathers that dict from the structured faces
only (orders chain, store summary, worktree results.tsv, usage sums).
The renderer never touches the filesystem; the collector never
formats prose.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

from . import showcase

THRESH_NOTE = "residual oos IC"


def archive_strip(meta: dict[str, Any]) -> str:
    """One-line-per-fact archive strip for the run."""
    return " | ".join([
        f"run {meta['run']}",
        f"窗口 {meta['dates'][0]}..{meta['dates'][1]} ×{meta['dates'][2]}日",
        f"标的 {meta['universe']}（{meta['n_tickers']} 只）",
        f"残差基 {meta['basis_n']} 因子 @{meta['basis_digest']}",
        f"候选 {meta['n_candidates']}",
        f"过线 {meta['n_winners']}",
        f"{meta['workers']} workers",
        f"{meta['elapsed_s']}s",
    ])


def four_line_card(row: dict[str, Any], rank: int, thresh: float,
                   min_months: int) -> str:
    """The four-line card: 是什么 / 多强 / 凭什么信 / 下一步."""
    src = row.get("source", "?")
    n = row.get("n_months")
    lines = [
        f"### {rank}. {row['id']}",
        f"- **是什么**：{row.get('desc', '?')}"
        + ("（沙盒生成）" if src == "sandbox-forge" else ""),
        f"- **多强**：{THRESH_NOTE} {row['oos_ic']:+.4f}"
        f"（ic_mean {row['ic_mean']:+.4f}，icir {row['icir']:+.2f}）",
        f"- **凭什么信**：{n} 个月样本 ≥ {min_months}、门槛 "
        f"{THRESH_NOTE} > {thresh} 预注册、对残差基正交后评估"
        + (f"，code@{row['code_fp']}" if row.get("code_fp") else ""),
        "- **下一步**：v1.0 全程（预注册→沙盒引擎→独立复算→判定）"
        "——快车道资格 ≠ 对外主张。",
    ]
    return "\n".join(lines)


def render_layered(meta: dict[str, Any], winners: list[dict[str, Any]],
                   board_md: str, thresh: float, min_months: int,
                   library_md: str = "", forge_md: str = "",
                   tree_md: str = "") -> str:
    """Full layered report: strip -> cards -> board -> appendices."""
    parts = [
        "# 进攻报告（分层版）",
        "",
        f"> 档案条：{archive_strip(meta)}",
        "",
    ]
    if tree_md:
        parts += [tree_md, ""]
    if winners:
        parts += ["## 前 3 名四行卡", ""]
        for i, row in enumerate(winners[:3], 1):
            parts += [four_line_card(row, i, thresh, min_months), ""]
    else:
        parts += ["## 前 3 名四行卡", "",
                  "- 本轮无过线候选——诚实零也是结果（门槛与样本下界"
                  "均预注册，未因结果调松）。", ""]
    parts += [board_md]
    if library_md:
        parts += ["", "## 附录 A · 因子库清单", "", library_md]
    if forge_md:
        parts += ["", "## 附录 B · 沙盒生成闭环", "", forge_md]
    parts += [
        "",
        "## 诚实声明",
        "",
        "- 快车道只授予资格：settle ≠ 认证；对外主张唯一路径仍是 "
        "v1.0 门禁。",
        "- 残差目标抑制克隆，不校正多重检验；正式主张计入 deflation "
        "计数。",
        "- 沙盒生成候选一律带 `source: sandbox-forge` 与代码指纹，"
        "与引用库候选同尺同门槛。",
    ]
    return "\n".join(parts) + "\n"


# ------------------------------------------------------------------ brief
# Phase 3 §4 (dim 7): the per-order single-page HTML brief. Two
# functions, one contract:
#
#   collect_brief(root, order_id)  — gather a FULLY STRUCTURED dict from
#   the structured faces only (orders chain, store fenced summary,
#   worktree results.tsv rows, usage sums). Missing data is recorded as
#   None/[] — never invented (matrix #20).
#
#   render_brief_html(brief)       — that dict → one self-contained
#   dark page. ZERO JS, zero CDN, zero external http(s) references
#   (inline SVG only). Both settlement badges render in the SAME
#   layout at the SAME height — VERIFIED green, HONEST NEGATIVE red,
#   neither shrunk (design §4.2). Byte-deterministic given the dict
#   (design §4.4: same bytes pinned by tests).

BRIEF_CSS = """
:root{--bg:#0B0E14;--panel:#141923;--panel-2:#10151D;
--up:#34C186;--down:#D0695A;--gold:#E0B04B;
--ink-1:#DCE3EC;--ink-2:#8B98A9;--ink-3:#7C8A9B;
--line:rgba(255,255,255,.06);
--mono:ui-monospace,'JetBrains Mono',Consolas,monospace}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink-1);
font:14px/1.7 -apple-system,'Segoe UI','PingFang SC',sans-serif;
font-feature-settings:'tnum' 1}
main{max-width:920px;margin:0 auto;padding:24px}
h1{font-size:22px;margin:0 0 4px}
.sub{color:var(--ink-2);font-size:12px}
.card{background:var(--panel);border:1px solid var(--line);
border-radius:8px;padding:14px 16px;margin:14px 0}
.badge{display:inline-block;padding:2px 12px;border-radius:4px;
font-weight:700;font-size:15px;letter-spacing:1px}
.badge.verified{color:var(--bg);background:var(--up)}
.badge.negative{color:var(--bg);background:var(--down)}
.fourq{display:flex;flex-wrap:wrap;gap:10px;margin-top:12px}
.fourq div{flex:1 1 180px;background:var(--panel-2);
border:1px solid var(--line);border-radius:6px;padding:8px 12px}
.fourq b{display:block;color:var(--ink-2);font-size:11px;
font-weight:400;letter-spacing:1px}
.fourq span{font-size:17px;font-weight:600}
code,.mono{font-family:var(--mono);font-size:12px}
table{border-collapse:collapse;width:100%;font-size:12px}
th,td{border-bottom:1px solid var(--line);padding:4px 8px;text-align:left}
th{color:var(--ink-2);font-weight:400}
details{border-top:1px solid var(--line);margin-top:14px;
padding-top:10px}
summary{cursor:pointer;color:var(--ink-2)}
pre{background:var(--panel-2);border:1px solid var(--line);
border-radius:6px;padding:10px;overflow:auto;font-size:12px}
.ev-verified{color:var(--up);font-weight:600}
.ev-negative{color:var(--down);font-weight:600}
"""


def _esc(text: Any) -> str:
    return (str(text).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _fmt_num(x: Any) -> str:
    """4-sig-digit formatting for numbers; '—' for anything absent."""
    if isinstance(x, (int, float)) and not isinstance(x, bool):
        return format(x, ".4g")
    return "—"


def _fmt_s(x: Any) -> str:
    return _esc(x) if x not in (None, "") else "—"


def _verdict_text(verdict: Any) -> str:
    """The verdict → 人话 one-liner, offline and deterministic (§4.2
    四问①). Both terminal faces are stated plainly; a missing verdict
    is a dash, not a guess."""
    v = str(verdict or "").lower()
    if v == "verified":
        return ("通过验证门：存活的过线候选在沙盒重跑与机械复核下"
                "复现了样本外打分。")
    if v in ("honest-negative", "honest_negative", "negative"):
        return ("诚实阴性：本轮没有候选通过验证门——门槛与样本下界"
                "均预注册，未因结果调松；零也是结果。")
    return "—"


def _reproduce_cmd(brief: dict[str, Any]) -> str:
    """The reproduce line — SAME generator as deliver's reproduce.txt
    (deliver.reproduce_lines), never a second hand-written copy."""
    from .deliver import reproduce_lines          # local: no import cycle
    return "\n".join(reproduce_lines(brief.get("root", "work"),
                                     brief.get("order_id", "ORD-"),
                                     resume_of=brief.get("resume_of")))


def render_brief_html(brief: dict[str, Any]) -> str:
    """The brief dict → single self-contained dark page (§4.1).

    Layout (top → bottom): 首屏老板摘要（四问）→ 探索轨迹（inline
    SVG + results.tsv 事件时间线）→ 结算候选表 → <details> 可复现
    资产区（最优因子代码/复现命令/数据指纹/账本摘要）。Zero <script>,
    zero external references; all styling inline (BRIEF_CSS).
    """
    oid = _esc(brief.get("order_id", "ORD-"))
    verdict = str(brief.get("verdict") or "").lower()
    verified = verdict == "verified"
    badge_cls = "verified" if verified else "negative"
    badge_txt = "VERIFIED" if verified else "HONEST NEGATIVE"
    results = brief.get("results") or {}
    budget = brief.get("budget") or {}
    usage = brief.get("usage") or {}
    chain = brief.get("chain") or {}
    best = brief.get("best") or {}

    # ---- 四问 (first screen: conclusion / how fast / why trust / now what)
    n_candidates = brief.get("n_candidates")
    n_survivors = len(brief.get("survivors") or [])
    elapsed = budget.get("elapsed_s")
    elapsed_s = (f"{_fmt_num(elapsed)} s" if elapsed is not None else "—")
    workers = brief.get("worker_id")
    code_fp = best.get("code_hash") or "—"

    parts: list[str] = [
        "<!doctype html><html lang=\"zh\"><head><meta charset=\"utf-8\">",
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">",
        f"<title>研究简报 · {oid}</title>",
        f"<style>{BRIEF_CSS}</style></head><body><main>",
        f"<h1>研究简报 · {oid}</h1>",
        f"<div class=\"sub\">单页自包含交付物 · 非实盘 · "
        f"零 JS（禁用脚本亦完整） · generated_at "
        f"{_esc(brief.get('generated_at', '—'))}</div>",

        # ---- boss summary: the SAME layout both badges, same height ----
        f"<div class=\"card\"><span class=\"badge {badge_cls}\">"
        f"{badge_txt}</span> <b>{oid}</b>",
        f"<p style=\"font-size:17px;margin:10px 0 0\">"
        f"{_esc(_verdict_text(brief.get('verdict')))}</p>",
        "<div class=\"fourq\">",
        "<div><b>① 得到什么</b><span>"
        + _esc(_verdict_text(brief.get("verdict")))[:30]
        + f"（{badge_txt}）</span></div>",
        f"<div><b>② 多快</b><span>{elapsed_s}</span>"
        f"<div class=\"mono\">轮次 {brief.get('round', '—')} · "
        f"worker {_fmt_s(workers)}</div></div>",
        f"<div><b>③ 凭什么信</b><span>候选 {n_candidates if n_candidates is not None else '—'} → 存活 {n_survivors}</span>"
        f"<div class=\"mono\">最优 code@{code_fp} · 指纹 "
        f"{_esc((brief.get('manifest_hash') or '—'))[:16]}</div></div>",
        "<div><b>④ 现在做什么</b><span>复现命令见下方折叠区</span>"
        f"<div class=\"mono\">deliver --verify "
        f"{_esc(brief.get('order_id', 'ORD-'))}</div></div>",
        "</div></div>",
    ]

    # ---- evolution trace: inline SVG + the structured event tail -----
    svg = brief.get("evolution_svg") or "<svg class=\"evo\"></svg>"
    parts += [
        "<div class=\"card\"><h2 style=\"font-size:15px;margin:0 0 8px\">"
        "探索轨迹与进化曲线</h2>",
        svg,
        "<table><tr><th>轮</th><th>槽</th><th>事件</th><th>score</th>"
        "<th>note</th></tr>"]
    events = brief.get("events") or []
    if not events:
        parts.append("<tr><td colspan=\"5\">—</td></tr>")
    for e in events[-30:]:
        ev = str(e.get("event", ""))
        ev_cls = ("ev-verified" if ev == "settled" and "verified=true"
                  in str(e.get("note", ""))
                  else ("ev-negative" if ev in ("settled", "kill")
                        else ""))
        parts.append(
            f"<tr><td>{_esc(e.get('round', '—'))}</td>"
            f"<td>{_esc(e.get('slot', '—'))}</td>"
            f"<td class=\"{ev_cls}\">{_esc(ev)}</td>"
            f"<td>{_esc(_fmt_num(e.get('score')))}</td>"
            f"<td>{_esc((e.get('note') or '')[:60])}</td></tr>")
    parts.append("</table></div>")

    # ---- survivors table (settled candidates, structured) -------------
    parts += ["<div class=\"card\"><h2 style=\"font-size:15px;"
              "margin:0 0 8px\">结算候选</h2>",
              "<table><tr><th>槽</th><th>方向</th><th>lineage</th>"
              "<th>oos_ic</th><th>code</th></tr>"]
    survivors = brief.get("survivors") or []
    if not survivors:
        parts.append("<tr><td colspan=\"5\">本轮无过线候选——诚实阴性"
                     "（同版式，不矮化）</td></tr>")
    for s in survivors:
        parts.append(
            f"<tr><td>{_esc(s.get('slot', '—'))}</td>"
            f"<td>{_esc(s.get('family', '—'))}</td>"
            f"<td>{_esc(s.get('lineage', '—'))}</td>"
            f"<td>{_esc(_fmt_num(s.get('oos_ic')))}</td>"
            f"<td class=\"mono\">{_esc(s.get('code_hash', '—'))}</td></tr>")
    parts.append("</table></div>")

    # ---- fold: reproducible assets ------------------------------------
    code = best.get("code")
    usage_calls = usage.get("calls")
    parts += [
        "<div class=\"card\"><h2 style=\"font-size:15px;margin:0 0 8px\">"
        "可复现资产（折叠区）</h2>",
        "<details><summary>最优因子代码"
        + (f"（code@{code_fp}）" if code else "（本轮无存档代码）")
        + "</summary><pre><code>"
        + (_esc(code) if code else "# 未记录到存档代码（collect 面缺失记 null，不编造）")
        + "</code></pre></details>",
        "<details><summary>复现命令（与 deliver reproduce.txt 同源）"
        "</summary><pre><code>"
        + _esc(_reproduce_cmd(brief)) + "</code></pre></details>",
        "<details><summary>数据指纹与账本摘要</summary>",
        "<table>",
        f"<tr><th>MANIFEST manifest_hash</th><td class=\"mono\">"
        f"{_esc(brief.get('manifest_hash') or '—')}</td></tr>",
        f"<tr><th>orders.jsonl chain head</th><td class=\"mono\">"
        f"{_esc(chain.get('head') or '—')}</td></tr>",
        f"<tr><th>本单事件数</th><td>{chain.get('n_events', '—')}</td></tr>",
        f"<tr><th>usage（worktree/usage.jsonl）</th><td>"
        f"{usage_calls if usage_calls is not None else '—'} 次调用"
        f"（{_esc(', '.join(sorted((usage.get('layers') or {}))) or '无分层记录')}）</td></tr>",
        "</table>",
        "<details><summary>deliver --verify 命令</summary><pre><code>"
        f"python -m qsa.deliver --verify "
        f"deliver/{_esc(brief.get('order_id', 'ORD-'))} "
        f"--root {_esc(brief.get('root', 'work'))}"
        "</code></pre></details>",
        "</details>",
        "</div>",
        "</main></body></html>",
    ]
    return "".join(parts)


# ------------------------------------------------------------- collector
def _note_field(note: str, key: str) -> "str | None":
    """Structured extraction from a ``key=value;key=value`` note cell —
    the same convention as evoloop's ledger notes (read by field name,
    never by substring scan). Local copy: importing the loop's private
    helper would couple the brief to evoloop internals."""
    for part in str(note).split(";"):
        if part.startswith(key + "="):
            return part.split("=", 1)[1]
    return None


def collect_brief(root: "str | Path", order_id: str,
                  *, worktree: "str | Path | None" = None,
                  include_code: bool = True) -> dict[str, Any]:
    """Gather the brief dict from the STRUCTURED faces (§4.1, matrix
    #20). Read-only; every gap is None/[] — never invented:

    * orders.jsonl chain: state/results (the settle event), chain head
      + per-order event count (deliver's face), resume_of;
    * store: the fenced order summary (verdict/round/budget);
    * worktree results.tsv: ALL rows via evoloop.ResultsLedger (the
      evolution face), latest settled code_hash per slot;
    * usage: worktree/work/usage.jsonl via usage.sum_usage;
    * best factor code: recovered from the CodeBank side is impossible
      post-hoc, so the brief carries the ledger's code_hash and the
      checkpoint's slot table — the CODE itself is only present when a
      worktree checkpoint row holds it (None otherwise, honestly).
    """
    from . import evoloop                       # local: reuse, no cycle
    from .orders import OrderBook
    from .store import Store
    from .usage import sum_usage

    root = Path(root)
    brief: dict[str, Any] = {
        "order_id": order_id, "root": str(root),
        "verdict": None, "results": {}, "budget": {},
        "round": None, "worker_id": None, "events": [],
        "survivors": [], "n_candidates": None, "best": {},
        "manifest_hash": None, "usage": {"calls": 0, "layers": {}},
        "chain": {}, "resume_of": None, "evolution_svg": "",
        "generated_at": None,
    }
    book_p = root / "orders.jsonl"
    if book_p.exists():
        book = OrderBook(book_p)
        o = book.orders.get(order_id)
        if o is not None:
            brief["results"] = o.get("results") or {}
            brief["verdict"] = brief["results"].get("verdict")
            brief["resume_of"] = o.get("resume_of")
            events = [ev for ev in book._events
                      if ev.get("order_id") == order_id]
            brief["chain"] = {
                "head": (events[-1].get("chain", "")[:16]
                         if events else None),
                "n_events": len(events)}
            create_ev = next((ev for ev in events
                              if ev.get("type") == "create"), None)
            if create_ev:
                brief["n_candidates"] = (create_ev.get("params") or {}).get(
                    "n_candidates")

    db = root / "qsa.db"
    store = Store(db) if db.exists() else None
    try:
        if store is not None:
            row = store.get_order(order_id)
            if row and row.get("summary_json"):
                try:
                    summ = json.loads(row["summary_json"])
                except json.JSONDecodeError:
                    summ = {}
                brief["round"] = summ.get("round")
                brief["worker_id"] = None          # summary has no actor
                brief["budget"] = summ.get("budget") or {}
            ckpt = store.load_checkpoint(order_id)
            if ckpt:
                try:
                    snap = json.loads(ckpt.get("snapshot_json") or "{}")
                except json.JSONDecodeError:
                    snap = {}
                slots = snap.get("slots") or []
                # checkpoint slot table is the structured face the
                # survivors table falls back to when the settle event
                # carried no per-slot detail
                brief["slots"] = slots
    finally:
        if store is not None:
            store.close()

    wt = Path(worktree) if worktree else (
        root / "worktrees" / order_id)
    tsv = wt / "results.tsv"
    if tsv.exists():
        try:
            rows = evoloop.ResultsLedger(tsv).raw_rows()
        except Exception:
            rows = []
        brief["events"] = rows
        brief["evolution_svg"] = showcase.evolution_svg(rows)
        settled = [r for r in rows if r.get("event") == "settled"]
        survivors = []
        for r in settled:
            note = str(r.get("note", ""))
            verified = "verified=true" in note
            survivors.append({
                "slot": r.get("slot"), "family": _note_field(note, "family"),
                "lineage": None, "oos_ic": r.get("score"),
                "code_hash": r.get("code_hash"), "verified": verified,
                "verdict": _note_field(note, "verdict")})
        brief["survivors"] = survivors
        last_scored = [r for r in rows if r.get("event") == "score"
                       and r.get("code_hash") not in (None, "-", "")]
        brief["best"] = {"code_hash": (settled[-1].get("code_hash")
                                       if settled else
                                       (last_scored[-1].get("code_hash")
                                        if last_scored else None)),
                         "code": None}
    usage_p = wt / "work" / "usage.jsonl"
    if usage_p.exists():
        brief["usage"] = sum_usage(usage_p)
    # worker-reported actor: the results dict carries it at settle time
    brief["worker_id"] = (brief.get("results") or {}).get("worker_id")
    if include_code:
        brief.setdefault("best", {})
        # code text is only added by the caller when a bank/checkpoint
        # actually holds it — collect never fabricates one
    return brief


def write_brief(root: "str | Path", order_id: str, results: dict[str, Any],
                worktree: "str | Path | None" = None, *,
                out: "str | Path | None" = None,
                clock: "Callable[[], float] | None" = None) -> str:
    """The worker seam default (§1.2 moment): collect + render + write
    ``deliver/<oid>/brief.html``, then hand the file to deliver.build's
    five-file face. Returns the path written (the notify payload's
    ``brief`` field). Deterministic given the run's faces: the only
    timestamp is the injected clock (time-format only, no wall clock
    when injected — design §4.4 byte reproducibility)."""
    import time as _time
    root = Path(root)
    brief = collect_brief(root, order_id, worktree=worktree)
    brief["results"] = results or brief.get("results") or {}
    brief["verdict"] = brief["results"].get("verdict", brief["verdict"])
    ts = (clock or _time.time)()
    brief["generated_at"] = _time.strftime(
        "%Y-%m-%d %H:%M:%S", _time.localtime(ts))
    out_dir = Path(out) if out else root / "deliver" / order_id
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "brief.html"
    path.write_text(render_brief_html(brief), encoding="utf-8")
    return str(path)

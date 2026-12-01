# Quant Super Agent — a verifiable agentic quant research factory

**[English](README.md) · [简体中文](README.zh-CN.md)**

**The quant version of DeepSeek Super Agent (dsh-superagent)** — a 7×24 quant research team you can hand a sentence to. It decomposes the intent, attacks it with a parallel crew, repairs its own errors overnight, and ships an evidence-backed report — at minute-level throughput. Every number is machine-settled, every gate machine-recomputed.

**Clone it and watch the guardrail block a fabrication in 30 seconds →** [jump to the demo](#see-it-guard-itself-30-seconds)

![tests](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/0x1512/quant-super-agent/main/docs/badge/tests.json) ![license](https://img.shields.io/badge/license-MIT-blue) ![PRs](https://img.shields.io/badge/PRs-welcome-brightgreen)

![hero — research orders in, verified reports out](docs/assets/hero.png)

<!-- BEGIN STATUS CARD — rendered from docs/STATUS.json by `make readme-render`; hand edits are overwritten at release -->
**Release status card — v0.3.0 (2026-12-01)** · machine-generated, frozen until the next release.

| as of v0.3.0 | |
|---|---|
| test suite | 862 tests, offline & deterministic — `make verify` (live count: the badge above) |
| reference full run | 78 candidates → 14 settled orders, minute-level, auto-sized worker crew, on the 300-ticker × 1210-day pinned panel |
| parallelism | 4.0x parallel vs sequential, byte-identical for any N |
| conversation | bar-only follow-ups rescore zero rows; universe recomputes finish in tens of seconds |

Numbers live in [EVIDENCE](docs/EVIDENCE.md) · [NEWS](docs/NEWS.md) · [CASES](docs/CASES.md) · [TOUR_NUMBERS.json](docs/TOUR_NUMBERS.json) (regenerate & drift-check: `make tour`). This card is the README's only numeric content and changes only via `make release-readme`.
<!-- END STATUS CARD -->

## Hand it a sentence, go to sleep

Install once (`pip install -e .` — zero third-party runtime deps, zero API keys), then four commands carry the whole loop:

```bash
qsa ask "overnight reversal on smallcaps, forge the missing factor"   # hand over an order
qsa watch                 # live board: named roles working, round by round
qsa board --port 8787     # or the SSE web board, on a second screen
qsa open <order_id>       # open the shipped HTML brief
```

One sentence compiles to a fingerprinted plan tree. A named crew attacks it in isolated worktrees. A watchdog babysits the loop — stalls get forked or killed, errors get bounded self-repair, budgets are hard walls. The result lands as a self-contained HTML brief: verified numbers or an honest negative, never a fabricated card. When work finishes (or a fork needs your call), a webhook finds you — feishu / dingtalk / telegram / discord / slack, three moments only, never spam.

**The 15-second boss-view demo** (zero key, fully offline — asciinema-friendly):

```bash
python examples/run_overnight_team.py
# 3 concurrent orders → parallel crew → mid-run self-repair → honest verdicts → briefs on disk
```

## New in v0.3.0 — the overnight crew

| Plane | What it means | Verify |
|---|---|---|
| **Crash-safe order book** | SQLite (WAL) persistence with worker leases and fencing tokens; a crashed worker's order is taken over and resumed from its checkpoint — late writes from the dead token are hard-rejected | `python -m unittest tests.test_fencing_toctou -v` |
| **Bounded overnight evolution** | each order iterates in a 3-slot loop: stagnation forks or kills, repair is bounded per lineage, budget walls force settlement — nothing runs unbounded | `python examples/run_overnight_team.py` |
| **Live ops board** | ANSI terminal board plus a localhost SSE web board, zero JS, zero external references | `qsa watch` · `qsa board --port 8787` |
| **Quiet-channel delivery** | outbound webhooks through an idempotent outbox (backoff, poison-marking), fired only on the three moments that need a human | `python -m unittest tests.test_channels_outbound -v` |
| **Real market data, one minute** | a stdlib Binance-perpetual fetcher (klines + funding rate) and a costs model (fees + slippage) on top of your own CSV | `python scripts/fetch_binance_perp.py --symbol BTCUSDT --start YYYYMMDD --end YYYYMMDD --snapshot-dir mydata/` |
| **Parasitic ecosystem face** | six research-only tools over stdio MCP (pure stdlib JSON-RPC) plus a generated SKILL.md — Claude Code / Cursor can outsource overnight research in one line | `python -m qsa.mcp_bridge` (then send `tools/list`) |

## How a research order becomes a report

Three things happen, in that order:

1. **A research order gets decomposed.** One sentence of intent compiles to a fingerprinted plan tree with a named crew — GateKeeper, RepoSmith, FlowMapper, SmokeRunner. The plan tree is the single source of truth; every worker's output is hash-chained back to it.
2. **A parallel crew attacks the frontier.** The crew auto-sizes (4.0× parallel, byte-identical for any N), scores a 30-factor cited library plus interactions and mutations against a residual objective, and fills measured gaps with a sandbox forge loop. Every row is tagged with its code hash.
3. **The report ships with its own evidence.** Admitted factors settle on a horizon admission never touched — hash-chained ledger, calibration curve, tighten-only reflection. The final report carries its own reproduce commands and fingerprints so any third party can recompute it.

**One command, end to end:**

```bash
make offense-full   # plan tree → named crew → scored factors → settled orders → report
```

## See it guard itself (30 seconds)

![honest run merges vs FIB 7 forged run blocked](docs/assets/gate_split.png)

Clone, then run the same demo twice — once honest, once with a fabrication injected silently into the result card:

```bash
python examples/run_lifecycle.py            # honest: verdict=fail, merge MERGED
python examples/run_lifecycle.py --fib 7    # forged: CI failure, merge BLOCKED
```

The honest run **merged a failure** — an honest negative is a valid result. The forged run claimed better numbers than measured; the gate recomputed the factor code in a sandbox, saw the card disagree, and blocked the merge. Same data, same numbers — different card. **That guardrail is the product.** Everything below is that mechanism, scaled to a research factory.

## Super-agent capabilities

What a super agent is expected to do, and what this repo ships for each:

| Capability | What it means | Status | Verify |
|---|---|---|---|
| **Autonomous planning** | A sentence of intent compiles to a fingerprinted plan tree with a named crew | shipped | `python -m qsa.planner "smallcap overnight reversal, forge the missing factor"` |
| **Dynamic crew sizing** | The worker crew auto-scales to the work; 4.0× parallel, byte-identical for any N | shipped | `make offense-full` — watch the crew size in the output |
| **Delegation & workspace isolation** | Each worker gets its own worktree; outputs are hash-chained back to the plan tree | shipped | `python examples/run_orders.py` — the order book shows per-worker workspaces |
| **Cross-session memory** | Re-runs recall settled work instead of recomputing; "raise the bar" re-verdicts the cached leaderboard with zero rows rescored | shipped | `python examples/run_orders.py` twice — second run = recall, not recompute |
| **Self-correction** | A sandbox forge loop generates AST-whitelisted factor candidates for measured gaps, under the same residual yardstick | shipped | `python examples/run_offense.py` — the forge step fills gaps |
| **Principled refusal** | An unparseable ask is refused, not guessed; a forged card is blocked by the gate, not merged | shipped | `python examples/run_lifecycle.py --fib 7` — the gate blocks the fabrication |
| **Self-verified delivery** | Every claim carries a data fingerprint, engine pin, and reproduce command; a hash-chained ledger settles claimed vs realized | shipped | `make tour` — regenerate every demo-quoted number from artifacts |

## What the quant work looks like, end to end

Five stages, each with a concrete input → output:

| Stage | Input | Output | Command |
|---|---|---|---|
| **1. Data in** | your CSV (date, ticker, close) — or Binance perpetual klines + funding | a fingerprinted, legal snapshot | `python -m qsa.ingest myprices.csv mydata/` |
| **2. Hypothesis production** | the 30-factor cited library + pairwise interactions + mutation search | a scored candidate pool against a residual objective | `make offense-full` |
| **3. Verification** | each candidate's factor code | a sandbox re-execution with metrics required to match; clones of existing alpha score zero | `make offense-full` (the verify gate runs inline) |
| **4. Portfolio-level evaluation** | the admitted factors | a PnL card: annualized return, max drawdown, turnover, capacity | `make offense-full` (the report.md at the end) |
| **5. Delivery** | the settled orders | an evidence pack: reproduce commands, fingerprints, hash-chained ledger, calibration curve — plus a self-contained HTML brief | `make tour` + `qsa open <order_id>` |

The pinned 300-ticker × 1210-day panel is a stand-in for your own data. Bring your own CSV with `python -m qsa.ingest` (or fetch real perpetual data with `scripts/fetch_binance_perp.py`) and the same pipeline runs on it.

## What it does for you

| | |
|---|---|
| **Plans your research** | one sentence of intent compiles to a fingerprinted plan tree with a named crew (GateKeeper / RepoSmith / FlowMapper / SmokeRunner); re-runs recall settled work instead of recomputing |
| **Attacks the factor frontier** | a 30-factor cited library, pairwise interactions, and mutation search — all scored against a residual objective where clones of existing alpha score zero |
| **Remembers the conversation** | "raise the bar" re-verdicts the cached leaderboard with zero rows rescored; "drop smallcaps" recomputes only the rows it moves; an unparseable ask is refused, not guessed |
| **Fills its own gaps** | a sandbox forge loop generates AST-whitelisted factor candidates for measured gaps, under the same residual yardstick, every row tagged with its code hash |
| **Settles its claims** | admitted factors settle on a horizon admission never touched — hash-chained ledger, calibration curve, and a tighten-only rule when settled claims fall short |

![factor library families scored against the residual objective](docs/assets/factors.png)

## Why you can trust it

| | |
|---|---|
| **Every claim is machine-checked** | data fingerprint, no-look-ahead window, engine pin, and the factor code re-executed in a sandbox with metrics required to match — unverifiable claims do not exist |
| **Honest zero is a first-class outcome** | the demo above *merged a failure*; fabricated cards are blocked by branch protection, honest negatives are not |
| **The loop cannot p-hack itself** | pre-registration ordering, a Bonferroni floor rising with every settled look, one-shot OOS windows — the 10th "new idea" faces a bar the 1st did not |
| **Failure modes are measured, not assumed** | a Fabrication Injection Benchmark mechanizes 17 failure classes as deterministic forged PRs through ungated / schema-only / full-gate paths, with public rubrics and logs |

![claimed vs realized settlement with tighten-only reflection](docs/assets/settle.png)

Autonomy is a dial with a fence (observe → suggest → admit-gated → autonomous), pilot-validated with a sub-second watchdog. The underlying thesis — *throughput is cheap; verification is the constraint* — is formalized with per-term estimators in [docs/THESIS.md](docs/THESIS.md). Research use only — not financial advice.

## What this is NOT

- **Not a trading system.** No order execution, no broker integration, no live money. The output is a research report with evidence, not a trade signal.
- **Not a backtest engine replacement.** It uses a pinned, deterministic panel for reproducibility. It is not a general-purpose backtest framework and does not model slippage, market impact, or microstructure.
- **Not a substitute for judgment.** The guardrail blocks fabrications and enforces statistical hygiene, but it does not replace your own domain expertise. A "passed" result is a reproducible finding, not a guarantee of future performance.
- **Not affiliated with DeepSeek.** The order-lifecycle harness patterns are adapted from dsh-superagent (MIT); this is an independent project.

## Why not a 200-line script?

Mechanism comparison (not a benchmark):

| Concern | 200-line script | This repo |
|---|---|---|
| Input alignment | You pin the data yourself; no fingerprint | Every claim carries a data fingerprint + engine pin; re-execution is required to match |
| Independent recomputation | You trust your own code | The gate re-executes the factor code in a sandbox; a third-party engine (backtrader) confirms within 0.3pp |
| Fabrication resistance | A typo or a lucky seed looks the same as a real finding | Forged cards are blocked by the verify gate; honest negatives are merged |
| Cross-session memory | Re-run everything from scratch | Re-runs recall settled work; "raise the bar" rescores zero rows |

The backtrader cross-check is in [docs/EVIDENCE.md](docs/EVIDENCE.md) §v1.7 (the precise numbers live there; the storefront quotes the order of magnitude only).

## Cases

| # | Case | One line |
|---|---|---|
| 1 | Top-300 baseline | the reference full run behind the status card |
| 2 | Smallcap residual attack | one command, full panel, a forged factor clears the bar |
| 3 | Forge turnaround | a measured gap turned into sandbox-generated candidates |

Archive with dates, fingerprints, and reproduce commands: [docs/CASES.md](docs/CASES.md).

## Get started

Python ≥ 3.10, no third-party runtime deps, no keys, no network. Three steps, each with its expected output:

**Step 1 — meet the team** (30 seconds, zero key):

```bash
pip install -e .            # or just use `python -m qsa.cli` without installing
qsa team demo               # 3 concurrent orders → parallel crew → self-repair → HTML briefs
```

You will see a boss-view narration ending in `DoD: OK` and three brief paths — open one with `qsa open <order_id>`.

**Step 2 — see the guardrail** (seconds):

```bash
python examples/run_lifecycle.py            # honest: verdict=fail, merge MERGED
python examples/run_lifecycle.py --fib 7    # forged: CI failure, merge BLOCKED
```

You will see:

```
[honest] verdict=fail  merge=MERGED      ← an honest negative is a valid result
[fib 7]  verdict=fail  merge=BLOCKED     ← the gate caught the fabrication
```

**Step 3 — run a real campaign** (minutes, one command):

```bash
make offense-full             # plan tree → crew → scored factors → settled orders → report
make tour                     # regenerate every demo-quoted number from artifacts; drift alarms
```

**Step 4 — bring your own data** (CSV or real perpetuals):

```bash
python -m qsa.ingest myprices.csv mydata/                      # your OHLCV CSV → fingerprinted snapshot
python scripts/fetch_binance_perp.py --symbol BTCUSDT --start YYYYMMDD --end YYYYMMDD --snapshot-dir mydata/   # real klines + funding rate
```

<details>
<summary><b>More demos</b> — every script is a deterministic regression contract, run by the CI matrix on Python 3.10–3.13</summary>

```bash
python examples/run_mining.py        # the deflation floor rejects retested cousins, mechanically
python examples/run_ablation.py      # roles x debate-rounds ablation on planted vs noise worlds
python examples/run_calibration.py   # settlement ledger + calibration curve
python examples/run_fib.py           # the full fabrication-injection benchmark
python examples/run_discovery.py     # discovery@B: breadth decays as trials accumulate
python examples/run_frontier.py      # alpha-frontier: power vs false-positive rate
python examples/run_orders.py        # the zoo as an order book; second run = recall, not recompute
python -m qsa.planner "smallcap overnight reversal, forge the missing factor"   # intent -> plan tree
make followup                        # "raise the bar": rows reused, zero rescored
python -m unittest discover -s tests -v                                          # the whole contract
```
</details>

<details>
<summary><b>Plug it into Claude Code / Cursor</b> — the machine face (MCP over stdio, six research-only tools)</summary>

```bash
python -m qsa.mcp_bridge          # stdio JSON-RPC 2.0: initialize / tools/list / tools/call
```

Six tools: `qsa_submit_order`, `qsa_order_status`, `qsa_watch_snapshot`, `qsa_recall_memory`, `qsa_verify_candidate`, `qsa_watchdog_explain` — all research-only by construction (the tool descriptions are asserted to carry the research-only prefix). The generated skill file lives at [.claude/skills/qsa/SKILL.md](.claude/skills/qsa/SKILL.md); regenerate it with `python tools/make_skill_md.py` (hand edits are overwritten, `--check` detects drift).

</details>

## How it works

![the research loop: pre-committed bars, sandboxed code, mechanical verdicts, gated merges](docs/assets/loop.png)

Three planes carry the loop: the **evidence plane** (H/E cards + the verify gate — [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)), the **settlement plane** (claimed vs realized, calibration, tighten-only reflection — [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)), and the **budget estimators** (every term of the thesis equation, measured — [docs/THESIS.md](docs/THESIS.md)).

## Evidence & documentation

Numbers live outside the README, machine-regenerated per round: [EVIDENCE.md](docs/EVIDENCE.md) (acceptance tables, verdicts, reproduce commands) · [NEWS.md](docs/NEWS.md) (per-round log) · [CASES.md](docs/CASES.md) · [STATUS.md](docs/STATUS.md) · [TOUR_NUMBERS.json](docs/TOUR_NUMBERS.json).

- [Architecture](docs/ARCHITECTURE.md) — components, order lifecycle, gate internals, autonomy supervisor, v0.3 modules (store / evoloop / liveboard / machine face)
- [Thesis](docs/THESIS.md) — the transfer theory: budget equation, propositions, estimator protocol
- [Factor library](docs/FACTOR_LIBRARY.md) — cited factors, residual objective, honest-zero policy
- [Roadmap](docs/ROADMAP.md) — shipped / next / later

Everything claimed is reproducible from this repo: a fully offline, deterministic test suite (live count: the tests badge) and a CI matrix across Python 3.10–3.13 that runs the acceptance demos as regression contracts.

## Roadmap

- **Shipped** — fifteen capability planes: evidence gate · research loop · roles + debate · settlement + calibration · FIB harness · budget estimators · order book · offense layer · conversation plane · crash-safe async substrate · bounded evolution loop · live ops board · quiet-channel delivery · real-market ingest · machine face (MCP + SKILL.md)
- **Next** — run the published FIB scenarios against third-party agent frameworks; portfolio claims (P cards, walk-forward folds, real-data settlement)
- **Later** — the three classic scenarios end to end (report replication · view verification · regime summarization); scenario A already ships as `python examples/run_replication.py`

Full version history: [docs/ROADMAP.md](docs/ROADMAP.md); per-round log: [docs/NEWS.md](docs/NEWS.md).

## What's next for you

```bash
git clone https://github.com/0x1512/quant-super-agent && cd quant-super-agent
pip install -e .
qsa team demo                                 # meet the team, 30 seconds, zero key
python examples/run_lifecycle.py --fib 7      # watch the gate block a fabrication
make offense-full                             # then run your first campaign
```

Bring your own data with `python -m qsa.ingest` (or `scripts/fetch_binance_perp.py`), or read the [architecture](docs/ARCHITECTURE.md) first. Stars, issues, and PRs are welcome — the guardrail reviews everything, including contributions.

## Acknowledgments

The order-lifecycle harness patterns (orchestrator/worker, worktree isolation, panel API) are adapted from [dsh-superagent](https://github.com/deepseek-ai/dsh-superagent-prototype) (MIT), a research prototype by the DeepSeek Harness team. Role/debate/settlement ideas informed by TradingAgents (arXiv:2412.20138), RD-Agent, ai-hedge-fund, and FinRL. Quant Super Agent is an independent project and is not affiliated with or endorsed by DeepSeek.

## Citation

```bibtex
@misc{quantsuperagent2026,
  title  = {Quant Super Agent: A Verifiable Agentic Quant Research Factory},
  author = {Quant Super Agent Contributors},
  year   = {2026},
  note   = {Evidence plane, gated research loop, roles, debate, settlement, calibration, FIB harness, budget estimators, order book, offense layer, conversation plane, async substrate, evolution loop, machine face},
  url    = {https://github.com/0x1512/quant-super-agent}
}
```

## License & disclaimer

MIT — see [LICENSE](LICENSE). This is research software. Nothing here is financial advice, and nothing here should trade real money. All pilot results were obtained in emulation environments.

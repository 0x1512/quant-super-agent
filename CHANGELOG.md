# Changelog

All notable changes to this project are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/); versions are SemVer.
The per-round research log lives in [docs/NEWS.md](docs/NEWS.md).

## [0.3.0] — 2026-12-01

### Added
- Unified console (`qsa.cli ask`): one entry point for ask / board /
  follow-up; console output byte-identical to the pre-0.3 scripts
  (pinned by golden diffs)
- Machine face: six research-only tools in `qsa/cli_json.py` — the
  single `run_tool` dispatcher is the one source of truth for the tool
  surface (order submit/status, watch snapshot, memory recall,
  candidate verification, watchdog explanation)
- Stdio MCP bridge (`qsa.mcp_bridge`): pure-stdlib JSON-RPC 2.0
  (initialize / tools/list / tools/call), protocol-only stdout, zero
  third-party imports (asserted by a sys.modules scan)
- Skill face: `.claude/skills/qsa/SKILL.md` generated from the TOOLS
  table by `tools/make_skill_md.py` (`--check` mode for drift detection;
  no hand edits, no version strings)
- Overnight team demo (`examples/run_overnight_team.py`): boss-view
  narration over the zero-key team run with mechanical DoD asserts
  (2 VERIFIED + 1 HONEST NEGATIVE, repair event, briefs on disk, zero
  external links; byte-identical double run)
- Self-contained single-page HTML brief for settled orders (dim 7)
- Realtime observation layer: ANSI TUI + localhost SSE board, plus
  outbound channel adapters for the three notification moments
  (dims 4/7/9)

### Changed
- Storefront discipline hardened: two faces (human console / machine
  JSON), one core; tool catalogue is the SSOT for both the MCP bridge
  and the skill file
- CONTRIBUTING.md: release discipline section (frozen main, release-prep
  branch, changelog line split)

## [0.2.0] — 2026-11-19

### Added
- Order book with cross-session memory: re-runs recall settled work instead of
  recomputing; bar-only follow-ups rescore zero rows
- Offense layer: cited 30-factor library, pairwise interactions, mutation
  search against a residual objective where clones of existing alpha score zero
- Sandbox forge loop for measured gaps (AST-whitelisted candidates, code-hash
  tagged)
- Throughput floor gate in CI (candidates/minute, constitution priority)
- Conversation plane: "raise the bar" / "drop smallcaps" follow-ups with
  principled refusal of unparseable asks

### Changed
- Storefront README stabilized (frozen status card, SSOT render, storefront
  policy lint in CI)

## [0.1.0] — 2026-11-19

### Added
- Initial public release: evidence gate, research loop, roles + debate,
  settlement + calibration, Fabrication Injection Benchmark (17 failure
  classes), budget estimators, 300-ticker × 1210-day pinned panel
- Fully offline deterministic test suite; CI matrix across Python 3.10–3.13
- Report replication scenario (byte-identical double run)

[0.3.0]: https://github.com/0x1512/quant-super-agent/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/0x1512/quant-super-agent/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/0x1512/quant-super-agent/releases/tag/v0.1.0

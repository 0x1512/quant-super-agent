# Changelog

All notable changes to this project are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/); versions are SemVer.
The per-round research log lives in [docs/NEWS.md](docs/NEWS.md).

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

[0.2.0]: https://github.com/0x1512/quant-super-agent/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/0x1512/quant-super-agent/releases/tag/v0.1.0

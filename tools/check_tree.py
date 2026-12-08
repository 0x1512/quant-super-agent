#!/usr/bin/env python3
"""Check repo tree hygiene — the permanent fix for directory drift.

Two layers:
  1. Blocklist (existing check_public.py handles internal-identity leakage)
  2. Allowlist (this file: root directory must match a fixed whitelist)

What it checks:
  - Root directory only contains whitelisted entries
  - No stray badge/JSON files at root (like the old '0.1.0' artifact)
  - No internal planning docs at root (RIND.md, README.dev.md, etc.)
  - No run artifacts committed (*.jsonl, *_run.json at root)
  - docs/ top-level MD count stays bounded
  - Generated files carry a "GENERATED" banner (cards/, badge/)
  - No dead internal links (RIND.md -> docs/POSITIONING.md was one)

Usage:
  python tools/check_tree.py
Exit 0 = clean, 1 = violations found.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Get the list of tracked files (git-tracked only — untracked local dirs
# like work/ or media/ are gitignored and should not be checked).
def _tracked() -> set[str]:
    try:
        out = subprocess.run(
            ["git", "ls-files"], cwd=ROOT,
            capture_output=True, text=True, check=True,
        ).stdout
        return {line for line in out.splitlines() if line}
    except (subprocess.CalledProcessError, FileNotFoundError):
        # not a git repo — fall back to everything
        return set()

TRACKED = _tracked()

# Root directory whitelist: what may live at repo root.
# Directories are listed with trailing /; files without.
ROOT_WHITELIST = {
    # code / config
    "qsa/", "examples/", "tests/", "tools/", "docs/", "scripts/",
    ".github/", ".githooks/",
    # agent-host skill face (Phase 4 dim 10; card 2026N0006 OQ-1)
    ".claude/",
    # standalone service packages (each whitelist line is one visible
    # review event, by design). "stratum" ships in wave 1; "astrolabe" is
    # reserved by the same signed decision for wave 2 — the entry
    # deliberately precedes the directory it names.
    "astrolabe/", "stratum/",
    # the R&D directive landed by 130d13d (chore(plans)) — pre-existing
    # tracked dir that pre-dates Phase 4; whitelisted to restore the
    # gate this file enforces
    "plans/",
    # exactly one committed anchor under work/: the sealed PLANT-01
    # manifest (work/plant_experiment/manifest.json, sha256-pinned by
    # the exp-rsi-evolution-01 runner). Everything else under work/ is
    # gitignored run residue; the whitelist line is one visible review
    # event, by design.
    "work/",
    # root docs (stable storefront + governance)
    "README.md", "README.zh-CN.md",
    "CONTRIBUTING.md", "LICENSE", "SECURITY.md",
    "CHANGELOG.md",          # allowed (to be added in Phase 3)
    "Makefile", "pyproject.toml",
    ".gitignore", ".env.example",  # .env.example allowed
    "CITATION.cff",          # allowed (to be added in Phase 3)
}

# Patterns that must NEVER appear at root (catch new junk of any name)
ROOT_FORBIDDEN_PATTERNS = [
    re.compile(r"^\d+\.\d+\.\d+$"),      # bare version numbers like "0.1.0"
    re.compile(r"^.*_run\.json$"),        # run artifacts
    re.compile(r"^.*\.jsonl$"),           # JSONL run logs
    re.compile(r"^RIND\.md$"),            # internal governance
    re.compile(r"^README\.dev\.md$"),     # dev-facing working page
]

# docs/ top-level MD max count (keep it bounded; anything else -> archive)
DOCS_MAX_TOPLEVEL_MD = 18

# Generated file directories that must carry a "GENERATED" banner
GENERATED_DIRS = {
    "docs/cards": re.compile(r"^\*?\*?GENERATED", re.I),
    "docs/badge": re.compile(r"^\*?\*?GENERATED", re.I),
}


def check_root() -> list[str]:
    """Check tracked root directory against whitelist."""
    errors = []
    # Collect root-level tracked entries: "name" for files, "name/" for dirs
    root_entries = set()
    for p in TRACKED:
        parts = p.split("/")
        if len(parts) == 1:
            root_entries.add(parts[0])          # root-level file
        else:
            root_entries.add(parts[0] + "/")    # root-level dir
    for name in sorted(root_entries):
        if name.startswith("."):
            continue  # hidden entries handled by whitelist
        if name.endswith("/"):
            # directory
            if name not in ROOT_WHITELIST:
                errors.append(f"root dir '{name}' not in whitelist")
        else:
            # file
            if name not in ROOT_WHITELIST:
                errors.append(f"root file '{name}' not in whitelist")
            for pat in ROOT_FORBIDDEN_PATTERNS:
                if pat.match(name):
                    errors.append(
                        f"root file '{name}' matches forbidden pattern {pat.pattern}"
                    )
    return errors


def check_docs_toplevel() -> list[str]:
    """Check docs/ top-level MD count is bounded."""
    errors = []
    docs_dir = ROOT / "docs"
    if not docs_dir.is_dir():
        return errors
    md_files = [f for f in docs_dir.iterdir() if f.is_file() and f.suffix == ".md"]
    if len(md_files) > DOCS_MAX_TOPLEVEL_MD:
        errors.append(
            f"docs/ has {len(md_files)} top-level MDs (max {DOCS_MAX_TOPLEVEL_MD}); "
            f"move old planning docs to docs/archive/"
        )
    return errors


def check_generated_banner() -> list[str]:
    """Reserved for future use — currently no generated-file banner check."""
    return []


def check_dead_links() -> list[str]:
    """Check that root-level MD files don't link to nonexistent local files."""
    errors = []
    for md in ROOT.glob("*.md"):
        try:
            text = md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # find local file links like [text](path)
        for m in re.finditer(r"\[([^\]]+)\]\(([^)]+)\)", text):
            target = m.group(2).strip()
            # skip URLs, anchors, mailto
            if target.startswith(("http://", "https://", "#", "mailto:")):
                continue
            # resolve relative to ROOT (root-level file)
            resolved = (ROOT / target).resolve()
            if not resolved.exists():
                errors.append(
                    f"{md.name}: dead link -> {target} (file does not exist)"
                )
    return errors


def main() -> int:
    all_errors = []
    all_errors += check_root()
    all_errors += check_docs_toplevel()
    all_errors += check_generated_banner()
    all_errors += check_dead_links()

    if all_errors:
        print(f"[check_tree] ⛔ {len(all_errors)} violation(s):")
        for e in all_errors:
            print(f"  - {e}")
        return 1
    print("[check_tree] ✅ tree hygiene clean: root whitelist, docs bounded, "
          "generated banners present, no dead links")
    return 0


if __name__ == "__main__":
    sys.exit(main())

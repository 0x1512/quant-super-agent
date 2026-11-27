#!/usr/bin/env python3
"""Check all local Markdown links in the repo for dead links.

Scans every *.md file, extracts local file links [text](path), and verifies
the target exists. Skips URLs, anchors, mailto, and fragment-only links.

Usage:
  python tools/check_links.py
Exit 0 = all links resolve, 1 = dead links found.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv"}


def find_md_files() -> list[Path]:
    files = []
    for p in ROOT.rglob("*.md"):
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        # release snapshots are README copies: their relative links resolve
        # from the repo root, not from docs/releases/vX/ — skip them here
        # (the live README.md is checked, which is the source of truth)
        if "releases" in p.parts:
            continue
        files.append(p)
    return sorted(files)


def extract_local_links(text: str) -> list[str]:
    """Extract local file paths from Markdown link syntax."""
    links = []
    for m in re.finditer(r"\[([^\]]+)\]\(([^)]+)\)", text):
        target = m.group(2).strip()
        # skip URLs, anchors, mailto, fragment-only
        if target.startswith(("http://", "https://", "#", "mailto:")):
            continue
        # strip fragment/query
        target = target.split("#")[0].split("?")[0]
        if not target:
            continue
        links.append(target)
    return links


def main() -> int:
    dead = []
    for md in find_md_files():
        try:
            text = md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for target in extract_local_links(text):
            # resolve relative to the md file's directory
            resolved = (md.parent / target).resolve()
            if not resolved.exists():
                dead.append(f"{md.relative_to(ROOT)}: {target}")

    if dead:
        print(f"[check_links] ⛔ {len(dead)} dead link(s):")
        for d in dead:
            print(f"  - {d}")
        return 1
    print("[check_links] ✅ all local Markdown links resolve")
    return 0


if __name__ == "__main__":
    sys.exit(main())

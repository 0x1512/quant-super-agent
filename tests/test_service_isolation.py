"""Service isolation gate — the mechanical import-boundary test.

The three packages are separate lineage units: the engine package is the
trust path, the two service packages are memory faces. The seam between
them is ONLY hash references and subprocess CLI. This test enforces the
boundary statically over every .py source file of the engine package and
every existing service package:

*  bare-word boundary scan (word-boundary regex, stronger than import-
   statement scanning): a service package must never mention another
   package's name; the engine's CLI face must never mention a service;
*  no non-stdlib top-level imports in a service package (the zero-third-
   party-dependency promise, also covering the engine package's services
   imports from the other direction);
*  no dynamic import machinery at all in a service package: the bare
   words ``importlib`` and ``__import__`` are banned outright (v0.1 has
   no dynamic-import need, so the bypass is welded shut);
*  a frozen anti-drift tripwire list (see TRIPWIRES below for the
   clause mapping) — whole-section copies of engine ledgers into a
   service get caught by their vocabulary;
*  no absolute internal-path literals (/dfs, /home) in any of the
   scanned sources.

Failure messages follow the two-element discipline: what leaked (file,
line, match) plus how to fix it.
"""
import ast
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

ENGINE_PACKAGE = "qsa"
SERVICE_PACKAGES = ("astrolabe", "stratum")   # both waves shipped

# frozen anti-drift tripwire list (signed pre-review C1). Each entry maps
# to a single-source-fact clause of the design card's seam table:
#
#   deflation            -> trial-count/penalty mathematics belong to the
#                           engine's experiment ledger; a service must not
#                           recount or re-store them (single-source table,
#                           row "family trial counts"; no-double-keeping
#                           clause "a service does not count trials")
#   trial_number         -> same row: per-family counting lives only in
#                           the engine registry
#   n_trials             -> same row: counting vocabulary must not leak
#   oos_window           -> out-of-sample window consumption is consumed
#                           exactly once by the engine registry; services
#                           store hash references, never windows
#   admission_multiplier -> gate admission math (claimed-vs-realized
#                           tightening) is the engine settlement ledger's
#                           fact; services never recompute or store it
#   settle_experiment    -> settling a trial is an engine-ledger verb;
#                           services record lifecycle edges, never
#                           settlements (no-double-keeping clause)
TRIPWIRES = ("deflation", "trial_number", "n_trials", "oos_window",
             "admission_multiplier", "settle_experiment")

DYNAMIC_IMPORT_WORDS = ("importlib", "__import__")

PATH_LITERAL = re.compile(r"/(dfs|home)/")

_CROSS_RE = {
    pkg: {other: re.compile(r"\b%s\b" % re.escape(other))
          for other in (ENGINE_PACKAGE,) + SERVICE_PACKAGES if other != pkg}
    for pkg in SERVICE_PACKAGES
}
_ENGINE_CLI_BAN = re.compile(r"\b(astrolabe|stratum)\b")
_ENGINE_SERVICE_IMPORT = re.compile(
    r"^\s*(?:from|import)\s+(?:astrolabe|stratum)\b", re.M)


def _package_dirs():
    dirs = {}
    for pkg in (ENGINE_PACKAGE,) + SERVICE_PACKAGES:
        path = ROOT / pkg
        if path.is_dir():
            dirs[pkg] = path
    return dirs


def _py_sources(package_dir: Path):
    return sorted(package_dir.rglob("*.py"))


def _import_roots(tree: ast.AST):
    """Yield (lineno, root_module, is_relative) for every import node."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name.split(".")[0], False
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            yield node.lineno, root, node.level > 0


class TestServiceIsolation(unittest.TestCase):
    def setUp(self):
        self.dirs = _package_dirs()
        self.assertIn(ENGINE_PACKAGE, self.dirs,
                      "engine package missing — run from the repo root")
        self.assertIn("stratum", self.dirs,
                      "stratum package missing — this gate covers it")
        self.assertIn("astrolabe", self.dirs,
                      "astrolabe package missing — this gate covers it "
                      "(shipped in wave 2)")

    # -- cross-package bare-word scan --------------------------------------

    def test_service_packages_never_mention_other_packages(self):
        for pkg, package_dir in self.dirs.items():
            if pkg == ENGINE_PACKAGE:
                continue
            for path in _py_sources(package_dir):
                text = path.read_text(encoding="utf-8", errors="replace")
                for other, pattern in _CROSS_RE[pkg].items():
                    for m in pattern.finditer(text):
                        line = text.count("\n", 0, m.start()) + 1
                        self.fail(
                            f"{path.relative_to(ROOT)}:{line}: bare word "
                            f"{other!r} found — packages must stay separate "
                            "lineage units (integration is hash references "
                            "plus subprocess CLI only); fix: remove the "
                            "reference or move the logic to its owner")

    def test_engine_cli_never_mentions_services(self):
        cli = ROOT / ENGINE_PACKAGE / "cli.py"
        text = cli.read_text(encoding="utf-8", errors="replace")
        for m in _ENGINE_CLI_BAN.finditer(text):
            line = text.count("\n", 0, m.start()) + 1
            self.fail(
                f"{ENGINE_PACKAGE}/cli.py:{line}: service name {m.group(0)!r} "
                "found — the engine CLI must not embed service subcommands "
                "(services are consumed via their own CLIs); fix: delete the "
                "reference")

    def test_engine_sources_never_import_services(self):
        for path in _py_sources(ROOT / ENGINE_PACKAGE):
            text = path.read_text(encoding="utf-8", errors="replace")
            for m in _ENGINE_SERVICE_IMPORT.finditer(text):
                line = text.count("\n", 0, m.start()) + 1
                self.fail(
                    f"{path.relative_to(ROOT)}:{line}: service import found "
                    f"({m.group(0).strip()!r}) — services never enter the "
                    "engine trust path; fix: remove the import, integrate "
                    "via subprocess CLI if ever needed")

    # -- stdlib-only imports -------------------------------------------------

    def test_service_imports_are_stdlib_only(self):
        allowed_roots = set(sys.stdlib_module_names) | set(SERVICE_PACKAGES)
        for pkg, package_dir in self.dirs.items():
            if pkg == ENGINE_PACKAGE:
                continue
            for path in _py_sources(package_dir):
                tree = ast.parse(
                    path.read_text(encoding="utf-8", errors="replace"),
                    filename=str(path))
                for lineno, root, relative in _import_roots(tree):
                    if relative or not root or root in allowed_roots:
                        continue
                    self.fail(
                        f"{path.relative_to(ROOT)}:{lineno}: non-stdlib "
                        f"import {root!r} — service packages carry zero "
                        "third-party runtime dependencies; fix: implement "
                        "it with the standard library or drop the feature")

    # -- dynamic import machinery ---------------------------------------------

    def test_no_dynamic_import_machinery_in_services(self):
        for pkg, package_dir in self.dirs.items():
            if pkg == ENGINE_PACKAGE:
                continue
            for path in _py_sources(package_dir):
                text = path.read_text(encoding="utf-8", errors="replace")
                for word in DYNAMIC_IMPORT_WORDS:
                    for m in re.finditer(r"\b%s\b" % re.escape(word), text):
                        line = text.count("\n", 0, m.start()) + 1
                        self.fail(
                            f"{path.relative_to(ROOT)}:{line}: dynamic "
                            f"import machinery {word!r} found — static "
                            "scanning cannot see through it, so v0.1 bans "
                            "the bare word outright; fix: import statically")

    # -- anti-drift tripwires ---------------------------------------------------

    def test_tripwire_vocabulary_absent_from_services(self):
        for pkg, package_dir in self.dirs.items():
            if pkg == ENGINE_PACKAGE:
                continue
            for path in _py_sources(package_dir):
                text = path.read_text(encoding="utf-8", errors="replace")
                for word in TRIPWIRES:
                    for m in re.finditer(r"\b%s\b" % re.escape(word), text):
                        line = text.count("\n", 0, m.start()) + 1
                        self.fail(
                            f"{path.relative_to(ROOT)}:{line}: tripwire word "
                            f"{word!r} found — this vocabulary belongs to "
                            "the engine's own ledgers (single-source facts); "
                            "a service drifting into it is double bookkeeping; "
                            "fix: delete the drifted section, cite artifacts "
                            "by hash instead")

    # -- internal path literals ---------------------------------------------------

    def test_no_internal_path_literals_in_any_scanned_source(self):
        for pkg, package_dir in self.dirs.items():
            for path in _py_sources(package_dir):
                text = path.read_text(encoding="utf-8", errors="replace")
                for m in PATH_LITERAL.finditer(text):
                    line = text.count("\n", 0, m.start()) + 1
                    self.fail(
                        f"{path.relative_to(ROOT)}:{line}: absolute internal "
                        f"path literal {m.group(0)!r} found — sources must "
                        "be machine-independent (public hygiene gate); fix: "
                        "take paths from arguments or config")

    # -- sanity of the gate itself --------------------------------------------

    def test_tripwire_list_is_frozen_and_mapped(self):
        self.assertEqual(
            TRIPWIRES,
            ("deflation", "trial_number", "n_trials", "oos_window",
             "admission_multiplier", "settle_experiment"),
            "the tripwire list is frozen by signed review — do not edit it "
            "without a new signed decision")


if __name__ == "__main__":
    unittest.main()

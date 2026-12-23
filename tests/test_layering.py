"""
The layers of the package must stay in order.

The bot grew from a handful of modules into ~38 of them, and the imports
grew with them.  This file freezes the layer table and checks it on every
test run, so a new import cannot quietly turn the package into a ball of
yarn again:

    L0  core       primitives, indicators, bootstrap
    L1  feed       feed, pyth, alt
    L2  venue      kalshi, settlement, official
    L3  domain     setups, filters, risk, depth, fees, reclaim, logbook,
                   settings_store, config, node, dedup, provenance, macro
    L4  app        engine, main, cli, live, report, telegram, readiness,
                   reconcile, setup_stats, archive, logrotate, replay,
                   tune_dip_tp, tune_fade_tp

Two rules are enforced:

  * a module may only import modules of its own layer or of a layer *below*
    it - an app module may use the domain, but the domain must never reach
    back up into the app layer,
  * a layer 0 module must not import any other module of the package at
    all - the bottom of the graph stays a bottom.

The rules are read from the source with ``ast``, so they see the imports as
they are written (a local import inside a function counts as well).
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Dict, List, Set, Tuple

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_DIR = PROJECT_ROOT / "k15m"
PACKAGE_NAME = "k15m"

#: module name -> layer (0 = bottom).
LAYERS: Dict[str, int] = {
    # L0 - core
    "primitives": 0,
    "indicators": 0,
    "bootstrap": 0,
    # L1 - feed
    "feed": 1,
    "pyth": 1,
    "alt": 1,
    # L2 - venue
    "kalshi": 2,
    "settlement": 2,
    "official": 2,
    # L3 - domain
    "setups": 3,
    "filters": 3,
    "risk": 3,
    "depth": 3,
    "fees": 3,
    "reclaim": 3,
    "logbook": 3,
    "settings_store": 3,
    "config": 3,
    "node": 3,
    "dedup": 3,
    "provenance": 3,
    "macro": 3,
    # L4 - app
    "engine": 4,
    "main": 4,
    "cli": 4,
    "live": 4,
    "report": 4,
    "telegram": 4,
    "readiness": 4,
    "reconcile": 4,
    "setup_stats": 4,
    "archive": 4,
    "logrotate": 4,
    "replay": 4,
    "tune_dip_tp": 4,
    "tune_fade_tp": 4,
}

#: modules that are not part of the layered part of the package.
UNLAYERED = {"__init__", "__main__"}


def _module_files() -> Dict[str, Path]:
    return {path.stem: path for path in sorted(PACKAGE_DIR.glob("*.py"))}


def _imported_modules(path: Path) -> Set[str]:
    """The modules of the package that the file imports (local ones too)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
    found: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[0] == PACKAGE_NAME and len(parts) > 1:
                    found.add(parts[1])
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                # "from . import x" -> x, "from .mod import y" -> mod
                if node.module:
                    found.add(node.module.split(".")[0])
                else:
                    for alias in node.names:
                        found.add(alias.name)
            elif node.module:
                parts = node.module.split(".")
                if parts[0] == PACKAGE_NAME and len(parts) > 1:
                    found.add(parts[1])
    return found


def _edges() -> List[Tuple[str, str]]:
    edges: List[Tuple[str, str]] = []
    for module, path in _module_files().items():
        for target in _imported_modules(path):
            if target in UNLAYERED:
                continue
            edges.append((module, target))
    return edges


def test_every_module_has_a_layer():
    """A new module must be placed in a layer - otherwise it is unchecked."""
    modules = set(_module_files()) - UNLAYERED
    missing = sorted(modules - set(LAYERS))
    assert not missing, f"these modules have no layer: {missing}"
    unknown = sorted(set(LAYERS) - modules)
    assert not unknown, f"these layers do not exist any more: {unknown}"


def test_no_layer_is_skipped():
    """The layers must be consecutive - a gap would hide a dependency."""
    used = sorted(set(LAYERS.values()))
    assert used == list(range(len(used))), f"the layers are not consecutive: {used}"


def test_no_import_crosses_a_layer_upwards():
    """An app module may use the domain, the domain must not use the app."""
    violations = []
    for module, target in _edges():
        source_layer = LAYERS.get(module)
        target_layer = LAYERS.get(target)
        if source_layer is None or target_layer is None:
            continue
        if target_layer > source_layer:
            violations.append(f"{module} (L{source_layer}) -> {target} (L{target_layer})")
    assert not violations, "an import crosses a layer upwards: " + ", ".join(sorted(violations))


def test_the_core_layer_stands_alone():
    """Layer 0 must not depend on anything else of the package."""
    violations = []
    for module, target in _edges():
        if LAYERS.get(module) != 0:
            continue
        if target not in UNLAYERED:
            violations.append(f"{module} -> {target}")
    assert not violations, "the core layer imports: " + ", ".join(sorted(violations))


def test_the_package_has_no_import_cycle():
    """A cycle makes every layer meaningless."""
    graph: Dict[str, Set[str]] = {}
    for module, target in _edges():
        graph.setdefault(module, set()).add(target)

    state: Dict[str, int] = {}

    def visit(node: str, stack: List[str]) -> List[str]:
        state[node] = 1
        for neighbour in sorted(graph.get(node, ())):
            if state.get(neighbour, 0) == 1:
                return stack[stack.index(neighbour):] + [neighbour]
            if state.get(neighbour, 0) == 0:
                found = visit(neighbour, stack + [neighbour])
                if found:
                    return found
        state[node] = 2
        return []

    for module in sorted(graph):
        if state.get(module, 0) == 0:
            cycle = visit(module, [module])
            assert not cycle, "import cycle: " + " -> ".join(cycle)


@pytest.mark.parametrize("module", sorted(LAYERS))
def test_the_layer_of_a_module_is_stable(module):
    """
    The table above is the contract; this test only fails when a module
    disappears, so a rename cannot pass unnoticed.
    """
    path = PACKAGE_DIR / f"{module}.py"
    assert path.exists(), f"{module}.py is gone"

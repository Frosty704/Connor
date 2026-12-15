"""Dependency direction: the core never imports a module package; modules never import each other.

Allowed: anything -> connor.modules (the manager), connor.modules.base, connor.modules.migrate;
a module package -> core code and its own package. Everything else goes through the manager and
the registries (tools, cards, history sources, hub events)."""
from __future__ import annotations

import ast
from pathlib import Path

import connor

ROOT = Path(connor.__file__).parent
SHARED = {"base", "migrate"}


def _module_packages() -> set[str]:
    base = ROOT / "modules"
    return {p.name for p in base.iterdir() if p.is_dir() and (p / "__init__.py").exists() and not p.name.startswith("_")}


def _dotted(path: Path) -> str:
    rel = path.relative_to(ROOT.parent).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
    me = _dotted(path)
    pkg = me if path.name == "__init__.py" else me.rsplit(".", 1)[0]
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = pkg.split(".")
                base = base[:len(base) - (node.level - 1)] if node.level > 1 else base
                mod = ".".join(base + ([node.module] if node.module else []))
            else:
                mod = node.module or ""
            out.append(mod)
            out += [f"{mod}.{a.name}" for a in node.names]
    return out


def _target_module(name: str, pkgs: set[str]) -> str | None:
    parts = name.split(".")
    if len(parts) >= 3 and parts[0] == "connor" and parts[1] == "modules" and parts[2] in pkgs:
        return parts[2]
    return None


def test_core_never_imports_module_packages():
    pkgs = _module_packages()
    bad = []
    for path in ROOT.rglob("*.py"):
        rel = path.relative_to(ROOT).parts
        if rel[0] == "modules" and len(rel) > 1 and rel[1] in pkgs:
            continue                                     # module code: checked below
        for name in _imports(path):
            if _target_module(name, pkgs):
                bad.append(f"{path.relative_to(ROOT)} imports {name}")
    assert not bad, "core code must not import module packages:\n" + "\n".join(bad)


def test_modules_do_not_import_each_other():
    pkgs = _module_packages()
    bad = []
    for mid in pkgs:
        for path in (ROOT / "modules" / mid).rglob("*.py"):
            for name in _imports(path):
                t = _target_module(name, pkgs)
                if t and t != mid:
                    bad.append(f"modules/{mid}/{path.name} imports {name}")
    assert not bad, "modules talk through the hub / registries, not imports:\n" + "\n".join(bad)


def test_shared_names_are_not_packages():
    assert not (SHARED & _module_packages())

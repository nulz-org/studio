"""AST and runtime import-boundary verification helpers for external plugins."""

from __future__ import annotations

import ast
import sys
import zipfile
from typing import TYPE_CHECKING

from nulz_studio_sdk.host_loader import _MAX_ZIP_TOTAL_BYTES, _parse_entrypoint

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_QT_ROOT_MODULES: frozenset[str] = frozenset({"PySide6", "PySide6QtAds", "shiboken6"})


def is_qt_module(module_name: str) -> bool:
    """Return True if ``module_name`` belongs to a forbidden GUI toolkit or Qt UI root."""
    if not module_name:
        return False
    parts = module_name.split(".")
    return parts[0] in _QT_ROOT_MODULES or (
        len(parts) >= 2 and parts[0] == "nulz" and parts[1] == "qt_ui"
    )


def is_forbidden_nulz_module(module_name: str) -> bool:
    """Return True if ``module_name`` imports non-UI ``nulz`` or ``nulz.*`` core internals."""
    if is_qt_module(module_name):
        return False
    return module_name == "nulz" or module_name.startswith("nulz.")


def find_new_qt_modules(pre_modules: set[str]) -> tuple[str, ...]:
    """Return sorted Qt toolkit module names newly loaded into ``sys.modules``."""
    return tuple(
        sorted(name for name in sys.modules if name not in pre_modules and is_qt_module(name))
    )


def _is_type_checking_guard(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _nested_top_level_blocks(node: ast.stmt) -> list[list[ast.stmt]]:
    if isinstance(node, ast.If):
        blocks: list[list[ast.stmt]] = []
        if not _is_type_checking_guard(node.test):
            blocks.append(node.body)
        blocks.append(node.orelse)
        return blocks
    if isinstance(node, (ast.Try, ast.TryStar)):
        return [node.body, node.orelse, *(h.body for h in node.handlers), node.finalbody]
    if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
        return [node.body, node.orelse]
    if isinstance(node, (ast.With, ast.AsyncWith, ast.ClassDef)):
        return [node.body]
    if isinstance(node, ast.Match):
        return [case.body for case in node.cases]
    return []


def find_nulz_imports(tree: ast.Module) -> list[tuple[int, str]]:
    """Collect every ``import nulz`` / ``from nulz.*`` anywhere in ``tree``."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend(
                (node.lineno, alias.name)
                for alias in node.names
                if is_forbidden_nulz_module(alias.name)
            )
        elif (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module is not None
            and is_forbidden_nulz_module(node.module)
        ):
            found.append((node.lineno, node.module))
    found.sort()
    return found


def find_top_level_qt_imports(stmts: list[ast.stmt]) -> list[tuple[int, str]]:
    """Collect module-level Qt toolkit imports (excluding TYPE_CHECKING and function bodies)."""
    found: list[tuple[int, str]] = []
    for node in stmts:
        if isinstance(node, ast.Import):
            found.extend(
                (node.lineno, alias.name) for alias in node.names if is_qt_module(alias.name)
            )
        elif (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module is not None
            and is_qt_module(node.module)
        ):
            found.append((node.lineno, node.module))
        else:
            for block in _nested_top_level_blocks(node):
                found.extend(find_top_level_qt_imports(block))
    return found


def _entrypoint_rel_paths(src: Path, entrypoint: str | None) -> set[str]:
    if src.is_file() and src.suffix.lower() == ".py":
        return {src.name}
    if entrypoint is None or not entrypoint:
        return {"__init__.py"} if src.is_dir() else set()
    _, rel_parts, _ = _parse_entrypoint(entrypoint)
    paths: set[str] = set()
    for idx in range(1, len(rel_parts)):
        paths.add("/".join((*rel_parts[:idx], "__init__.py")))
    leaf = "/".join(rel_parts)
    paths.add(f"{leaf}.py")
    paths.add(f"{leaf}/__init__.py")
    return paths


def _iter_zip_python_sources(src: Path) -> Iterator[tuple[str, bytes]]:
    total_read = 0
    with zipfile.ZipFile(src, "r") as archive:
        for info in sorted(archive.infolist(), key=lambda i: i.filename):
            if info.is_dir():
                continue
            rel = info.filename.replace("\\", "/").lstrip("./")
            parts = [p for p in rel.split("/") if p]
            if not parts or "__pycache__" in parts or not rel.lower().endswith(".py"):
                continue
            raw = archive.read(info)
            total_read += len(raw)
            if total_read > _MAX_ZIP_TOTAL_BYTES:
                break
            yield "/".join(parts), raw


def _iter_dir_python_sources(src: Path) -> Iterator[tuple[str, bytes]]:
    for path in sorted(src.rglob("*.py")):
        if path.is_symlink() or not path.is_file():
            continue
        rel_parts = path.relative_to(src).parts
        if "__pycache__" in rel_parts:
            continue
        yield "/".join(rel_parts), path.read_bytes()


def _iter_plugin_python_sources(src: Path) -> Iterator[tuple[str, bytes]]:
    if src.is_file() and src.suffix.lower() == ".py":
        yield src.name, src.read_bytes()
    elif src.is_file() and src.suffix.lower() == ".zip":
        yield from _iter_zip_python_sources(src)
    elif src.is_dir():
        yield from _iter_dir_python_sources(src)


def scan_plugin_path_imports(
    src: Path,
    *,
    entrypoint: str | None = None,
) -> list[tuple[str, str]]:
    """Scan plugin Python files for forbidden ``nulz.*`` and top-level Qt imports.

    Returns a list of ``(issue_code, message)`` pairs.
    """
    entrypoint_files = _entrypoint_rel_paths(src, entrypoint)
    findings: list[tuple[str, str]] = []
    for rel_path, raw_bytes in _iter_plugin_python_sources(src):
        try:
            tree = ast.parse(raw_bytes, filename=rel_path)
        except SyntaxError as exc:
            findings.append(("syntax_error", f"{rel_path}:{exc.lineno}: {exc.msg}"))
            continue
        for lineno, mod in find_nulz_imports(tree):
            msg = (
                f"{rel_path}:{lineno}: external plugins must import from "
                f"'nulz_studio_sdk', not {mod!r}"
            )
            findings.append(("forbidden_nulz_import", msg))
        if rel_path in entrypoint_files:
            for lineno, mod in find_top_level_qt_imports(tree.body):
                msg = (
                    f"{rel_path}:{lineno}: top-level Qt import {mod!r} violates "
                    "toolkit-free core loading; import Qt lazily inside register_ui()"
                )
                findings.append(("top_level_qt_import", msg))
    return findings


__all__ = [
    "find_new_qt_modules",
    "find_nulz_imports",
    "find_top_level_qt_imports",
    "is_forbidden_nulz_module",
    "is_qt_module",
    "scan_plugin_path_imports",
]

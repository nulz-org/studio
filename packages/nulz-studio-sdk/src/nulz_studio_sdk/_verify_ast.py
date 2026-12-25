"""AST and runtime import-boundary verification helpers for external plugins."""

from __future__ import annotations

import ast
import builtins
import importlib
import importlib.util
import os
import stat
import threading
import zipfile
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from nulz_studio_sdk.host_loader import _MAX_ZIP_TOTAL_BYTES, _parse_entrypoint

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
    from types import ModuleType

_QT_ROOT_MODULES: frozenset[str] = frozenset({"PySide6", "PySide6QtAds", "shiboken6"})
_ZIP_READ_CHUNK_BYTES = 64 * 1024


def is_qt_module(module_name: str) -> bool:
    """Return True if ``module_name`` belongs to a forbidden GUI toolkit or Qt UI root."""
    if not module_name:
        return False
    parts = module_name.split(".")
    return parts[0] in _QT_ROOT_MODULES or (
        len(parts) >= 2 and parts[0] == "nulz" and parts[1] == "qt_ui"
    )


def is_forbidden_nulz_module(
    module_name: str,
    *,
    allow_internal_ui_imports: bool = False,
) -> bool:
    """Return True if ``module_name`` imports ``nulz`` or ``nulz.*`` core internals."""
    if allow_internal_ui_imports and (
        module_name == "nulz.qt_ui" or module_name.startswith("nulz.qt_ui.")
    ):
        return False
    return module_name == "nulz" or module_name.startswith("nulz.")


def path_is_under_roots(raw_path: object, roots: tuple[Path, ...]) -> bool:
    """Return True if ``raw_path`` is a filesystem path located under any root in ``roots``."""
    if not isinstance(raw_path, (str, os.PathLike)):
        return False
    try:
        candidate = Path(os.fspath(raw_path))
    except (TypeError, ValueError):
        return False
    return any(candidate.is_relative_to(root) for root in roots)


def module_belongs_to_roots(mod: object, roots: tuple[Path, ...]) -> bool:
    """Return True if ``mod`` was loaded from a file, package path, or spec inside ``roots``."""
    if path_is_under_roots(getattr(mod, "__file__", None), roots):
        return True
    mod_path = getattr(mod, "__path__", None)
    if mod_path is not None:
        with suppress(TypeError):
            if any(path_is_under_roots(entry, roots) for entry in mod_path):
                return True
    spec = getattr(mod, "__spec__", None)
    if spec is not None:
        if path_is_under_roots(getattr(spec, "origin", None), roots):
            return True
        locs = getattr(spec, "submodule_search_locations", None)
        if locs is not None:
            with suppress(TypeError):
                if any(path_is_under_roots(entry, roots) for entry in locs):
                    return True
    return False


@dataclass
class CoreImportAuditResult:
    """Runtime imports captured on the active thread during ``PluginHost.load_core()``."""

    check_nulz: bool = False
    qt_imports: set[str] = field(default_factory=set)
    nulz_imports: set[str] = field(default_factory=set)

    def record_target(self, target: str) -> None:
        if not target:
            return
        if is_qt_module(target):
            self.qt_imports.add(target)
        elif self.check_nulz and is_forbidden_nulz_module(target, allow_internal_ui_imports=False):
            self.nulz_imports.add(target)


class _AuditThreadLocal(threading.local):
    record: CoreImportAuditResult | None = None


@dataclass
class _AuditHookState:
    count: int = 0
    orig_import: Callable[..., ModuleType] | None = None
    orig_import_module: Callable[[str, str | None], ModuleType] | None = None


_AUDIT_LOCK = threading.Lock()
_AUDIT_TLS = _AuditThreadLocal()
_AUDIT_STATE = _AuditHookState()


def _record_import_call(
    rec: CoreImportAuditResult,
    name: str,
    fromlist: Sequence[str] | None,
    level: int,
) -> None:
    if level != 0 or not name:
        return
    rec.record_target(name)
    if fromlist is not None:
        for item in fromlist:
            if item and item != "*":
                rec.record_target(f"{name}.{item}")


def _make_traced_builtin_import(
    orig_import: Callable[..., ModuleType],
) -> Callable[..., ModuleType]:
    def _traced_builtin_import(
        name: str,
        globals: Mapping[str, object] | None = None,  # noqa: A002
        locals: Mapping[str, object] | None = None,  # noqa: A002
        fromlist: Sequence[str] | None = (),
        level: int = 0,
    ) -> ModuleType:
        rec = _AUDIT_TLS.record
        if rec is not None:
            _record_import_call(rec, name, fromlist, level)
        return orig_import(name, globals, locals, fromlist, level)

    return _traced_builtin_import


def _make_traced_import_module(
    orig_import_module: Callable[[str, str | None], ModuleType],
) -> Callable[[str, str | None], ModuleType]:
    def _traced_import_module(name: str, package: str | None = None) -> ModuleType:
        rec = _AUDIT_TLS.record
        if rec is not None and name:
            resolved = name
            if name.startswith(".") and package is not None and package:
                try:
                    resolved = importlib.util.resolve_name(name, package)
                except (ImportError, ValueError):
                    resolved = name
            if not resolved.startswith("."):
                rec.record_target(resolved)
        return orig_import_module(name, package)

    return _traced_import_module


@contextmanager
def audit_core_imports(*, check_nulz: bool) -> Generator[CoreImportAuditResult, None, None]:
    """Thread-scoped import hook catching Qt (and optional ``nulz.*``) imports during core load.

    Works even when ``PySide6`` or ``nulz.qt_ui`` are already present in ``sys.modules``
    (for example when ``verify_plugin_contract()`` is invoked from the desktop Qt UI).
    """
    result = CoreImportAuditResult(check_nulz=check_nulz)
    prev_record = _AUDIT_TLS.record
    with _AUDIT_LOCK:
        if _AUDIT_STATE.count == 0:
            orig_import = builtins.__import__
            orig_import_module = importlib.import_module
            _AUDIT_STATE.orig_import = orig_import
            _AUDIT_STATE.orig_import_module = orig_import_module
            builtins.__dict__["__import__"] = _make_traced_builtin_import(orig_import)
            importlib.__dict__["import_module"] = _make_traced_import_module(orig_import_module)
        _AUDIT_STATE.count += 1
    _AUDIT_TLS.record = result
    try:
        yield result
    finally:
        _AUDIT_TLS.record = prev_record
        with _AUDIT_LOCK:
            _AUDIT_STATE.count -= 1
            if _AUDIT_STATE.count == 0:
                if _AUDIT_STATE.orig_import is not None:
                    builtins.__dict__["__import__"] = _AUDIT_STATE.orig_import
                if _AUDIT_STATE.orig_import_module is not None:
                    importlib.__dict__["import_module"] = _AUDIT_STATE.orig_import_module
                _AUDIT_STATE.orig_import = None
                _AUDIT_STATE.orig_import_module = None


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


def find_nulz_imports(
    tree: ast.Module,
    *,
    allow_internal_ui_imports: bool = False,
) -> list[tuple[int, str]]:
    """Collect every forbidden ``import nulz`` / ``from nulz.*`` anywhere in ``tree``."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend(
                (node.lineno, alias.name)
                for alias in node.names
                if is_forbidden_nulz_module(
                    alias.name, allow_internal_ui_imports=allow_internal_ui_imports
                )
            )
        elif (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module is not None
            and is_forbidden_nulz_module(
                node.module, allow_internal_ui_imports=allow_internal_ui_imports
            )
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


def _read_zip_member_bounded(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    remaining_budget: int,
) -> bytes:
    if info.file_size > remaining_budget:
        raise ValueError(
            "plugin archive Python sources exceed maximum uncompressed size "
            f"({_MAX_ZIP_TOTAL_BYTES} bytes)"
        )
    chunks: list[bytes] = []
    read_bytes = 0
    with archive.open(info, "r") as fh:
        while True:
            step = min(_ZIP_READ_CHUNK_BYTES, remaining_budget + 1 - read_bytes)
            chunk = fh.read(step)
            if not chunk:
                break
            read_bytes += len(chunk)
            if read_bytes > remaining_budget:
                raise ValueError(
                    "plugin archive Python sources exceed maximum uncompressed size "
                    f"({_MAX_ZIP_TOTAL_BYTES} bytes)"
                )
            chunks.append(chunk)
    return b"".join(chunks)


def _iter_zip_python_sources(src: Path) -> Iterator[tuple[str, bytes]]:
    total_read = 0
    with zipfile.ZipFile(src, "r") as archive:
        for info in sorted(archive.infolist(), key=lambda i: i.filename):
            if info.is_dir() or stat.S_ISDIR(info.external_attr >> 16):
                continue
            rel = info.filename.replace("\\", "/").lstrip("./")
            parts = [p for p in rel.split("/") if p]
            if not parts or "__pycache__" in parts or not rel.lower().endswith(".py"):
                continue
            raw = _read_zip_member_bounded(archive, info, _MAX_ZIP_TOTAL_BYTES - total_read)
            total_read += len(raw)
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
    allow_internal_ui_imports: bool = False,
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
        for lineno, mod in find_nulz_imports(
            tree, allow_internal_ui_imports=allow_internal_ui_imports
        ):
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
    "CoreImportAuditResult",
    "audit_core_imports",
    "find_nulz_imports",
    "find_top_level_qt_imports",
    "is_forbidden_nulz_module",
    "is_qt_module",
    "module_belongs_to_roots",
    "path_is_under_roots",
    "scan_plugin_path_imports",
]

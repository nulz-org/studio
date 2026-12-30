"""Standalone repository hygiene and boundary verification for nulz.

Verifies:
1. Tag-driven version ownership: static ``0.0.0`` placeholder in ``pyproject.toml``
   and valid SemVer ``nulz.__version__``.
2. Single-source brand ownership in ``nulz/brand.py`` and re-export in ``nulz/__init__.py``.
3. Hash-locked packaging requirements via ``nulz/package_locks.py --check``.
4. Zero legacy/vendor-specific tails across core code, tests, scripts, CI, and build config
   (exempting only ``nulz/plugins/plugin-catalog.json`` and ``scripts/check_hygiene.py``).
5. Strict toolkit-free boundary: no Python module in ``nulz/`` outside ``nulz/qt_ui/``
   may import ``PySide6``, ``PySide6QtAds``, or ``shiboken6`` at module top level.
6. Bundled plugin catalog schema, ``release_api_versions`` ordering, and SDK
   capability/API-version consistency.
"""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

ROOT = Path(__file__).resolve().parents[1]
SDK_ROOT = ROOT / "packages/nulz-studio-sdk"
SDK_SRC = SDK_ROOT / "src"
for _path in (str(SDK_SRC), str(ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import nulz_studio_sdk  # noqa: E402

import nulz  # noqa: E402
from nulz import brand, package_locks  # noqa: E402
from nulz import version as nulz_version  # noqa: E402
from scripts import _plugin_catalog_check as plugin_catalog_checker  # noqa: E402
from scripts import check_file_limits as file_limits_checker  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Iterator

SEMVER_RE = nulz_version.SEMVER_RE

REQUIRED_BRAND_CONSTANTS = (
    "PRODUCT_NAME",
    "PRODUCT_SLUG",
    "GITHUB_REPO",
    "BUNDLE_IDENTIFIER",
    "PLUGIN_ENTRYPOINT_GROUP",
    "MCP_DASHBOARD_SERVER_NAME",
)

SCAN_TARGETS = (
    "nulz",
    "packages/nulz-studio-sdk",
    "tests",
    "qt_tests",
    "scripts",
    ".github",
    "Makefile",
    "pyproject.toml",
)

EXEMPT_PATHS = frozenset(
    {
        "nulz/plugins/plugin-catalog.json",
        "scripts/check_hygiene.py",
    }
)

SKIP_DIR_NAMES = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".git",
        ".venv",
        "tmp",
    }
)

BINARY_EXTENSIONS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".ico",
        ".icns",
        ".bin",
        ".rom",
        ".pyc",
        ".pyo",
        ".so",
        ".dylib",
        ".dll",
        ".exe",
        ".zip",
        ".tar",
        ".gz",
    }
)

BANNED_LEGACY_PATTERNS = (
    "vq-can-telemetry",
    "VQ CAN Telemetry",
    "VQCT",
    "vhrev",
    "JK08A",
    "VQ25HR",
    "VQ35HR",
    "VQ37VHR",
    "7mfk",
    "vq_hr",
    "vq_kb",
    "vq_consult",
    "vq_dashboard",
    "vq_workbench",
    "tools.can_dashboard",
    "tools/can_dashboard",
    "tools.hitachi_flasher",
    "tools.version_index",
    "tools.logs",
    "nissan_tcm",
    "nissan_ncs",
    "nisprog",
    "23710",
    "can-telemetry-schema",
    "vq-rom-defs",
    "HitachiSh705x",
)

_BANNED_RE = re.compile(
    "|".join(re.escape(token) for token in BANNED_LEGACY_PATTERNS),
    re.IGNORECASE,
)
_SHA256_HASH_OPTION_RE = re.compile(r"--hash=sha256:[0-9a-f]{64}", re.IGNORECASE)

TOOLKIT_ROOTS = frozenset({"PySide6", "PySide6QtAds", "shiboken6"})
_PEP440_SDK_VERSION_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:(?:a|b|rc)(?:0|[1-9][0-9]*))?$"
)


def check_version_parity() -> list[str]:
    problems: list[str] = []
    pyproject_path = ROOT / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    pyproject_version = str(data.get("project", {}).get("version", "")).strip()
    package_version = str(getattr(nulz, "__version__", "")).strip()

    expected_placeholder = nulz_version.DEFAULT_DEV_VERSION
    if pyproject_version != expected_placeholder:
        problems.append(
            f"pyproject.toml [project].version must be static placeholder "
            f"{expected_placeholder!r} for tag-driven releases, found {pyproject_version!r}"
        )

    if not package_version:
        problems.append("nulz/__init__.py is missing __version__")
    elif nulz_version.normalize_semver(package_version) != package_version:
        problems.append(f"nulz/__init__.py __version__ is not valid SemVer: {package_version!r}")

    return problems


def _assigned_module_names(tree: ast.Module) -> set[str]:
    assigned: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            assigned.update(target.id for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            assigned.add(node.target.id)
    return assigned


def check_brand_ownership() -> list[str]:
    problems: list[str] = []
    brand_path = ROOT / "nulz/brand.py"
    if not brand_path.is_file():
        return ["missing single-source brand owner: nulz/brand.py"]

    tree = ast.parse(brand_path.read_text(encoding="utf-8"), filename=str(brand_path))
    assigned_in_brand = _assigned_module_names(tree)

    for name in REQUIRED_BRAND_CONSTANTS:
        if name not in assigned_in_brand:
            problems.append(f"nulz/brand.py does not define {name}")
            continue
        brand_value = getattr(brand, name, None)
        if not isinstance(brand_value, str) or not brand_value.strip():
            problems.append(f"nulz/brand.py {name} must be a non-empty string")
            continue
        exported_value = getattr(nulz, name, None)
        if exported_value != brand_value:
            problems.append(
                f"nulz/__init__.py {name}={exported_value!r} does not match "
                f"nulz/brand.py {brand_value!r}"
            )
    return problems


def check_package_locks() -> list[str]:
    try:
        python = package_locks.python_version(ROOT)
        problems = package_locks.check_locks(python)
    except (OSError, ValueError, KeyError) as exc:
        return [f"package locks: {exc}"]
    return [f"package locks: {problem}" for problem in problems]


def _iter_scan_files() -> Iterator[Path]:
    for rel in SCAN_TARGETS:
        target = ROOT / rel
        if not target.exists():
            continue
        if target.is_file():
            yield target
            continue
        for path in sorted(target.rglob("*")):
            if any(part in SKIP_DIR_NAMES for part in path.relative_to(ROOT).parts):
                continue
            if path.is_file():
                yield path


def check_legacy_tails() -> list[str]:
    problems: list[str] = []
    for path in _iter_scan_files():
        rel = path.relative_to(ROOT).as_posix()
        if rel in EXEMPT_PATHS:
            continue
        if path.suffix.lower() in BINARY_EXTENSIONS:
            continue
        try:
            raw = path.read_bytes()
        except OSError as exc:
            problems.append(f"unreadable file {rel}: {exc}")
            continue
        if b"\x00" in raw:
            continue
        text = raw.decode("utf-8", errors="replace")
        is_lock_file = path.suffix.lower() == ".lock"
        for lineno, line in enumerate(text.splitlines(), start=1):
            candidate = _SHA256_HASH_OPTION_RE.sub("", line) if is_lock_file else line
            match = _BANNED_RE.search(candidate)
            if match is not None:
                problems.append(f"legacy/vendor token {match.group(0)!r} in {rel}:{lineno}")
    return problems


def _is_type_checking_guard(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _nested_stmt_blocks(node: ast.stmt) -> list[list[ast.stmt]]:
    if isinstance(node, ast.If):
        blocks: list[list[ast.stmt]] = []
        if not _is_type_checking_guard(node.test):
            blocks.append(node.body)
        blocks.append(node.orelse)
        return blocks
    if isinstance(node, (ast.Try, ast.TryStar)):
        return [node.body, node.orelse, *(h.body for h in node.handlers), node.finalbody]
    if isinstance(node, (ast.For, ast.While)):
        return [node.body, node.orelse]
    if isinstance(node, (ast.With, ast.ClassDef)):
        return [node.body]
    if isinstance(node, ast.Match):
        return [case.body for case in node.cases]
    return []


def _is_forbidden_toolkit_module(module: str, *, level: int = 0, rel_dir_depth: int = 0) -> bool:
    if not module:
        return False
    if level == 0:
        parts = module.split(".")
        return parts[0] in TOOLKIT_ROOTS or (
            len(parts) >= 2 and parts[0] == "nulz" and parts[1] == "qt_ui"
        )
    # Relative import resolving to nulz.qt_ui (e.g. `from .qt_ui import ...` inside nulz/).
    return level == rel_dir_depth + 1 and module.split(".", 1)[0] == "qt_ui"


def _top_level_toolkit_imports(
    stmts: list[ast.stmt], *, rel_dir_depth: int = 0
) -> list[tuple[int, str]]:
    """Collect module-level imports of Qt toolkit packages (excluding TYPE_CHECKING blocks)."""
    found: list[tuple[int, str]] = []
    for node in stmts:
        if isinstance(node, ast.Import):
            found.extend(
                (node.lineno, alias.name)
                for alias in node.names
                if _is_forbidden_toolkit_module(alias.name)
            )
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if _is_forbidden_toolkit_module(module, level=node.level, rel_dir_depth=rel_dir_depth):
                found.append((node.lineno, f"{'.' * node.level}{module}"))
            elif node.level == rel_dir_depth + 1 and not module:
                found.extend(
                    (node.lineno, f"{'.' * node.level}{alias.name}")
                    for alias in node.names
                    if alias.name == "qt_ui"
                )
        else:
            for block in _nested_stmt_blocks(node):
                found.extend(_top_level_toolkit_imports(block, rel_dir_depth=rel_dir_depth))
    return found


def check_toolkit_free_boundary() -> list[str]:
    problems: list[str] = []
    scan_roots = (
        (ROOT / "nulz", True),
        (SDK_SRC, False),
    )
    for scan_dir, skip_qt_ui in scan_roots:
        if not scan_dir.is_dir():
            continue
        for path in sorted(scan_dir.rglob("*.py")):
            rel_path = path.relative_to(ROOT)
            if any(part in SKIP_DIR_NAMES for part in rel_path.parts):
                continue
            if path.is_symlink() or not path.is_file():
                continue
            rel_sub = path.relative_to(scan_dir)
            if skip_qt_ui and rel_sub.parts and rel_sub.parts[0] == "qt_ui":
                continue
            rel = rel_path.as_posix()
            try:
                tree = ast.parse(path.read_bytes(), filename=rel)
            except (OSError, ValueError) as exc:
                problems.append(f"unreadable file {rel}: {exc}")
                continue
            except SyntaxError as exc:
                problems.append(f"syntax error in {rel}:{exc.lineno}: {exc.msg}")
                continue
            rel_dir_depth = len(rel_sub.parts) - 1 if skip_qt_ui else -1
            for lineno, module in _top_level_toolkit_imports(
                tree.body, rel_dir_depth=rel_dir_depth
            ):
                problems.append(
                    f"toolkit-free boundary violation: {rel}:{lineno} "
                    f"imports {module!r} at module top level"
                )
    return problems


def _check_sdk_version_parity() -> list[str]:
    sdk_pyproject = SDK_ROOT / "pyproject.toml"
    if not sdk_pyproject.is_file():
        return ["missing packages/nulz-studio-sdk/pyproject.toml"]
    data = tomllib.loads(sdk_pyproject.read_text(encoding="utf-8"))
    sdk_version = str(data.get("project", {}).get("version", "")).strip()
    if not sdk_version or _PEP440_SDK_VERSION_RE.fullmatch(sdk_version) is None:
        return [
            (
                "packages/nulz-studio-sdk/pyproject.toml [project].version "
                f"must be canonical PEP 440 (e.g. 1.0.0 or 1.0.0rc1), found {sdk_version!r}"
            )
        ]
    problems: list[str] = []
    runtime_ver = str(getattr(nulz_studio_sdk, "__version__", "")).strip()
    if runtime_ver != sdk_version:
        problems.append(
            f"nulz_studio_sdk.__version__ ({runtime_ver!r}) does not match "
            f"packages/nulz-studio-sdk/pyproject.toml ({sdk_version!r})"
        )
    major_minor = ".".join(sdk_version.split(".", 2)[:2])
    api_ver = str(getattr(nulz_studio_sdk, "PLUGIN_API_VERSION", "")).strip()
    if api_ver != major_minor:
        problems.append(
            f"nulz_studio_sdk.PLUGIN_API_VERSION ({api_ver!r}) does not match "
            f"SDK major.minor ({major_minor!r})"
        )
    return problems


def _sdk_file_nulz_imports(rel: str, tree: ast.Module) -> list[str]:
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend(
                f"SDK boundary violation: {rel}:{node.lineno} imports {alias.name!r}"
                for alias in node.names
                if alias.name == "nulz" or alias.name.startswith("nulz.")
            )
        elif (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module is not None
            and (node.module == "nulz" or node.module.startswith("nulz."))
        ):
            found.append(f"SDK boundary violation: {rel}:{node.lineno} imports {node.module!r}")
    return found


def check_sdk_boundaries() -> list[str]:
    problems = _check_sdk_version_parity()
    for path in sorted(SDK_SRC.rglob("*.py")):
        rel_path = path.relative_to(ROOT)
        if any(part in SKIP_DIR_NAMES for part in rel_path.parts):
            continue
        if path.is_symlink() or not path.is_file():
            continue
        rel = rel_path.as_posix()
        try:
            tree = ast.parse(path.read_bytes(), filename=rel)
        except (OSError, ValueError) as exc:
            problems.append(f"unreadable file {rel}: {exc}")
            continue
        except SyntaxError as exc:
            problems.append(f"syntax error in {rel}:{exc.lineno}: {exc.msg}")
            continue
        problems.extend(_sdk_file_nulz_imports(rel, tree))
    return problems


def check_plugin_catalog(root: Path = ROOT) -> list[str]:
    catalog_path = root / "nulz/plugins/plugin-catalog.json"
    return [
        f"plugin catalog: {problem}"
        for problem in plugin_catalog_checker.check_plugin_catalog_file(catalog_path)
    ]


def check_file_limits(root: Path = ROOT) -> list[str]:
    try:
        config = file_limits_checker.load_config(root / "pyproject.toml")
        violations = file_limits_checker.check_files(root, config)
    except (OSError, TypeError, ValueError) as exc:
        return [f"file limits: {exc}"]
    return [f"file limits: {line}" for line in file_limits_checker.format_violations(violations)]


def run_all_checks() -> list[str]:
    problems: list[str] = []
    problems.extend(check_version_parity())
    problems.extend(check_brand_ownership())
    problems.extend(check_package_locks())
    problems.extend(check_legacy_tails())
    problems.extend(check_toolkit_free_boundary())
    problems.extend(check_sdk_boundaries())
    problems.extend(check_plugin_catalog())
    problems.extend(check_file_limits())
    return problems


def main() -> int:
    problems = run_all_checks()
    if problems:
        for problem in problems:
            print(f"hygiene: {problem}", file=sys.stderr)
        print(f"hygiene: FAILED ({len(problems)} issue(s))", file=sys.stderr)
        return 1
    print(
        f"hygiene: PASS (version={nulz.__version__}, sdk={nulz_studio_sdk.__version__}, "
        f"product={brand.PRODUCT_NAME}, locks=ok, legacy=clean, "
        "toolkit-free=ok, sdk-boundaries=ok, plugin-catalog=ok, file-limits=ok)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

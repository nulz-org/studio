"""Generate and check the hash-locked dependency sets of nulz desktop packages.

Each target resolves its declared requirement file for one platform and the
project Python into a lock that pins every distribution with its hashes. The
installers and the macOS build install a lock with ``--require-hashes`` and
``--no-deps``, so they resolve nothing beyond it. ``uptime``, which the ``pcan``
extra of python-can requires, is published only as a source distribution.
A target names it among its source builds and installs every other entry as
a wheel; its bootstrap distributions are installed first, so the pinned
setuptools builds it without build isolation.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
import tomllib
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WRITE_COMMAND = "python nulz/package_locks.py --write"
MACOSX_DEPLOYMENT_TARGET = "14.0"
QT_REQUIREMENTS = "nulz/requirements-qt.txt"
QT_PACKAGES = ("pyside6-essentials", "pyside6-qtads", "shiboken6")
FORBIDDEN_PACKAGES = frozenset(
    {
        "numpy",
        "pyqtgraph",
        "pyside6",
        "pyside6-addons",
    }
)

_REQUIRES_PYTHON_RE = re.compile(r">=(\d+\.\d+)")


def python_version(root: Path = ROOT) -> str:
    """Read the target Python major.minor version from ``pyproject.toml``."""
    pyproject = Path(root) / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    spec = str(data.get("project", {}).get("requires-python", "")).strip()
    match = _REQUIRES_PYTHON_RE.search(spec)
    if match is None:
        raise ValueError(
            f"{pyproject} does not declare a >=X.Y requires-python constraint: {spec!r}"
        )
    return str(match.group(1))


def requirement_pin(path: str | Path, package: str, *, root: Path = ROOT) -> str:
    """Read one exact ``package==version`` pin from a requirements file."""
    req_path = Path(path)
    if not req_path.is_absolute():
        req_path = Path(root) / req_path
    pins = declared_pins(req_path.read_text(encoding="utf-8"))
    key = normalize(package)
    if key not in pins:
        raise ValueError(f"{path} does not declare an exact pin for {package!r}")
    return pins[key]


@dataclass(frozen=True)
class LockTarget:
    name: str
    requirements: str
    lock: str
    platform: str
    bootstrap: tuple[str, ...]
    sources: tuple[str, ...]


TARGETS = (
    LockTarget(
        "windows",
        "nulz/requirements-windows.txt",
        "nulz/requirements-windows.lock",
        "x86_64-pc-windows-msvc",
        ("setuptools",),
        ("uptime",),
    ),
    LockTarget(
        "macos",
        "nulz/requirements-macos.txt",
        "nulz/requirements-macos.lock",
        "aarch64-apple-darwin",
        (),
        ("uptime",),
    ),
    LockTarget(
        "macos-build",
        "nulz/requirements-macos-build.txt",
        "nulz/requirements-macos-build.lock",
        "aarch64-apple-darwin",
        ("setuptools",),
        ("uptime",),
    ),
    LockTarget(
        "qt-test-linux",
        QT_REQUIREMENTS,
        "nulz/requirements-qt-test-linux.lock",
        "x86_64-manylinux_2_34",
        (),
        (),
    ),
)
TARGET_BY_NAME = {target.name: target for target in TARGETS}

_PIN_RE = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==(?P<version>[^\s;]+)$")
_DIRECT_WHEEL_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*@\s*(?P<url>https://\S+\.whl)$"
)
_HASH_RE = re.compile(r"^--hash=sha256:[0-9a-f]{64}$")
_COMMENT_RE = re.compile(r"(?:^|\s)#.*$")


@dataclass(frozen=True)
class LockEntry:
    name: str
    version: str
    hashes: tuple[str, ...]
    text: str


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _logical_lines(text: str) -> Iterator[str]:
    """Yield requirement lines with continuations joined and comments dropped."""
    pending: list[str] = []
    for raw in text.splitlines():
        line = _COMMENT_RE.sub("", raw).strip()
        continued = line.endswith("\\")
        if continued:
            line = line[:-1].strip()
        if line:
            pending.append(line)
        if not continued and pending:
            yield " ".join(pending)
            pending = []
    if pending:
        yield " ".join(pending)


def _match_pin(requirement: str) -> tuple[str, str] | None:
    match = _PIN_RE.match(requirement)
    if match is not None:
        return normalize(str(match["name"])), str(match["version"])
    wheel_match = _DIRECT_WHEEL_RE.match(requirement)
    if wheel_match is not None:
        return normalize(str(wheel_match["name"])), f"@ {wheel_match['url']}"
    return None


def declared_pins(text: str) -> dict[str, str]:
    """Return exact `name==version` or `name @ https://...whl` pins by normalized name."""
    pins = {}
    for line in _logical_lines(text):
        parsed = _match_pin(line)
        if parsed is None:
            raise ValueError(f"requirement is not an exact pin: {line!r}")
        name, version = parsed
        if name in pins:
            raise ValueError(f"requirement {name} is declared twice")
        pins[name] = version
    return pins


def parse_lock(text: str) -> dict[str, LockEntry]:
    """Return the entries of a lock by normalized name."""
    entries = {}
    for line in _logical_lines(text):
        tokens = line.split()
        first_opt = next((i for i, tok in enumerate(tokens) if tok.startswith("--")), len(tokens))
        requirement = " ".join(tokens[:first_opt])
        options = tokens[first_opt:]
        parsed = _match_pin(requirement)
        if parsed is None:
            raise ValueError(f"lock entry is not an exact pin: {requirement!r}")
        if not options or not all(_HASH_RE.match(option) for option in options):
            raise ValueError(f"lock entry {requirement} lacks sha256 hashes")
        name, version = parsed
        if name in entries:
            raise ValueError(f"lock entry {name} appears twice")
        hashes = tuple(option.removeprefix("--hash=") for option in options)
        entries[name] = LockEntry(
            name,
            version,
            hashes,
            " \\\n    ".join((requirement, *options)) + "\n",
        )
    return entries


def expected_installed_version(entry: LockEntry) -> str:
    """Return the distribution version installed by ``entry``.

    For standard ``name==version`` pins this is ``entry.version``. For direct
    HTTPS wheel pins (``@ https://.../<dist>-<version>-<tags>.whl``), extracts
    and validates ``<version>`` from the PEP 427 wheel filename.
    """
    if not entry.version.startswith("@ "):
        return entry.version
    url = entry.version[2:].strip()
    filename = urllib.parse.unquote(Path(urllib.parse.urlsplit(url).path).name)
    if not filename.endswith(".whl"):
        raise ValueError(f"direct lock entry for {entry.name} does not end with .whl: {url!r}")
    parts = filename[:-4].split("-")
    if len(parts) not in (5, 6):
        raise ValueError(f"invalid PEP 427 wheel filename for {entry.name}: {filename!r}")
    dist_name, wheel_version = parts[0], parts[1]
    if normalize(dist_name) != entry.name or not wheel_version:
        raise ValueError(f"wheel filename {filename!r} does not match package {entry.name!r}")
    return wheel_version


def header(target: LockTarget, requirements_text: str, python: str) -> str:
    digest = hashlib.sha256(requirements_text.encode("utf-8")).hexdigest()
    return (
        f"# Generated by `{WRITE_COMMAND}`; do not edit.\n"
        f"# target={target.name} platform={target.platform} python={python}\n"
        f"# requirements={target.requirements} sha256={digest}\n"
    )


def _check_forbidden_packages(
    target: LockTarget,
    pins: dict[str, str],
    entries: dict[str, LockEntry],
) -> list[str]:
    problems: list[str] = []
    for name in sorted(FORBIDDEN_PACKAGES):
        if name in pins:
            problems.append(f"{target.requirements} declares forbidden package {name}")
        if name in entries:
            problems.append(f"{target.lock} locks forbidden package {name}")
    return problems


def check_lock(
    target: LockTarget, requirements_text: str, lock_text: str, python: str
) -> list[str]:
    """Return the problems of a lock against its declared requirements."""
    expected = header(target, requirements_text, python)
    if not lock_text.startswith(expected):
        return [
            (
                f"{target.lock} was not generated for the current "
                f"{target.requirements}, platform {target.platform}, and "
                f"Python {python}; run {WRITE_COMMAND}"
            )
        ]
    try:
        pins = declared_pins(requirements_text)
        entries = parse_lock(lock_text)
    except ValueError as error:
        return [f"{target.lock}: {error}"]
    problems: list[str] = []
    for name, version in pins.items():
        entry = entries.get(name)
        if entry is None:
            problems.append(f"{target.lock} does not lock {name}")
        elif entry.version != version:
            problems.append(
                f"{target.lock} locks {name} {entry.version}, "
                f"{target.requirements} declares {version}"
            )
    problems.extend(
        f"{target.requirements} does not declare bootstrap {name}"
        for name in target.bootstrap
        if name not in pins
    )
    problems.extend(
        f"{target.lock} does not lock source build {name}"
        for name in target.sources
        if name not in entries
    )
    for entry in entries.values():
        if entry.version.startswith("@ "):
            try:
                expected_installed_version(entry)
            except ValueError as error:
                problems.append(f"{target.lock}: {error}")
    problems.extend(_check_forbidden_packages(target, pins, entries))
    return problems


def _check_target_qt_pins(
    path: str,
    text: str,
    qt_pins: dict[str, str],
) -> list[str]:
    try:
        pins = declared_pins(text)
    except ValueError as error:
        return [f"{path}: {error}"]
    problems: list[str] = []
    for name in QT_PACKAGES:
        expected = qt_pins[name]
        actual = pins.get(name)
        if actual is None:
            problems.append(f"{path} does not declare {name}=={expected} from {QT_REQUIREMENTS}")
        elif actual != expected:
            problems.append(
                f"{path} declares {name}=={actual}, {QT_REQUIREMENTS} declares {expected}"
            )
    return problems


def check_qt_parity(requirements_by_path: dict[str, str], qt_requirements_text: str) -> list[str]:
    """Require every target to match the shared Qt runtime pins exactly."""
    try:
        qt_pins = declared_pins(qt_requirements_text)
    except ValueError as error:
        return [f"{QT_REQUIREMENTS}: {error}"]
    problems = [
        f"{QT_REQUIREMENTS} declares forbidden package {name}"
        for name in sorted(FORBIDDEN_PACKAGES)
        if name in qt_pins
    ]
    problems.extend(
        f"{QT_REQUIREMENTS} does not declare {name}" for name in QT_PACKAGES if name not in qt_pins
    )
    if problems:
        return problems
    for path, text in requirements_by_path.items():
        if path != QT_REQUIREMENTS:
            problems.extend(_check_target_qt_pins(path, text, qt_pins))
    return problems


_PEP508_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _extract_pep508_name(spec: str) -> str:
    match = _PEP508_NAME_RE.match(spec)
    return normalize(match.group(1)) if match is not None else ""


def _check_uv_lock_forbidden_packages(uv_lock_text: str) -> list[str]:
    problems: list[str] = []
    lock_data = tomllib.loads(uv_lock_text)
    seen_lock: set[str] = set()
    for pkg in lock_data.get("package", []):
        if not isinstance(pkg, dict):
            continue
        pkg_name = normalize(str(pkg.get("name", "")))
        if pkg_name in FORBIDDEN_PACKAGES and pkg_name not in seen_lock:
            seen_lock.add(pkg_name)
            problems.append(f"uv.lock locks forbidden package {pkg_name}")
    return problems


def _iter_pyproject_dep_groups(data: dict[str, object]) -> Iterator[tuple[str, list[str]]]:
    project = data.get("project")
    if isinstance(project, dict):
        deps = project.get("dependencies")
        if isinstance(deps, list):
            yield ("pyproject.toml [project.dependencies]", [x for x in deps if isinstance(x, str)])
        opt = project.get("optional-dependencies")
        if isinstance(opt, dict):
            for opt_name, opt_deps in opt.items():
                if isinstance(opt_deps, list):
                    yield (
                        f"pyproject.toml [project.optional-dependencies.{opt_name}]",
                        [x for x in opt_deps if isinstance(x, str)],
                    )
    dep_groups = data.get("dependency-groups")
    if isinstance(dep_groups, dict):
        for grp_name, grp_deps in dep_groups.items():
            if isinstance(grp_deps, list):
                yield (
                    f"pyproject.toml [dependency-groups.{grp_name}]",
                    [x for x in grp_deps if isinstance(x, str)],
                )


def check_project_forbidden_packages(
    pyproject_text: str, uv_lock_text: str | None = None
) -> list[str]:
    """Ensure forbidden packages are absent from ``pyproject.toml`` and ``uv.lock``."""
    problems: list[str] = []
    data = tomllib.loads(pyproject_text)
    for label, specs in _iter_pyproject_dep_groups(data):
        for raw_spec in specs:
            pkg_name = _extract_pep508_name(raw_spec)
            if pkg_name in FORBIDDEN_PACKAGES:
                problems.append(f"{label} declares forbidden package {pkg_name}")
    if uv_lock_text is not None:
        problems.extend(_check_uv_lock_forbidden_packages(uv_lock_text))
    return problems


def check_locks(python: str) -> list[str]:
    """Return the problems of every tracked lock against its requirements."""
    problems = []
    requirements_by_path: dict[str, str] = {}
    for target in TARGETS:
        req_text = _read(target.requirements)
        requirements_by_path[target.requirements] = req_text
        problems.extend(check_lock(target, req_text, _read(target.lock), python))
    qt_text = requirements_by_path.get(QT_REQUIREMENTS) or _read(QT_REQUIREMENTS)
    problems.extend(check_qt_parity(requirements_by_path, qt_text))
    uv_lock_text = _read("uv.lock") if (ROOT / "uv.lock").is_file() else None
    problems.extend(check_project_forbidden_packages(_read("pyproject.toml"), uv_lock_text))
    return problems


def bootstrap_text(target: LockTarget, lock_text: str) -> str:
    """Return the lock entries that a target installs before the lock."""
    entries = parse_lock(lock_text)
    return "".join(entries[normalize(name)].text for name in target.bootstrap)


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def compile_command(target: LockTarget, python: str) -> list[str]:
    return [
        "uv",
        "pip",
        "compile",
        "--no-config",
        "--quiet",
        "--no-header",
        "--generate-hashes",
        "--python-version",
        python,
        "--python-platform",
        target.platform,
        target.requirements,
    ]


def compile_env(target: LockTarget, base_env: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    if "darwin" in target.platform:
        env["MACOSX_DEPLOYMENT_TARGET"] = MACOSX_DEPLOYMENT_TARGET
    return env


def write_lock(target: LockTarget, python: str) -> None:
    resolved = subprocess.run(  # noqa: S603
        compile_command(target, python),
        cwd=ROOT,
        env=compile_env(target),
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    requirements_text = _read(target.requirements)
    (ROOT / target.lock).write_text(
        header(target, requirements_text, python) + resolved,
        encoding="utf-8",
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--write",
        action="store_true",
        help="resolve every target from the package index and rewrite its lock",
    )
    mode.add_argument(
        "--check",
        action="store_true",
        help="check every lock against its requirements without the package index",
    )
    mode.add_argument(
        "--bootstrap",
        choices=sorted(TARGET_BY_NAME),
        help="print the bootstrap entries of a target lock",
    )
    args = parser.parse_args(argv)
    python = python_version()
    if args.write:
        for target in TARGETS:
            write_lock(target, python)
            sys.stdout.write(f"wrote {target.lock}\n")
        return 0
    if args.check:
        problems = check_locks(python)
        for problem in problems:
            sys.stderr.write(f"package locks: {problem}\n")
        if problems:
            return 1
        sys.stdout.write("package locks: every lock follows its requirements\n")
        return 0
    target = TARGET_BY_NAME[args.bootstrap]
    sys.stdout.write(bootstrap_text(target, _read(target.lock)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

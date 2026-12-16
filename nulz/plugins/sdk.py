"""Public Plugin API v1 SDK helpers: contract verification and safe package install/uninstall."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shutil
import tempfile
import tomllib
from typing import Any, Literal, Mapping
import zipfile

from tools.can_dashboard.plugins.api import (
    PLUGIN_API_VERSION,
    PluginManifest,
    is_api_compatible,
)
from tools.can_dashboard.plugins.host import (
    _MAX_MANIFEST_BYTES,
    PluginHost,
    _validate_manifest_toml,
    _validate_zip_members,
)

SDK_CONTRACT_VERSION = PLUGIN_API_VERSION

_CAPABILITY_OWNED_KEYS: Mapping[str, tuple[str, ...]] = {
    "transport": ("transport",),
    "protocol": ("protocol",),
    "rom_format": ("rom_format",),
    "checksum": ("checksum",),
    "log_format": ("log_format",),
    "diagnostics": ("diagnostics",),
    "preset": ("preset",),
    "event_rule": ("event_rule",),
    "axis_binding": ("axis_binding",),
    "mcp_extension": ("mcp_extension",),
    "flasher": ("flasher",),
    "live_tuning": ("live_tuning",),
    "widget": ("widget",),
    "dock": ("dock",),
    "menu": ("menu",),
    "toolbar_item": ("toolbar_item",),
    "status_pill": ("status_pill",),
    "settings_section": ("settings_section",),
}

_UI_CAPABILITIES: frozenset[str] = frozenset(
    {"widget", "dock", "menu", "toolbar_item", "status_pill", "settings_section"}
)


@dataclass(frozen=True)
class ContractIssue:
    """One error or warning produced by ``verify_plugin_contract``."""

    severity: Literal["error", "warning"]
    code: str
    message: str


@dataclass(frozen=True)
class ContractReport:
    """Result of verifying a plugin instance, directory, or ``.zip`` against Plugin API v1."""

    plugin_id: str
    manifest: PluginManifest | None
    passed: bool
    issues: tuple[ContractIssue, ...]
    owned_capabilities: dict[str, tuple[str, ...]]

    @property
    def errors(self) -> tuple[ContractIssue, ...]:
        return tuple(i for i in self.issues if i.severity == "error")

    @property
    def warnings(self) -> tuple[ContractIssue, ...]:
        return tuple(i for i in self.issues if i.severity == "warning")


def inspect_plugin_package(source: Path | str) -> tuple[PluginManifest, str]:
    """Validate a plugin ``.zip`` archive or directory and return ``(manifest, entrypoint)``.

    Raises ``FileNotFoundError`` or ``ValueError`` when the package layout, archive
    members, or ``plugin.toml`` manifest violate Plugin API v1 rules.
    """
    src = Path(source).resolve()
    if not src.exists():
        raise FileNotFoundError(f"plugin package does not exist: {src}")

    if src.is_file():
        if src.suffix.lower() != ".zip":
            raise ValueError(
                f"unsupported plugin package file {src.name!r}; expected a .zip archive or directory"
            )
        with zipfile.ZipFile(src, "r") as archive:
            _validate_zip_members(archive)
            if "plugin.toml" not in archive.namelist():
                raise ValueError("plugin .zip archive is missing top-level plugin.toml")
            info = archive.getinfo("plugin.toml")
            if info.file_size > _MAX_MANIFEST_BYTES:
                raise ValueError("plugin.toml exceeds maximum manifest size")
            raw = tomllib.loads(archive.read("plugin.toml").decode("utf-8"))
        return _validate_manifest_toml(raw, source=f"zip:{src.name}")

    if src.is_dir():
        toml_path = src / "plugin.toml"
        if not toml_path.is_file():
            raise ValueError(f"plugin directory {src.name!r} is missing plugin.toml")
        if toml_path.stat().st_size > _MAX_MANIFEST_BYTES:
            raise ValueError("plugin.toml exceeds maximum manifest size")
        raw = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        return _validate_manifest_toml(raw, source=f"dir:{src.name}")

    raise ValueError(f"unsupported plugin package path: {src}")


def install_plugin_package(
    source: Path | str,
    target_dir: Path | str,
    *,
    overwrite: bool = False,
    api_version: str = PLUGIN_API_VERSION,
) -> tuple[Path, PluginManifest]:
    """Validate and atomically install a ``.zip`` or directory plugin into ``target_dir``.

    Returns ``(installed_path, manifest)``.
    """
    src = Path(source).resolve()
    manifest, _entrypoint = inspect_plugin_package(src)
    if not is_api_compatible(manifest.api_version, api_version):
        raise ValueError(
            f"plugin {manifest.plugin_id!r} requires Plugin API {manifest.api_version}, "
            f"incompatible with host API {api_version}"
        )

    dest_root = Path(target_dir).resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    if src.is_file():
        dest_path = (dest_root / f"{manifest.plugin_id}.zip").resolve()
    else:
        dest_path = (dest_root / manifest.plugin_id).resolve()

    if dest_path.parent != dest_root:
        raise ValueError(f"unsafe destination path derived from plugin_id {manifest.plugin_id!r}")

    if dest_path == src:
        return dest_path, manifest

    if dest_path.exists() and not overwrite:
        raise FileExistsError(
            f"plugin {manifest.plugin_id!r} is already installed at {dest_path}"
        )

    if src.is_file():
        fd, tmp_name = tempfile.mkstemp(prefix=".plugin_install_", suffix=".zip", dir=dest_root)
        tmp_path = Path(tmp_name)
        try:
            with open(fd, "wb") as out_fh, src.open("rb") as in_fh:
                shutil.copyfileobj(in_fh, out_fh)
            tmp_path.replace(dest_path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        return dest_path, manifest

    tmp_dir = Path(tempfile.mkdtemp(prefix=".plugin_install_", dir=dest_root))
    staged = tmp_dir / manifest.plugin_id
    backup_dir: Path | None = None
    try:
        shutil.copytree(src, staged, symlinks=False, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        if dest_path.exists():
            backup_dir = dest_root / f".plugin_backup_{manifest.plugin_id}_{tmp_dir.name}"
            dest_path.rename(backup_dir)
        staged.rename(dest_path)
        if backup_dir is not None and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)
    except BaseException:
        if backup_dir is not None and backup_dir.exists() and not dest_path.exists():
            backup_dir.rename(dest_path)
        raise
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return dest_path, manifest


def uninstall_plugin_package(source_path: Path | str, plugins_dir: Path | str) -> bool:
    """Safely delete an installed plugin strictly inside ``plugins_dir``."""
    root = Path(plugins_dir).resolve()
    target = Path(source_path).resolve()
    if target == root:
        return False
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError(
            f"refusing to remove plugin path outside managed plugins directory: {target}"
        ) from exc
    if not target.exists():
        return False
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()
    return True


def _registry_counts(host: PluginHost) -> dict[str, int]:
    return {
        "transport": len(host.transports.providers()),
        "protocol": len(host.protocols.providers()),
        "rom_format": len(host.rom_formats.providers()),
        "checksum": len(host.checksums.providers()),
        "log_format": len(host.log_formats.all()),
        "diagnostics": len(host.diagnostics.providers()),
        "preset": len(host.presets.providers()),
        "event_rule": len(host.event_rules.providers()),
        "axis_binding": len(host.axis_bindings.all()),
        "mcp_extension": len(host.mcp_extensions.providers()),
        "flasher": len(host.flash_providers.providers()),
        "live_tuning": len(host.live_tuning_providers.providers()),
        "widget": len(host.widgets.all()),
        "dock": len(host.docks.all()),
        "menu": sum(len(m.items) for m in host.menus.menus()),
        "toolbar_item": len(host.toolbar_items.all()),
        "status_pill": len(host.status_pills.all()),
        "settings_section": len(host.settings_sections.all()),
    }


def verify_plugin_contract(
    plugin_or_path: Any | Path | str,
    *,
    api_version: str = PLUGIN_API_VERSION,
) -> ContractReport:
    """Verify a plugin instance, directory, or ``.zip`` against the frozen Plugin API v1 contract.

    Checks:
    1. Package structure and ``plugin.toml`` manifest (when given a path).
    2. API compatibility with ``api_version``.
    3. Clean ``register_core(ctx)`` execution in an isolated ``PluginHost``.
    4. Idempotent second ``load_core()`` call.
    5. Declared vs. registered capability consistency (warnings for missing core capabilities).
    6. Clean ``unload_plugin()`` teardown leaving zero leaked entries across all registries.
    """
    issues: list[ContractIssue] = []
    host = PluginHost(api_version=api_version)
    baseline_counts = _registry_counts(host)
    temp_dir: tempfile.TemporaryDirectory[str] | None = None

    try:
        is_path = isinstance(plugin_or_path, (Path, str))
        if is_path:
            src = Path(plugin_or_path).resolve()
            if not src.exists():
                return ContractReport(
                    plugin_id=src.name,
                    manifest=None,
                    passed=False,
                    issues=(
                        ContractIssue("error", "path_missing", f"Plugin path does not exist: {src}"),
                    ),
                    owned_capabilities={},
                )
            if src.is_dir() or src.suffix.lower() == ".zip":
                try:
                    inspect_plugin_package(src)
                except Exception as exc:
                    return ContractReport(
                        plugin_id=src.name,
                        manifest=None,
                        passed=False,
                        issues=(ContractIssue("error", "invalid_package", str(exc)),),
                        owned_capabilities={},
                    )
            temp_dir = tempfile.TemporaryDirectory(prefix="vq_plugin_verify_")
            stage_root = Path(temp_dir.name)
            if src.is_file():
                staged = stage_root / src.name
                shutil.copy2(src, staged)
            else:
                staged = stage_root / src.name
                shutil.copytree(src, staged, symlinks=False)
            records = host.load_core(include_entry_points=False, plugin_dirs=(stage_root,))
            # Idempotency check: reloading the same directory must not fail or duplicate.
            records_again = host.load_core(include_entry_points=False, plugin_dirs=(stage_root,))
        else:
            host.register_builtin(plugin_or_path)
            records = host.load_core(include_entry_points=False)
            records_again = host.load_core(include_entry_points=False)

        if not records:
            return ContractReport(
                plugin_id="unknown",
                manifest=None,
                passed=False,
                issues=(
                    ContractIssue("error", "no_plugin_discovered", "No plugin was discovered at target"),
                ),
                owned_capabilities={},
            )

        rec = records[0]
        pid = rec.plugin_id
        manifest = rec.manifest
        owned = dict(rec.owned_capabilities)

        if rec.state == "incompatible":
            issues.append(
                ContractIssue(
                    "error",
                    "api_incompatible",
                    rec.error or f"Plugin {pid!r} is incompatible with API {api_version}",
                )
            )
        elif rec.state != "loaded":
            issues.append(
                ContractIssue(
                    "error",
                    "load_failed",
                    rec.error or f"Plugin {pid!r} entered unexpected state {rec.state!r}",
                )
            )

        if any(r.state == "failed" for r in records_again):
            issues.append(
                ContractIssue(
                    "error",
                    "not_idempotent",
                    f"Second load_core() failed for plugin {pid!r}",
                )
            )

        if rec.state == "loaded" and manifest is not None:
            for cap in manifest.capabilities:
                norm_cap = cap.strip().lower()
                if norm_cap not in _CAPABILITY_OWNED_KEYS:
                    issues.append(
                        ContractIssue(
                            "warning",
                            "unknown_capability",
                            f"Declared capability {cap!r} is not a recognized Plugin API v1 capability",
                        )
                    )
                    continue
                if norm_cap in _UI_CAPABILITIES:
                    # UI capabilities are registered during register_ui(ctx), not register_core(ctx).
                    continue
                expected_keys = _CAPABILITY_OWNED_KEYS[norm_cap]
                if not any(owned.get(k) for k in expected_keys):
                    issues.append(
                        ContractIssue(
                            "warning",
                            "unregistered_capability",
                            f"Declared core capability {cap!r} did not register any providers in register_core()",
                        )
                    )

            unloaded = host.unload_plugin(pid)
            if not unloaded:
                issues.append(
                    ContractIssue("error", "unload_failed", f"unload_plugin({pid!r}) returned False")
                )
            after_counts = _registry_counts(host)
            leaked = {
                k: after_counts[k] - baseline_counts[k]
                for k in after_counts
                if after_counts[k] != baseline_counts[k]
            }
            if leaked:
                issues.append(
                    ContractIssue(
                        "error",
                        "leaked_registrations",
                        f"Registry entries remained after unload_plugin({pid!r}): {leaked}",
                    )
                )

        passed = not any(i.severity == "error" for i in issues)
        return ContractReport(
            plugin_id=pid,
            manifest=manifest,
            passed=passed,
            issues=tuple(issues),
            owned_capabilities=owned,
        )
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()


__all__ = [
    "ContractIssue",
    "ContractReport",
    "SDK_CONTRACT_VERSION",
    "inspect_plugin_package",
    "install_plugin_package",
    "uninstall_plugin_package",
    "verify_plugin_contract",
]

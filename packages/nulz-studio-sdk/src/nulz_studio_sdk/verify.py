"""Public Plugin API v1 SDK helpers: contract verification and safe package install/uninstall."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import tomllib
import zipfile
import zipimport
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from nulz_studio_sdk._verify_ast import (
    audit_core_imports,
    module_belongs_to_roots,
    path_is_under_roots,
    scan_plugin_path_imports,
)
from nulz_studio_sdk.api import (
    PLUGIN_API_VERSION,
    PluginManifest,
    is_api_compatible,
)
from nulz_studio_sdk.data_pack import validate_plugin_data_pack
from nulz_studio_sdk.host import (
    _MAX_MANIFEST_BYTES,
    PluginHost,
    PluginRecord,
    _assert_no_symlinks_in_dir,
    _clear_zip_import_cache,
    _read_zip_manifest_bytes,
    _validate_manifest_toml,
    _validate_zip_members,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

SDK_CONTRACT_VERSION = PLUGIN_API_VERSION

_CAPABILITY_OWNED_KEYS: Mapping[str, tuple[str, ...]] = {
    "transport": ("transport",),
    "protocol": ("protocol",),
    "rom_format": ("rom_format",),
    "rom_definition_source": ("rom_definition_source",),
    "rom_image_resolver": ("rom_image_resolver",),
    "rom_overlay_provider": ("rom_overlay_provider",),
    "checksum": ("checksum",),
    "log_format": ("log_format",),
    "diagnostics": ("diagnostics",),
    "service_action": ("service_action",),
    "preset": ("preset", "dyno_preset"),
    "dyno_preset": ("dyno_preset",),
    "can_decoder": ("can_decoder",),
    "demo_source": ("demo_source",),
    "dynamic_watch": ("dynamic_watch",),
    "logparam_alias": ("logparam_alias",),
    "event_rule": ("event_rule",),
    "axis_binding": ("axis_binding",),
    "mcp_extension": ("mcp_extension",),
    "flash": ("flash", "flasher"),
    "flasher": ("flash", "flasher"),
    "live_tuning": ("live_tuning",),
    "widget": ("widget",),
    "dock": ("dock",),
    "menu": ("menu",),
    "toolbar": ("toolbar",),
    "toolbar_item": ("toolbar_item",),
    "status_pill": ("status_pill",),
    "status_bar_contributor": ("status_bar_contributor",),
    "protocol_info_contributor": ("protocol_info_contributor",),
    "settings_section": ("settings_section",),
}

_UI_CAPABILITIES: frozenset[str] = frozenset(
    {
        "widget",
        "dock",
        "menu",
        "toolbar",
        "toolbar_item",
        "status_pill",
        "status_bar_contributor",
        "protocol_info_contributor",
        "settings_section",
    }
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


def _remove_path_entry(path: Path) -> None:
    if path.is_symlink():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink(missing_ok=True)


def inspect_plugin_package(source: Path | str) -> tuple[PluginManifest, str]:
    """Validate a plugin ``.zip`` archive or directory and return ``(manifest, entrypoint)``.

    Raises ``FileNotFoundError`` or ``ValueError`` when the package layout, archive
    members, or ``plugin.toml`` manifest violate Plugin API v1 rules.
    """
    raw_src = Path(source)
    if raw_src.is_symlink():
        raise ValueError(f"unsafe symlink plugin package path: {raw_src}")
    if not raw_src.exists():
        raise FileNotFoundError(f"plugin package does not exist: {raw_src}")
    src = raw_src.resolve()

    if src.is_file():
        if src.suffix.lower() != ".zip":
            raise ValueError(
                f"unsupported plugin package file {src.name!r}; "
                "expected a .zip archive or directory"
            )
        with zipfile.ZipFile(src, "r") as archive:
            _validate_zip_members(archive)
            raw = tomllib.loads(_read_zip_manifest_bytes(archive).decode("utf-8"))
        return _validate_manifest_toml(raw, source=f"zip:{src.name}")

    if src.is_dir():
        _assert_no_symlinks_in_dir(src)
        toml_path = src / "plugin.toml"
        if not toml_path.is_file():
            raise ValueError(f"plugin directory {src.name!r} is missing plugin.toml")
        if toml_path.stat().st_size > _MAX_MANIFEST_BYTES:
            raise ValueError("plugin.toml exceeds maximum manifest size")
        with toml_path.open("rb") as fh:
            raw_bytes = fh.read(_MAX_MANIFEST_BYTES + 1)
        if len(raw_bytes) > _MAX_MANIFEST_BYTES:
            raise ValueError("plugin.toml exceeds maximum manifest size")
        raw = tomllib.loads(raw_bytes.decode("utf-8"))
        return _validate_manifest_toml(raw, source=f"dir:{src.name}")

    raise ValueError(f"unsupported plugin package path: {src}")


def _rollback_install_swap(
    *,
    swapped_dest: bool,
    dest_path: Path,
    alt_path: Path,
    backup_path: Path | None,
    alt_backup_path: Path | None,
) -> None:
    if swapped_dest and (dest_path.exists() or dest_path.is_symlink()):
        with suppress(OSError):
            _remove_path_entry(dest_path)
    if (
        backup_path is not None
        and (backup_path.exists() or backup_path.is_symlink())
        and not (dest_path.exists() or dest_path.is_symlink())
    ):
        with suppress(OSError):
            backup_path.rename(dest_path)
    if (
        alt_backup_path is not None
        and (alt_backup_path.exists() or alt_backup_path.is_symlink())
        and not (alt_path.exists() or alt_path.is_symlink())
    ):
        with suppress(OSError):
            alt_backup_path.rename(alt_path)


def _install_zip_plugin(
    src: Path,
    dest_root: Path,
    dest_path: Path,
    alt_path: Path,
    plugin_id: str,
) -> None:
    alt_exists = alt_path.exists() or alt_path.is_symlink()
    fd, tmp_name = tempfile.mkstemp(prefix=".plugin_install_", suffix=".zip", dir=dest_root)
    tmp_path = Path(tmp_name)
    backup_path: Path | None = None
    alt_backup_path: Path | None = None
    swapped_dest = False
    try:
        with os.fdopen(fd, "wb") as out_fh, src.open("rb") as in_fh:
            shutil.copyfileobj(in_fh, out_fh)
        if alt_exists:
            alt_backup_path = dest_root / f".plugin_alt_backup_{plugin_id}_{tmp_path.stem}"
            alt_path.rename(alt_backup_path)
        if dest_path.is_symlink():
            dest_path.unlink(missing_ok=True)
        elif dest_path.is_dir() or (alt_exists and dest_path.exists()):
            backup_path = dest_root / f".plugin_backup_{plugin_id}_{tmp_path.stem}"
            dest_path.rename(backup_path)
        tmp_path.replace(dest_path)
        swapped_dest = True
        if backup_path is not None and (backup_path.exists() or backup_path.is_symlink()):
            _remove_path_entry(backup_path)
        if alt_backup_path is not None and (
            alt_backup_path.exists() or alt_backup_path.is_symlink()
        ):
            _remove_path_entry(alt_backup_path)
        _clear_zip_import_cache(dest_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        _rollback_install_swap(
            swapped_dest=swapped_dest,
            dest_path=dest_path,
            alt_path=alt_path,
            backup_path=backup_path,
            alt_backup_path=alt_backup_path,
        )
        raise


def _install_dir_plugin(
    src: Path,
    dest_root: Path,
    dest_path: Path,
    alt_path: Path,
    plugin_id: str,
) -> None:
    alt_exists = alt_path.exists() or alt_path.is_symlink()
    tmp_dir = Path(tempfile.mkdtemp(prefix=".plugin_install_", dir=dest_root))
    staged = tmp_dir / plugin_id
    backup_path: Path | None = None
    alt_backup_path: Path | None = None
    swapped_dest = False
    try:
        shutil.copytree(
            src,
            staged,
            symlinks=False,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        if alt_exists:
            alt_backup_path = dest_root / f".plugin_alt_backup_{plugin_id}_{tmp_dir.name}"
            alt_path.rename(alt_backup_path)
        if dest_path.exists() or dest_path.is_symlink():
            backup_path = dest_root / f".plugin_backup_{plugin_id}_{tmp_dir.name}"
            dest_path.rename(backup_path)
        staged.rename(dest_path)
        swapped_dest = True
        if backup_path is not None and (backup_path.exists() or backup_path.is_symlink()):
            _remove_path_entry(backup_path)
        if alt_backup_path is not None and (
            alt_backup_path.exists() or alt_backup_path.is_symlink()
        ):
            _remove_path_entry(alt_backup_path)
            _clear_zip_import_cache(alt_path)
    except BaseException:
        _rollback_install_swap(
            swapped_dest=swapped_dest,
            dest_path=dest_path,
            alt_path=alt_path,
            backup_path=backup_path,
            alt_backup_path=alt_backup_path,
        )
        raise
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def install_plugin_package(
    source: Path | str,
    target_dir: Path | str,
    *,
    overwrite: bool = False,
    api_version: str = PLUGIN_API_VERSION,
) -> tuple[Path, PluginManifest]:
    """Validate and install a ``.zip`` or directory plugin into ``target_dir``.

    Returns ``(installed_path, manifest)``.
    """
    raw_src = Path(source)
    manifest, _entrypoint = inspect_plugin_package(raw_src)
    src = raw_src.resolve()
    if not is_api_compatible(manifest.api_version, api_version):
        raise ValueError(
            f"plugin {manifest.plugin_id!r} requires Plugin API {manifest.api_version}, "
            f"incompatible with host API {api_version}"
        )

    dest_root = Path(target_dir).resolve()
    if src.is_dir() and dest_root.is_relative_to(src):
        raise ValueError(
            f"target plugins directory {dest_root} cannot be inside source plugin {src}"
        )
    dest_root.mkdir(parents=True, exist_ok=True)
    zip_dest = dest_root / f"{manifest.plugin_id}.zip"
    dir_dest = dest_root / manifest.plugin_id
    dest_path, alt_path = (zip_dest, dir_dest) if src.is_file() else (dir_dest, zip_dest)

    if dest_path.parent != dest_root or alt_path.parent != dest_root:
        raise ValueError(f"unsafe destination path derived from plugin_id {manifest.plugin_id!r}")
    if src.is_relative_to(dest_root) and src != dest_path:
        raise ValueError(
            f"cannot install plugin {manifest.plugin_id!r} from inside {dest_root} under "
            f"different path {src.name!r}; move source outside target directory first"
        )

    alt_exists = alt_path.exists() or alt_path.is_symlink()
    if dest_path == src:
        if alt_exists:
            if not overwrite:
                raise FileExistsError(
                    f"plugin {manifest.plugin_id!r} is already installed at {alt_path}"
                )
            _remove_path_entry(alt_path)
            _clear_zip_import_cache(alt_path)
        return dest_path, manifest

    dest_exists = dest_path.exists() or dest_path.is_symlink()
    if (dest_exists or alt_exists) and not overwrite:
        existing = dest_path if dest_exists else alt_path
        raise FileExistsError(f"plugin {manifest.plugin_id!r} is already installed at {existing}")

    if src.is_file():
        _install_zip_plugin(src, dest_root, dest_path, alt_path, manifest.plugin_id)
    else:
        _install_dir_plugin(src, dest_root, dest_path, alt_path, manifest.plugin_id)
    return dest_path, manifest


def uninstall_plugin_package(source_path: Path | str, plugins_dir: Path | str) -> bool:
    """Safely delete a top-level installed plugin strictly inside ``plugins_dir``."""
    root = Path(plugins_dir).resolve()
    raw_target = Path(source_path)
    if not raw_target.name or raw_target.name in (".", ".."):
        return False
    if raw_target.parent.resolve() != root:
        raise ValueError(
            f"refusing to remove plugin path outside managed plugins directory: {raw_target}"
        )
    if raw_target.is_symlink():
        raw_target.unlink()
        return True
    if not raw_target.exists():
        return False
    if raw_target.is_dir():
        shutil.rmtree(raw_target)
    else:
        raw_target.unlink()
        _clear_zip_import_cache(raw_target)
    return True


def _registry_counts(host: PluginHost) -> dict[str, int]:
    return {
        "transport": len(host.transports.providers()),
        "protocol": len(host.protocols.providers()),
        "rom_format": len(host.rom_formats.providers()),
        "rom_definition_source": host.rom_definition_source_count(),
        "rom_image_resolver": len(host.rom_image_resolvers.providers()),
        "rom_overlay_provider": len(host.rom_overlay_providers.providers()),
        "checksum": len(host.checksums.providers()),
        "log_format": len(host.log_formats.all()),
        "diagnostics": len(host.diagnostics.providers()),
        "service_action": len(host.service_actions.providers()),
        "preset": len(host.presets.providers()),
        "event_rule": len(host.event_rules.providers()),
        "axis_binding": len(host.axis_bindings.all()),
        "mcp_extension": len(host.mcp_extensions.providers()),
        "flasher": len(host.flash_providers.providers()),
        "live_tuning": len(host.live_tuning_providers.providers()),
        "can_decoder": len(host.can_decoders.providers()),
        "demo_source": len(host.demo_sources.providers()),
        "dynamic_watch": len(host.dynamic_watch.providers()),
        "logparam_alias": len(host.logparam_aliases),
        "dyno_preset": len(host.dyno_presets),
        "widget": len(host.widgets.all()),
        "dock": len(host.docks.all()),
        "menu": sum(len(m.items) for m in host.menus.menus()),
        "menu_container": len(host.menus.menus()),
        "toolbar_item": len(host.toolbar_items.all()),
        "status_pill": len(host.status_pills.all()),
        "settings_section": len(host.settings_sections.all()),
    }


def _cleanup_verify_import_caches(stage_root: Path, pre_modules: set[str]) -> None:
    resolved_root = stage_root.resolve()
    roots = (stage_root, resolved_root) if resolved_root != stage_root else (stage_root,)
    for key in list(sys.modules.keys()):
        if key in pre_modules:
            continue
        mod = sys.modules.get(key)
        if mod is not None and module_belongs_to_roots(mod, roots):
            sys.modules.pop(key, None)
    cache = getattr(zipimport, "_zip_directory_cache", None)
    if isinstance(cache, dict):
        for key in list(cache.keys()):
            if path_is_under_roots(key, roots):
                cache.pop(key, None)


def _stage_plugin_path_for_verify(
    raw_src: Path,
    host: PluginHost,
    pre_modules: set[str],
    *,
    allow_internal_ui_imports: bool = False,
) -> tuple[
    tuple[PluginRecord, ...],
    tuple[str, ...],
    tempfile.TemporaryDirectory[str] | None,
    Path | None,
    ContractReport | None,
]:
    if not raw_src.exists() and not raw_src.is_symlink():
        report = ContractReport(
            plugin_id=raw_src.name,
            manifest=None,
            passed=False,
            issues=(
                ContractIssue("error", "path_missing", f"Plugin path does not exist: {raw_src}"),
            ),
            owned_capabilities={},
        )
        return (), (), None, None, report

    inspected_manifest: PluginManifest | None = None
    inspected_entrypoint: str | None = None
    if raw_src.is_symlink() or raw_src.is_dir() or raw_src.suffix.lower() == ".zip":
        try:
            inspected_manifest, inspected_entrypoint = inspect_plugin_package(raw_src)
        except Exception as exc:  # noqa: BLE001
            report = ContractReport(
                plugin_id=raw_src.name,
                manifest=None,
                passed=False,
                issues=(ContractIssue("error", "invalid_package", str(exc)),),
                owned_capabilities={},
            )
            return (), (), None, None, report

    src = raw_src.resolve()
    try:
        ast_findings = scan_plugin_path_imports(
            src,
            entrypoint=inspected_entrypoint,
            allow_internal_ui_imports=allow_internal_ui_imports,
        )
    except (ValueError, zipfile.BadZipFile, OSError) as exc:
        report = ContractReport(
            plugin_id=inspected_manifest.plugin_id if inspected_manifest else raw_src.stem,
            manifest=inspected_manifest,
            passed=False,
            issues=(ContractIssue("error", "invalid_package", str(exc)),),
            owned_capabilities={},
        )
        return (), (), None, None, report
    if ast_findings:
        ast_issues = tuple(ContractIssue("error", code, msg) for code, msg in ast_findings)
        report = ContractReport(
            plugin_id=inspected_manifest.plugin_id if inspected_manifest else raw_src.stem,
            manifest=inspected_manifest,
            passed=False,
            issues=ast_issues,
            owned_capabilities={},
        )
        return (), (), None, None, report

    verify_enabled_ids: tuple[str, ...] = (
        (inspected_manifest.plugin_id,)
        if inspected_manifest is not None and not inspected_manifest.default_enabled
        else ()
    )
    temp_dir = tempfile.TemporaryDirectory(prefix="nulz_plugin_verify_")
    stage_root = Path(temp_dir.name)
    try:
        if src.is_file():
            stage_name = (
                f"{inspected_manifest.plugin_id}.zip"
                if inspected_manifest is not None
                else f"{src.stem.lstrip('._') or 'plugin'}{src.suffix}"
            )
            shutil.copy2(src, stage_root / stage_name)
        else:
            stage_name = (
                inspected_manifest.plugin_id
                if inspected_manifest is not None
                else (src.name.lstrip("._") or "plugin")
            )
            shutil.copytree(src, stage_root / stage_name, symlinks=False)

        records = host.load_core(
            include_entry_points=False,
            plugin_dirs=(stage_root,),
            enabled_ids=verify_enabled_ids,
        )
        if (
            records
            and records[0].state == "disabled"
            and records[0].manifest is not None
            and not records[0].manifest.default_enabled
        ):
            verify_enabled_ids = (records[0].plugin_id,)
            records = host.load_core(
                include_entry_points=False,
                plugin_dirs=(stage_root,),
                enabled_ids=verify_enabled_ids,
            )
    except BaseException:
        _cleanup_verify_import_caches(stage_root, pre_modules)
        temp_dir.cleanup()
        raise
    return records, verify_enabled_ids, temp_dir, stage_root, None


def _check_declared_capabilities(
    manifest: PluginManifest,
    owned: Mapping[str, tuple[str, ...]],
    issues: list[ContractIssue],
) -> None:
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
            continue
        expected_keys = _CAPABILITY_OWNED_KEYS[norm_cap]
        if not any(owned.get(k) for k in expected_keys):
            issues.append(
                ContractIssue(
                    "warning",
                    "unregistered_capability",
                    f"Declared core capability {cap!r} did not register any providers "
                    "in register_core()",
                )
            )


def _verify_loaded_plugin_checks(  # noqa: PLR0913
    host: PluginHost,
    rec: PluginRecord,
    *,
    is_path: bool,
    stage_root: Path | None,
    verify_enabled_ids: tuple[str, ...],
    baseline_counts: dict[str, int],
    issues: list[ContractIssue],
) -> None:
    pid = rec.plugin_id
    manifest = rec.manifest
    owned = dict(rec.owned_capabilities)

    records_again = (
        host.load_core(
            include_entry_points=False,
            plugin_dirs=(stage_root,),
            enabled_ids=verify_enabled_ids,
        )
        if is_path and stage_root is not None
        else host.load_core(include_entry_points=False, enabled_ids=verify_enabled_ids)
    )
    if any(r.state == "failed" for r in records_again):
        issues.append(
            ContractIssue(
                "error",
                "not_idempotent",
                f"Second load_core() failed for plugin {pid!r}",
            )
        )

    loaded_plugin = host.get_plugin(pid)
    if loaded_plugin is not None and hasattr(loaded_plugin, "register_ui"):
        reg_ui = getattr(loaded_plugin, "register_ui", None)
        if reg_ui is not None and not callable(reg_ui):
            issues.append(
                ContractIssue(
                    "error",
                    "invalid_register_ui",
                    f"Plugin {pid!r} defines non-callable register_ui attribute",
                )
            )

    if manifest is None:
        return

    if rec.source_path:
        try:
            validate_plugin_data_pack(rec.source_path)
        except Exception as exc:  # noqa: BLE001
            issues.append(ContractIssue("error", "invalid_data_pack", str(exc)))

    _check_declared_capabilities(manifest, owned, issues)

    if not host.unload_plugin(pid):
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


def _load_plugin_instance_for_verify(
    plugin_obj: Any,  # noqa: ANN401
    host: PluginHost,
) -> tuple[tuple[PluginRecord, ...], tuple[str, ...]]:
    direct_manifest = getattr(plugin_obj, "manifest", None)
    verify_enabled_ids = (
        (direct_manifest.plugin_id,)
        if isinstance(direct_manifest, PluginManifest) and not direct_manifest.default_enabled
        else ()
    )
    host.register_builtin(plugin_obj)
    records = host.load_core(include_entry_points=False, enabled_ids=verify_enabled_ids)
    if (
        records
        and records[0].state == "disabled"
        and records[0].manifest is not None
        and not records[0].manifest.default_enabled
    ):
        verify_enabled_ids = (records[0].plugin_id,)
        records = host.load_core(include_entry_points=False, enabled_ids=verify_enabled_ids)
    return records, verify_enabled_ids


def _append_runtime_import_issues(
    qt_imports: set[str],
    nulz_imports: set[str],
    issues: list[ContractIssue],
) -> None:
    if qt_imports:
        qt_hits = sorted(qt_imports)
        issues.append(
            ContractIssue(
                "error",
                "runtime_qt_import",
                f"Core loading imported Qt toolkit module(s): {', '.join(qt_hits)}",
            )
        )
    if nulz_imports:
        nulz_hits = sorted(nulz_imports)
        issues.append(
            ContractIssue(
                "error",
                "forbidden_nulz_import",
                f"Core loading imported forbidden nulz internal module(s): {', '.join(nulz_hits)}",
            )
        )


def verify_plugin_contract(
    plugin_or_path: Any | Path | str,  # noqa: ANN401
    *,
    api_version: str = PLUGIN_API_VERSION,
    allow_internal_ui_imports: bool = False,
) -> ContractReport:
    """Verify a plugin instance, directory, or ``.zip`` against Plugin API v1."""
    issues: list[ContractIssue] = []
    host = PluginHost(api_version=api_version)
    baseline_counts = _registry_counts(host)
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    stage_root: Path | None = None
    pre_modules: set[str] = set(sys.modules.keys())

    try:
        is_path = isinstance(plugin_or_path, (Path, str))
        with audit_core_imports(check_nulz=is_path) as import_audit:
            if is_path:
                records, verify_enabled_ids, temp_dir, stage_root, early_report = (
                    _stage_plugin_path_for_verify(
                        Path(plugin_or_path),
                        host,
                        pre_modules,
                        allow_internal_ui_imports=allow_internal_ui_imports,
                    )
                )
                if early_report is not None:
                    return early_report
            else:
                records, verify_enabled_ids = _load_plugin_instance_for_verify(plugin_or_path, host)

        _append_runtime_import_issues(import_audit.qt_imports, import_audit.nulz_imports, issues)

        if not records:
            return ContractReport(
                plugin_id="unknown",
                manifest=None,
                passed=False,
                issues=(
                    *issues,
                    ContractIssue(
                        "error", "no_plugin_discovered", "No plugin was discovered at target"
                    ),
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
        else:
            _verify_loaded_plugin_checks(
                host,
                rec,
                is_path=is_path,
                stage_root=stage_root,
                verify_enabled_ids=verify_enabled_ids,
                baseline_counts=baseline_counts,
                issues=issues,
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
        if stage_root is not None:
            _cleanup_verify_import_caches(stage_root, pre_modules)
        if temp_dir is not None:
            temp_dir.cleanup()


__all__ = [
    "SDK_CONTRACT_VERSION",
    "ContractIssue",
    "ContractReport",
    "inspect_plugin_package",
    "install_plugin_package",
    "uninstall_plugin_package",
    "verify_plugin_contract",
]

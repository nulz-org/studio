"""Schema, release-rule ordering, and SDK capability consistency checks for plugin-catalog.json."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING

from nulz_studio_sdk.verify import _CAPABILITY_OWNED_KEYS

from nulz.plugins.api import (
    PLUGIN_API_VERSION,
    is_api_compatible,
    parse_api_version,
    validate_plugin_id,
)
from nulz.plugins.catalog_models import _parse_catalog_payload
from nulz.plugins.catalog_net import (
    CATALOG_SCHEMA_VERSION,
    PluginCatalogError,
    _validate_github_repo,
    parse_semver,
)

if TYPE_CHECKING:
    from pathlib import Path

    from nulz.plugins.catalog_net import SemVer

_ROOT_KEYS = frozenset({"schema_version", "plugins"})
_ENTRY_KEYS = frozenset(
    {
        "plugin_id",
        "name",
        "description",
        "author",
        "github_repo",
        "asset_prefix",
        "asset_suffix",
        "api_version",
        "capabilities",
        "homepage",
        "tags",
        "release_api_versions",
    }
)
_OPTIONAL_STR_ENTRY_FIELDS = ("description", "author", "homepage")
_RULE_KEYS = frozenset({"min_version", "api_version"})
_MIN_SUPPORTED_API_VERSION = (1, 0)

# Minimum Plugin API v1 minor version introducing each recognized SDK capability.
CAPABILITY_MIN_API_VERSIONS: Mapping[str, str] = MappingProxyType(
    {
        "transport": "1.0",
        "protocol": "1.0",
        "rom_format": "1.0",
        "rom_definition_source": "1.0",
        "rom_image_resolver": "1.5",
        "rom_overlay_provider": "1.5",
        "checksum": "1.0",
        "log_format": "1.0",
        "diagnostics": "1.0",
        "service_action": "1.1",
        "preset": "1.0",
        "dyno_preset": "1.0",
        "can_decoder": "1.0",
        "demo_source": "1.0",
        "dynamic_watch": "1.0",
        "logparam_alias": "1.0",
        "event_rule": "1.0",
        "axis_binding": "1.0",
        "mcp_extension": "1.0",
        "flash": "1.0",
        "flasher": "1.0",
        "live_tuning": "1.0",
        "widget": "1.0",
        "dock": "1.0",
        "menu": "1.0",
        "toolbar": "1.0",
        "toolbar_item": "1.0",
        "status_pill": "1.0",
        "status_bar_contributor": "1.0",
        "protocol_info_contributor": "1.0",
        "settings_section": "1.0",
    }
)


@dataclass(frozen=True)
class _EntryApiContext:
    label: str
    entry_api_str: str | None
    entry_api_tuple: tuple[int, int] | None
    host_api_version: str
    host_api_tuple: tuple[int, int]


def _check_capability_api_table() -> list[str]:
    problems: list[str] = []
    sdk_caps = frozenset(_CAPABILITY_OWNED_KEYS)
    mapped_caps = frozenset(CAPABILITY_MIN_API_VERSIONS)
    missing = sorted(sdk_caps - mapped_caps)
    if missing:
        problems.append(
            "CAPABILITY_MIN_API_VERSIONS is missing SDK capability mapping(s): "
            + ", ".join(missing)
        )
    extra = sorted(mapped_caps - sdk_caps)
    if extra:
        problems.append(
            "CAPABILITY_MIN_API_VERSIONS contains unknown capability mapping(s): "
            + ", ".join(extra)
        )
    for cap, min_api in CAPABILITY_MIN_API_VERSIONS.items():
        try:
            maj, minor = parse_api_version(min_api)
        except ValueError as exc:
            problems.append(f"CAPABILITY_MIN_API_VERSIONS[{cap!r}] has invalid api_version: {exc}")
            continue
        if min_api != f"{maj}.{minor}" or not is_api_compatible(min_api, PLUGIN_API_VERSION):
            problems.append(
                f"CAPABILITY_MIN_API_VERSIONS[{cap!r}]={min_api!r} is incompatible with "
                f"SDK PLUGIN_API_VERSION {PLUGIN_API_VERSION!r}"
            )
    return problems


def _parse_canonical_api_version(raw_value: object, *, label: str) -> tuple[str, tuple[int, int]]:
    if not isinstance(raw_value, str):
        raise ValueError(f"{label} must be a string")
    parsed = parse_api_version(raw_value)
    canonical = f"{parsed[0]}.{parsed[1]}"
    if raw_value != canonical:
        raise ValueError(f"{label} must be canonical {canonical!r}, found {raw_value!r}")
    if parsed < _MIN_SUPPORTED_API_VERSION:
        raise ValueError(f"{label} must be >= 1.0, found {raw_value!r}")
    return canonical, parsed


def _validate_entry_capabilities(raw_caps: object, ctx: _EntryApiContext) -> list[str]:
    if not isinstance(raw_caps, list) or not raw_caps:
        return [f"catalog entry {ctx.label!r}: 'capabilities' must be a non-empty list"]
    problems: list[str] = []
    seen_caps: set[str] = set()
    for idx, raw_cap in enumerate(raw_caps):
        if not isinstance(raw_cap, str) or not raw_cap.strip():
            problems.append(
                f"catalog entry {ctx.label!r}: capabilities[{idx}] must be a non-empty string"
            )
            continue
        canonical_cap = raw_cap.strip().lower()
        if raw_cap != canonical_cap:
            problems.append(
                f"catalog entry {ctx.label!r}: capability {raw_cap!r} must be canonical lowercase "
                f"{canonical_cap!r}"
            )
            continue
        if raw_cap in seen_caps:
            problems.append(f"catalog entry {ctx.label!r}: duplicate capability {raw_cap!r}")
            continue
        seen_caps.add(raw_cap)
        min_cap_api = CAPABILITY_MIN_API_VERSIONS.get(raw_cap)
        if min_cap_api is None:
            problems.append(
                f"catalog entry {ctx.label!r}: capability {raw_cap!r} is not a recognized SDK "
                "capability"
            )
            continue
        min_cap_tuple = parse_api_version(min_cap_api)
        if ctx.entry_api_tuple is not None and ctx.entry_api_tuple < min_cap_tuple:
            problems.append(
                f"catalog entry {ctx.label!r}: capability {raw_cap!r} requires Plugin API >= "
                f"{min_cap_api}, but entry declares api_version {ctx.entry_api_str!r}"
            )
        elif ctx.entry_api_tuple is None and ctx.host_api_tuple < min_cap_tuple:
            problems.append(
                f"catalog entry {ctx.label!r}: capability {raw_cap!r} requires Plugin API >= "
                f"{min_cap_api}, unsupported by host API {ctx.host_api_version!r}"
            )
    return problems


def _parse_rule_min_version(
    raw_rule: Mapping[object, object],
    *,
    label: str,
    rule_idx: int,
) -> tuple[SemVer | None, list[str]]:
    if "min_version" not in raw_rule:
        return None, []
    raw_min = raw_rule.get("min_version")
    if not isinstance(raw_min, str):
        return None, [
            (
                f"catalog entry {label!r}: release_api_versions[{rule_idx}].min_version "
                "must be a string"
            )
        ]
    try:
        parsed_sv = parse_semver(raw_min)
    except ValueError as exc:
        return None, [
            f"catalog entry {label!r}: release_api_versions[{rule_idx}].min_version invalid: {exc}"
        ]
    if raw_min != parsed_sv.canonical:
        return None, [
            (
                f"catalog entry {label!r}: release_api_versions[{rule_idx}].min_version "
                f"must be canonical SemVer {parsed_sv.canonical!r}, found {raw_min!r}"
            )
        ]
    return parsed_sv, []


def _parse_single_release_rule(
    raw_rule: object,
    *,
    label: str,
    rule_idx: int,
) -> tuple[SemVer | None, str | None, tuple[int, int] | None, list[str]]:
    if not isinstance(raw_rule, Mapping):
        return (
            None,
            None,
            None,
            [f"catalog entry {label!r}: release_api_versions[{rule_idx}] must be a JSON object"],
        )
    problems: list[str] = []
    keys = frozenset(raw_rule.keys())
    missing_keys = sorted(_RULE_KEYS - keys)
    extra_keys = sorted(keys - _RULE_KEYS)
    if missing_keys:
        problems.append(
            f"catalog entry {label!r}: release_api_versions[{rule_idx}] missing key(s): "
            + ", ".join(missing_keys)
        )
    if extra_keys:
        problems.append(
            f"catalog entry {label!r}: release_api_versions[{rule_idx}] unexpected key(s): "
            + ", ".join(extra_keys)
        )

    sv, sv_problems = _parse_rule_min_version(raw_rule, label=label, rule_idx=rule_idx)
    problems.extend(sv_problems)

    api_str: str | None = None
    api_tuple: tuple[int, int] | None = None
    if "api_version" in raw_rule:
        try:
            api_str, api_tuple = _parse_canonical_api_version(
                raw_rule.get("api_version"),
                label=f"catalog entry {label!r}: release_api_versions[{rule_idx}].api_version",
            )
        except ValueError as exc:
            problems.append(str(exc))
    return sv, api_str, api_tuple, problems


def _check_rule_api_bounds(
    *,
    ctx: _EntryApiContext,
    rule_idx: int,
    api_str: str,
    api_tuple: tuple[int, int],
    prev_api: tuple[tuple[int, int], str] | None,
) -> list[str]:
    problems: list[str] = []
    if api_tuple > ctx.host_api_tuple:
        problems.append(
            f"catalog entry {ctx.label!r}: release_api_versions[{rule_idx}] api_version "
            f"{api_str!r} exceeds host API {ctx.host_api_version!r}"
        )
    if ctx.entry_api_tuple is not None and api_tuple > ctx.entry_api_tuple:
        problems.append(
            f"catalog entry {ctx.label!r}: release_api_versions[{rule_idx}] api_version "
            f"{api_str!r} exceeds entry api_version {ctx.entry_api_str!r}"
        )
    if prev_api is not None and api_tuple < prev_api[0]:
        problems.append(
            f"catalog entry {ctx.label!r}: release_api_versions[{rule_idx}] api_version "
            f"{api_str!r} decreases below previous rule {prev_api[1]!r}"
        )
    return problems


def _validate_entry_release_rules(raw_rules: object, ctx: _EntryApiContext) -> list[str]:
    if not isinstance(raw_rules, list) or not raw_rules:
        return [f"catalog entry {ctx.label!r}: 'release_api_versions' must be a non-empty list"]
    problems: list[str] = []
    seen_versions: set[SemVer] = set()
    prev_sv: SemVer | None = None
    prev_api: tuple[tuple[int, int], str] | None = None
    last_api: tuple[tuple[int, int], str] | None = None

    for rule_idx, raw_rule in enumerate(raw_rules):
        sv, api_str, api_tuple, rule_problems = _parse_single_release_rule(
            raw_rule, label=ctx.label, rule_idx=rule_idx
        )
        problems.extend(rule_problems)
        if sv is not None:
            if sv in seen_versions:
                problems.append(
                    f"catalog entry {ctx.label!r}: release_api_versions[{rule_idx}] duplicates "
                    f"min_version {sv.canonical!r}"
                )
            else:
                seen_versions.add(sv)
                if prev_sv is not None and sv <= prev_sv:
                    problems.append(
                        f"catalog entry {ctx.label!r}: release_api_versions is not strictly "
                        f"ascending at index {rule_idx} ({sv.canonical!r} after "
                        f"{prev_sv.canonical!r})"
                    )
            prev_sv = sv
        if api_tuple is not None and api_str is not None:
            problems.extend(
                _check_rule_api_bounds(
                    ctx=ctx,
                    rule_idx=rule_idx,
                    api_str=api_str,
                    api_tuple=api_tuple,
                    prev_api=prev_api,
                )
            )
            prev_api = (api_tuple, api_str)
            last_api = (api_tuple, api_str)
        else:
            last_api = None

    if (
        last_api is not None
        and ctx.entry_api_tuple is not None
        and last_api[0] < ctx.entry_api_tuple
    ):
        problems.append(
            f"catalog entry {ctx.label!r}: latest release_api_versions rule declares api_version "
            f"{last_api[1]!r}, which lags behind entry api_version {ctx.entry_api_str!r}"
        )
    return problems


def _validate_entry_plugin_id(
    raw_id: object,
    *,
    idx: int,
    seen_ids: set[str],
) -> tuple[str, list[str]]:
    if not isinstance(raw_id, str) or not raw_id.strip():
        return f"#{idx}", [f"catalog entry #{idx}: plugin_id must be a non-empty string"]
    try:
        norm_id = validate_plugin_id(raw_id)
    except ValueError as exc:
        return f"#{idx}", [f"catalog entry #{idx}: {exc}"]
    problems: list[str] = []
    if raw_id != norm_id:
        problems.append(
            f"catalog entry {norm_id!r}: plugin_id must be canonical lowercase {norm_id!r}, "
            f"found {raw_id!r}"
        )
    if norm_id in seen_ids:
        problems.append(f"duplicate plugin_id {norm_id!r} in plugin catalog")
    else:
        seen_ids.add(norm_id)
    return norm_id, problems


def _validate_entry_github_repo(raw_repo: object, *, label: str) -> list[str]:
    if not isinstance(raw_repo, str) or not raw_repo.strip():
        return [f"catalog entry {label!r}: github_repo must be a non-empty string"]
    try:
        validated_repo = _validate_github_repo(raw_repo)
    except PluginCatalogError as exc:
        return [f"catalog entry {label!r}: {exc}"]
    if raw_repo != validated_repo:
        return [
            (
                f"catalog entry {label!r}: github_repo must be canonical {validated_repo!r}, "
                f"found {raw_repo!r}"
            )
        ]
    return []


def _validate_entry_optional_fields(
    item: Mapping[object, object],
    *,
    label: str,
) -> list[str]:
    problems: list[str] = []
    extra_keys = sorted(str(k) for k in item if k not in _ENTRY_KEYS)
    if extra_keys:
        problems.append(f"catalog entry {label!r}: unexpected key(s): " + ", ".join(extra_keys))
    for field in _OPTIONAL_STR_ENTRY_FIELDS:
        if field not in item:
            continue
        raw_val = item.get(field)
        if not isinstance(raw_val, str) or raw_val != raw_val.strip():
            problems.append(f"catalog entry {label!r}: {field} must be a trimmed string")
    if "tags" in item:
        raw_tags = item.get("tags")
        if not isinstance(raw_tags, list):
            problems.append(f"catalog entry {label!r}: 'tags' must be a list of strings")
        else:
            seen_tags: set[str] = set()
            for idx, raw_tag in enumerate(raw_tags):
                if (
                    not isinstance(raw_tag, str)
                    or not raw_tag.strip()
                    or raw_tag != raw_tag.strip()
                ):
                    problems.append(
                        f"catalog entry {label!r}: tags[{idx}] must be a non-empty trimmed string"
                    )
                    continue
                if raw_tag in seen_tags:
                    problems.append(f"catalog entry {label!r}: duplicate tag {raw_tag!r}")
                else:
                    seen_tags.add(raw_tag)
    return problems


def _validate_entry_metadata(
    item: Mapping[object, object],
    *,
    idx: int,
    seen_ids: set[str],
) -> tuple[str, list[str]]:
    label, problems = _validate_entry_plugin_id(item.get("plugin_id"), idx=idx, seen_ids=seen_ids)

    raw_name = item.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        problems.append(f"catalog entry {label!r}: name must be a non-empty string")

    problems.extend(_validate_entry_github_repo(item.get("github_repo"), label=label))

    raw_prefix = item.get("asset_prefix", "")
    if not isinstance(raw_prefix, str) or raw_prefix != raw_prefix.strip():
        problems.append(f"catalog entry {label!r}: asset_prefix must be a trimmed string")

    raw_suffix = item.get("asset_suffix", ".zip")
    if (
        not isinstance(raw_suffix, str)
        or raw_suffix != raw_suffix.strip()
        or not raw_suffix.endswith(".zip")
    ):
        problems.append(
            f"catalog entry {label!r}: asset_suffix must be a trimmed '.zip' suffix, "
            f"found {raw_suffix!r}"
        )
    problems.extend(_validate_entry_optional_fields(item, label=label))
    return label, problems


def _validate_catalog_entry(
    item: object,
    *,
    idx: int,
    seen_ids: set[str],
    host_api_version: str,
    host_api_tuple: tuple[int, int],
) -> list[str]:
    if not isinstance(item, Mapping):
        return [f"plugin catalog entry #{idx} must be a JSON object"]

    label, problems = _validate_entry_metadata(item, idx=idx, seen_ids=seen_ids)

    entry_api_str: str | None = None
    entry_api_tuple: tuple[int, int] | None = None
    try:
        entry_api_str, entry_api_tuple = _parse_canonical_api_version(
            item.get("api_version"),
            label=f"catalog entry {label!r}: api_version",
        )
    except ValueError as exc:
        problems.append(str(exc))
    else:
        if not is_api_compatible(entry_api_str, host_api_version):
            problems.append(
                f"catalog entry {label!r}: api_version {entry_api_str!r} is incompatible with "
                f"host API {host_api_version!r}"
            )

    ctx = _EntryApiContext(
        label=label,
        entry_api_str=entry_api_str,
        entry_api_tuple=entry_api_tuple,
        host_api_version=host_api_version,
        host_api_tuple=host_api_tuple,
    )
    problems.extend(_validate_entry_capabilities(item.get("capabilities"), ctx))
    if "release_api_versions" in item:
        problems.extend(_validate_entry_release_rules(item.get("release_api_versions"), ctx))
    return problems


def validate_plugin_catalog_payload(
    raw: object,
    *,
    host_api_version: str = PLUGIN_API_VERSION,
) -> list[str]:
    """Validate a bundled ``plugin-catalog.json`` payload against schema and SDK invariants."""
    problems = _check_capability_api_table()
    try:
        host_api_str, host_api_tuple = _parse_canonical_api_version(
            host_api_version,
            label="host_api_version",
        )
    except ValueError as exc:
        return [*problems, str(exc)]

    if not isinstance(raw, Mapping):
        return [*problems, "plugin catalog payload must be a JSON object"]

    extra_root_keys = sorted(str(k) for k in raw if k not in _ROOT_KEYS)
    if extra_root_keys:
        problems.append("plugin catalog has unexpected root key(s): " + ", ".join(extra_root_keys))

    schema = raw.get("schema_version")
    if not isinstance(schema, str) or schema != CATALOG_SCHEMA_VERSION:
        problems.append(
            f"unsupported plugin catalog schema_version {schema!r} "
            f"(expected {CATALOG_SCHEMA_VERSION!r})"
        )

    raw_plugins = raw.get("plugins")
    if not isinstance(raw_plugins, list) or not raw_plugins:
        problems.append("plugin catalog must contain a non-empty 'plugins' list")
        return problems

    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_plugins):
        problems.extend(
            _validate_catalog_entry(
                item,
                idx=idx,
                seen_ids=seen_ids,
                host_api_version=host_api_str,
                host_api_tuple=host_api_tuple,
            )
        )

    if not problems:
        try:
            _parse_catalog_payload(raw)
        except (PluginCatalogError, TypeError, ValueError) as exc:
            problems.append(f"plugin catalog runtime parser rejected payload: {exc}")
    return problems


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def check_plugin_catalog_file(
    catalog_path: Path,
    *,
    host_api_version: str = PLUGIN_API_VERSION,
) -> list[str]:
    """Read and validate a bundled ``plugin-catalog.json`` file from disk."""
    if catalog_path.is_symlink() or not catalog_path.is_file():
        return [f"missing plugin catalog file: {catalog_path}"]
    try:
        raw_text = catalog_path.read_text(encoding="utf-8")
        raw_obj: object = json.loads(raw_text, object_pairs_hook=_reject_duplicate_json_keys)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return [f"invalid plugin catalog JSON ({catalog_path}): {exc}"]
    return validate_plugin_catalog_payload(raw_obj, host_api_version=host_api_version)

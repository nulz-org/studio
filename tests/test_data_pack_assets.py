"""Tests for extensible [pack.assets] in data/pack.toml (dir and .zip plugin packages)."""

from __future__ import annotations

import json
import zipfile
from typing import TYPE_CHECKING

import pytest
from nulz_studio_sdk import (
    PLUGIN_API_VERSION,
    PluginHost,
    load_data_pack_manifest,
    normalize_pack_rel_path,
    validate_plugin_data_pack,
    verify_plugin_contract,
)

if TYPE_CHECKING:
    from pathlib import Path

_PLUGIN_CODE = """
from nulz_studio_sdk import PluginContext, PluginManifest

class _PackPlugin:
    manifest = PluginManifest(
        plugin_id="acme.datapack",
        name="Acme Data Pack Plugin",
        version="1.1.0",
        api_version="1.1",
        capabilities=(),
    )
    loaded_dtc_count = 0

    def register_core(self, ctx: PluginContext) -> None:
        pack = ctx.data_pack()
        assert pack is not None
        payload = pack.read_asset_json("dtc_catalog")
        self.loaded_dtc_count = len(payload["codes"])

def create_plugin():
    return _PackPlugin()
"""


def _write_dir_plugin(
    root: Path,
    *,
    pack_toml: str,
    dtc_payload: dict[str, object] | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.toml").write_text(
        "[plugin]\n"
        'id = "acme.datapack"\n'
        'name = "Acme Data Pack Plugin"\n'
        'version = "1.1.0"\n'
        f'api_version = "{PLUGIN_API_VERSION}"\n'
        'entrypoint = "plugin:create_plugin"\n'
        "capabilities = []\n",
        encoding="utf-8",
    )
    (root / "plugin.py").write_text(_PLUGIN_CODE, encoding="utf-8")
    data_dir = root / "data"
    data_dir.mkdir(exist_ok=True)
    (data_dir / "pack.toml").write_text(pack_toml, encoding="utf-8")
    if dtc_payload is not None:
        (data_dir / "dtc-catalog.json").write_text(json.dumps(dtc_payload), encoding="utf-8")
    return root


def _zip_directory(src_dir: Path, zip_path: Path) -> Path:
    with zipfile.ZipFile(zip_path, "w") as zf:
        for path in sorted(src_dir.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(src_dir).as_posix())
    return zip_path


def test_normalize_pack_rel_path_rejects_traversal_and_absolute() -> None:
    assert normalize_pack_rel_path("sub/file.json") == "sub/file.json"
    assert normalize_pack_rel_path(r"sub\file.json") == "sub/file.json"
    for bad in ("", "../escape.json", "/etc/passwd", "C:\\abs.json", "a/../../b", "bad\x00.json"):
        with pytest.raises(ValueError, match="pack relative path"):
            normalize_pack_rel_path(bad)


def test_dir_and_zip_data_pack_assets_accessible_in_register_core_and_host(tmp_path: Path) -> None:
    pack_toml = (
        "[pack]\n"
        'id = "acme.pack"\n'
        'name = "Acme Pack"\n'
        'version = "1.1.0"\n'
        "[pack.assets]\n"
        'dtc_catalog = "dtc-catalog.json"\n'
    )
    plug_dir = _write_dir_plugin(
        tmp_path / "dir_plug",
        pack_toml=pack_toml,
        dtc_payload={"codes": {"P1000": "Sample Fault", "P1001": "Second Fault"}},
    )

    # Directory plugin loads and validates cleanly.
    manifest = validate_plugin_data_pack(plug_dir)
    assert manifest is not None
    assert manifest.asset_keys() == ("dtc_catalog",)
    assert manifest.has_asset("dtc_catalog")
    assert manifest.read_asset_json("dtc_catalog")["codes"]["P1000"] == "Sample Fault"

    rep_dir = verify_plugin_contract(plug_dir)
    assert rep_dir.passed, rep_dir.issues

    host = PluginHost()
    records = host.load_core(plugin_dirs=[tmp_path], include_entry_points=False)
    assert any(r.plugin_id == "acme.datapack" and r.state == "loaded" for r in records)
    plug_obj = host.get_plugin("acme.datapack")
    assert plug_obj is not None
    assert plug_obj.loaded_dtc_count == 2
    host_pack = host.get_plugin_data_pack("acme.datapack")
    assert host_pack is not None
    assert host_pack.read_asset_json("dtc_catalog")["codes"]["P1001"] == "Second Fault"

    # Identical .zip package also loads and validates cleanly.
    zip_dir = tmp_path / "zip_plugins"
    zip_dir.mkdir()
    zip_path = _zip_directory(plug_dir, zip_dir / "acme-datapack.zip")
    zip_manifest = load_data_pack_manifest(zip_path)
    assert zip_manifest is not None
    assert zip_manifest.is_zip is True
    assert zip_manifest.read_asset_json("dtc_catalog")["codes"]["P1000"] == "Sample Fault"

    rep_zip = verify_plugin_contract(zip_path)
    assert rep_zip.passed, rep_zip.issues


def test_verify_contract_rejects_traversal_and_missing_pack_assets(tmp_path: Path) -> None:
    traversal_dir = _write_dir_plugin(
        tmp_path / "bad_traversal",
        pack_toml=('[pack]\nid = "acme.bad"\n[pack.assets]\ndtc_catalog = "../../outside.json"\n'),
        dtc_payload=None,
    )
    with pytest.raises(ValueError, match="escapes pack root"):
        validate_plugin_data_pack(traversal_dir)

    missing_dir = _write_dir_plugin(
        tmp_path / "bad_missing",
        pack_toml=(
            '[pack]\nid = "acme.missing"\n[pack.assets]\ndtc_catalog = "does-not-exist.json"\n'
        ),
        dtc_payload=None,
    )
    # Plugin register_core fails or contract validator flags invalid_data_pack.
    with pytest.raises(ValueError, match="does not exist"):
        validate_plugin_data_pack(missing_dir)

    # Even if a plugin does not read ctx.data_pack() during register_core,
    # verify_plugin_contract still fails closed on invalid [pack.assets].
    (missing_dir / "plugin.py").write_text(
        "from nulz_studio_sdk import PluginManifest\n"
        "class P:\n"
        "    manifest = PluginManifest('acme.datapack', 'Acme', '1.1.0', api_version='1.1')\n"
        "    def register_core(self, ctx): pass\n"
        "def create_plugin(): return P()\n",
        encoding="utf-8",
    )
    rep = verify_plugin_contract(missing_dir)
    assert not rep.passed
    assert any(issue.code == "invalid_data_pack" for issue in rep.issues)


def test_data_pack_zip_windows_backslash_separators_and_manifest_default_api_10(
    tmp_path: Path,
) -> None:
    from nulz_studio_sdk import PluginManifest
    from nulz_studio_sdk.host_loader import _validate_manifest_toml

    # Default api_version for manifests without explicit api_version remains "1.0".
    m = PluginManifest(plugin_id="acme.default.api", name="Acme", version="1.0.0")
    assert m.api_version == "1.0"
    parsed, _ep = _validate_manifest_toml(
        {
            "plugin": {
                "id": "acme.default.toml",
                "name": "Acme",
                "version": "1.0.0",
                "entrypoint": "plugin:create_plugin",
            }
        },
        source="test",
    )
    assert parsed.api_version == "1.0"

    # ZIP with Windows backslash separators loads data\pack.toml and data\dtc.json cleanly.
    win_zip = tmp_path / "win-pack.zip"
    with zipfile.ZipFile(win_zip, "w") as zf:
        zf.writestr(
            "data\\pack.toml",
            '[pack]\nid = "acme.win"\nversion = "1.0.0"\n[pack.assets]\ndtc = "dtc.json"\n',
        )
        zf.writestr("data\\dtc.json", '{"P0100": "MAF Circuit"}')

    pack = load_data_pack_manifest(win_zip)
    assert pack is not None
    assert pack.read_asset_json("dtc") == {"P0100": "MAF Circuit"}

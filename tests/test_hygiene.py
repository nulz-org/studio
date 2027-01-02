"""Repository hygiene, version parity, brand ownership, lock, and boundary tests."""

from __future__ import annotations

import ast
import os
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

import nulz
from nulz import brand
from scripts import _plugin_catalog_check as plugin_catalog_check
from scripts import check_file_limits, check_hygiene

ROOT = Path(__file__).resolve().parents[1]


class HygieneChecksTest(unittest.TestCase):
    def test_version_is_valid_semver_and_pyproject_uses_placeholder(self) -> None:
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        pyproject_version = pyproject["project"]["version"]
        self.assertEqual(pyproject_version, "0.0.0")
        self.assertIsNotNone(check_hygiene.SEMVER_RE.fullmatch(nulz.__version__))
        self.assertEqual(check_hygiene.check_version_parity(), [])

    def test_brand_ownership_single_source_and_reexports(self) -> None:
        self.assertEqual(check_hygiene.check_brand_ownership(), [])
        self.assertEqual(brand.PRODUCT_NAME, "nulz studio")
        self.assertEqual(brand.PRODUCT_SLUG, "nulz")
        self.assertEqual(brand.GITHUB_REPO, "nulz-org/studio")
        self.assertEqual(brand.BUNDLE_IDENTIFIER, "org.nulz.app")
        self.assertEqual(brand.PLUGIN_ENTRYPOINT_GROUP, "nulz.plugins")
        self.assertEqual(brand.MCP_DASHBOARD_SERVER_NAME, "nulz")
        for const_name in check_hygiene.REQUIRED_BRAND_CONSTANTS:
            self.assertEqual(getattr(nulz, const_name), getattr(brand, const_name))

    def test_package_locks_check_passes(self) -> None:
        self.assertEqual(check_hygiene.check_package_locks(), [])

    def test_toolkit_free_boundary_check_passes_and_detects_violations(self) -> None:
        self.assertEqual(check_hygiene.check_toolkit_free_boundary(), [])

        bad_tree = ast.parse("import PySide6.QtCore\n")
        self.assertEqual(
            check_hygiene._top_level_toolkit_imports(bad_tree.body),
            [(1, "PySide6.QtCore")],
        )

        guarded_tree = ast.parse(
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from PySide6 import QtWidgets\n"
        )
        self.assertEqual(
            check_hygiene._top_level_toolkit_imports(guarded_tree.body),
            [],
        )

        # Class body, TryStar (Python 3.11+), and nulz.qt_ui imports must all be caught.
        class_tree = ast.parse("class Box:\n    import PySide6.QtCore\n")
        self.assertEqual(
            check_hygiene._top_level_toolkit_imports(class_tree.body),
            [(2, "PySide6.QtCore")],
        )
        trystar_tree = ast.parse("try:\n    import PySide6.QtCore\nexcept* ValueError:\n    pass\n")
        self.assertEqual(
            check_hygiene._top_level_toolkit_imports(trystar_tree.body),
            [(2, "PySide6.QtCore")],
        )
        qt_ui_tree = ast.parse("from nulz.qt_ui import theme\nfrom .qt_ui import launch\n")
        self.assertEqual(
            check_hygiene._top_level_toolkit_imports(qt_ui_tree.body, rel_dir_depth=0),
            [(1, "nulz.qt_ui"), (2, ".qt_ui")],
        )

    def test_sdk_boundaries_and_single_source_class_identity(self) -> None:
        import nulz_studio_sdk

        from nulz.events import EventRecord
        from nulz.flashing.types import (
            FlashCapabilities,
            FlashWriteConstraints,
            ProtectedWriteWindow,
        )
        from nulz.mcp.errors import McpToolError
        from nulz.mcp.protocol import McpProtocolHandler
        from nulz.model import FrameRecord, SnapshotRecord
        from nulz.plugins.api import (
            DataPackManifest,
            PluginManifest,
            RomBuilderCapabilities,
            RomBuilderError,
            RomBuilderProvider,
            RomBuilderRegistry,
            ServiceActionProvider,
            ServiceActionRegistry,
            ServiceActionRunner,
        )
        from nulz.plugins.host import PluginHost
        from nulz.protocols.uds import UdsProtocol, UdsSession
        from nulz.rom.checksums import ChecksumError, default_checksum_registry
        from nulz.rom.providers import (
            RomBuilderProvider as RomProvidersBuilderProvider,
        )
        from nulz.rom.providers import (
            RomBuilderRegistry as RomProvidersBuilderRegistry,
        )
        from nulz.transport import TransportBridgeServer
        from nulz.transport.isotp import IsoTpError, IsoTpTimeoutError
        from nulz.workspace import TabSpec, WidgetSpec, Workspace

        self.assertEqual(check_hygiene.check_sdk_boundaries(), [])
        for valid_pep440 in ("1.0.0", "1.0.0rc1", "1.2.3a0", "2.0.0b3"):
            self.assertIsNotNone(check_hygiene._PEP440_SDK_VERSION_RE.fullmatch(valid_pep440))
        for invalid_pep440 in ("1.0.0-rc.1", "v1.0.0", "1.0", "01.0.0"):
            self.assertIsNone(check_hygiene._PEP440_SDK_VERSION_RE.fullmatch(invalid_pep440))
        bad_sdk = ast.parse("import nulz\nfrom nulz.rom import models\nimport nulz_telemetry\n")
        violations = check_hygiene._sdk_file_nulz_imports("sample.py", bad_sdk)
        self.assertEqual(len(violations), 2)
        self.assertTrue(all("SDK boundary violation" in v for v in violations))

        # Single-source identity: host classes and SDK classes must be identical objects.
        for host_obj, sdk_obj in (
            (FrameRecord, nulz_studio_sdk.FrameRecord),
            (SnapshotRecord, nulz_studio_sdk.SnapshotRecord),
            (EventRecord, nulz_studio_sdk.EventRecord),
            (PluginManifest, nulz_studio_sdk.PluginManifest),
            (PluginHost, nulz_studio_sdk.PluginHost),
            (ServiceActionProvider, nulz_studio_sdk.ServiceActionProvider),
            (ServiceActionRegistry, nulz_studio_sdk.ServiceActionRegistry),
            (ServiceActionRunner, nulz_studio_sdk.ServiceActionRunner),
            (DataPackManifest, nulz_studio_sdk.DataPackManifest),
            (FlashCapabilities, nulz_studio_sdk.FlashCapabilities),
            (FlashWriteConstraints, nulz_studio_sdk.FlashWriteConstraints),
            (ProtectedWriteWindow, nulz_studio_sdk.ProtectedWriteWindow),
            (RomBuilderCapabilities, nulz_studio_sdk.RomBuilderCapabilities),
            (RomBuilderError, nulz_studio_sdk.RomBuilderError),
            (RomBuilderProvider, nulz_studio_sdk.RomBuilderProvider),
            (RomBuilderRegistry, nulz_studio_sdk.RomBuilderRegistry),
            (RomProvidersBuilderProvider, nulz_studio_sdk.RomBuilderProvider),
            (RomProvidersBuilderRegistry, nulz_studio_sdk.RomBuilderRegistry),
            (McpToolError, nulz_studio_sdk.McpToolError),
            (McpProtocolHandler, nulz_studio_sdk.McpProtocolHandler),
            (UdsSession, nulz_studio_sdk.UdsSession),
            (UdsProtocol, nulz_studio_sdk.UdsProtocol),
            (IsoTpError, nulz_studio_sdk.IsoTpError),
            (IsoTpTimeoutError, nulz_studio_sdk.IsoTpTimeoutError),
            (TransportBridgeServer, nulz_studio_sdk.TransportBridgeServer),
            (ChecksumError, nulz_studio_sdk.ChecksumError),
            (Workspace, nulz_studio_sdk.Workspace),
            (TabSpec, nulz_studio_sdk.TabSpec),
            (WidgetSpec, nulz_studio_sdk.WidgetSpec),
        ):
            self.assertIs(host_obj, sdk_obj)
        self.assertIs(default_checksum_registry(), nulz_studio_sdk.default_checksum_registry())

    def test_exempt_paths_are_minimal_and_explicit(self) -> None:
        self.assertEqual(
            check_hygiene.EXEMPT_PATHS,
            frozenset(
                {
                    "nulz/plugins/plugin-catalog.json",
                    "scripts/check_hygiene.py",
                }
            ),
        )

    def test_plugin_catalog_schema_ordering_and_capability_consistency(self) -> None:
        from nulz_studio_sdk.verify import _CAPABILITY_OWNED_KEYS, CAPABILITY_MIN_API_VERSIONS

        self.assertEqual(check_hygiene.check_plugin_catalog(), [])
        self.assertIs(plugin_catalog_check.CAPABILITY_MIN_API_VERSIONS, CAPABILITY_MIN_API_VERSIONS)
        self.assertEqual(
            frozenset(plugin_catalog_check.CAPABILITY_MIN_API_VERSIONS),
            frozenset(_CAPABILITY_OWNED_KEYS),
        )

        def _base_entry(**overrides: object) -> dict[str, object]:
            entry: dict[str, object] = {
                "plugin_id": "acme.demo",
                "name": "Acme Demo",
                "github_repo": "acme-org/acme-demo",
                "asset_prefix": "acme-demo-",
                "asset_suffix": ".zip",
                "api_version": "1.5",
                "release_api_versions": [
                    {"min_version": "1.0.0", "api_version": "1.0"},
                    {"min_version": "1.8.0", "api_version": "1.1"},
                    {"min_version": "1.14.0", "api_version": "1.5"},
                ],
                "capabilities": ["protocol", "service_action", "rom_overlay_provider"],
            }
            entry.update(overrides)
            return entry

        def _base_doc(**overrides: object) -> dict[str, object]:
            return {"schema_version": "1.0", "plugins": [_base_entry(**overrides)]}

        self.assertEqual(
            plugin_catalog_check.validate_plugin_catalog_payload(
                _base_doc(), host_api_version="1.5"
            ),
            [],
        )

        # Optional release_api_versions and prerelease->stable same-API transitions are allowed.
        no_rules_entry = _base_entry()
        no_rules_entry.pop("release_api_versions")
        no_rules: dict[str, object] = {"schema_version": "1.0", "plugins": [no_rules_entry]}
        self.assertEqual(
            plugin_catalog_check.validate_plugin_catalog_payload(no_rules, host_api_version="1.5"),
            [],
        )
        prerelease_rules = _base_doc(
            api_version="1.2",
            capabilities=["protocol", "service_action"],
            release_api_versions=[
                {"min_version": "1.0.0", "api_version": "1.0"},
                {"min_version": "1.9.0-rc.2", "api_version": "1.2"},
                {"min_version": "1.9.0", "api_version": "1.2"},
            ],
        )
        self.assertEqual(
            plugin_catalog_check.validate_plugin_catalog_payload(
                prerelease_rules, host_api_version="1.5"
            ),
            [],
        )

        # Out-of-order release_api_versions.
        unsorted = _base_doc(
            release_api_versions=[
                {"min_version": "1.0.0", "api_version": "1.0"},
                {"min_version": "1.14.0", "api_version": "1.5"},
                {"min_version": "1.8.0", "api_version": "1.1"},
            ]
        )
        unsorted_errs = plugin_catalog_check.validate_plugin_catalog_payload(
            unsorted, host_api_version="1.5"
        )
        self.assertTrue(any("not strictly ascending" in e for e in unsorted_errs))
        self.assertTrue(any("decreases below previous rule" in e for e in unsorted_errs))

        # Duplicate min_version in release_api_versions (adjacent and non-adjacent).
        dup_rules = _base_doc(
            release_api_versions=[
                {"min_version": "1.0.0", "api_version": "1.0"},
                {"min_version": "1.14.0", "api_version": "1.5"},
                {"min_version": "1.0.0", "api_version": "1.5"},
            ]
        )
        dup_errs = plugin_catalog_check.validate_plugin_catalog_payload(
            dup_rules, host_api_version="1.5"
        )
        self.assertTrue(any("duplicates min_version '1.0.0'" in e for e in dup_errs))

        # Non-canonical SemVer or unexpected keys in release_api_versions.
        bad_rule = _base_doc(
            release_api_versions=[
                {"min_version": "v1.0.0", "api_version": "1.0", "extra": "x"},
                {"min_version": "1.14.0", "api_version": "1.5"},
            ]
        )
        bad_rule_errs = plugin_catalog_check.validate_plugin_catalog_payload(
            bad_rule, host_api_version="1.5"
        )
        self.assertTrue(any("canonical SemVer" in e for e in bad_rule_errs))
        self.assertTrue(any("unexpected key" in e for e in bad_rule_errs))

        # Latest release rule lagging behind top-level api_version.
        lagging = _base_doc(
            api_version="1.5",
            release_api_versions=[
                {"min_version": "1.0.0", "api_version": "1.0"},
                {"min_version": "1.10.0", "api_version": "1.3"},
            ],
        )
        lagging_errs = plugin_catalog_check.validate_plugin_catalog_payload(
            lagging, host_api_version="1.5"
        )
        self.assertTrue(any("lags behind entry api_version '1.5'" in e for e in lagging_errs))

        # Release rule exceeding top-level api_version.
        exceeding = _base_doc(
            api_version="1.3",
            capabilities=["protocol"],
            release_api_versions=[
                {"min_version": "1.0.0", "api_version": "1.0"},
                {"min_version": "1.14.0", "api_version": "1.5"},
            ],
        )
        exceeding_errs = plugin_catalog_check.validate_plugin_catalog_payload(
            exceeding, host_api_version="1.5"
        )
        self.assertTrue(any("exceeds entry api_version '1.3'" in e for e in exceeding_errs))

        # Capability requiring newer Plugin API than declared entry api_version.
        cap_drift_16 = _base_doc(
            api_version="1.5",
            capabilities=["protocol", "rom_builder"],
            release_api_versions=[
                {"min_version": "1.0.0", "api_version": "1.0"},
                {"min_version": "1.14.0", "api_version": "1.5"},
            ],
        )
        cap_drift_16_errs = plugin_catalog_check.validate_plugin_catalog_payload(
            cap_drift_16, host_api_version="1.6"
        )
        self.assertTrue(
            any(
                "capability 'rom_builder' requires Plugin API >= 1.6" in e
                for e in cap_drift_16_errs
            )
        )

        cap_drift_15 = _base_doc(
            api_version="1.3",
            capabilities=["protocol", "rom_overlay_provider"],
            release_api_versions=[
                {"min_version": "1.0.0", "api_version": "1.0"},
                {"min_version": "1.10.0", "api_version": "1.3"},
            ],
        )
        cap_drift_errs = plugin_catalog_check.validate_plugin_catalog_payload(
            cap_drift_15, host_api_version="1.5"
        )
        self.assertTrue(
            any(
                "capability 'rom_overlay_provider' requires Plugin API >= 1.5" in e
                for e in cap_drift_errs
            )
        )

        cap_drift_11 = _base_doc(
            api_version="1.0",
            capabilities=["protocol", "service_action"],
            release_api_versions=[{"min_version": "1.0.0", "api_version": "1.0"}],
        )
        self.assertTrue(
            any(
                "capability 'service_action' requires Plugin API >= 1.1" in e
                for e in plugin_catalog_check.validate_plugin_catalog_payload(
                    cap_drift_11, host_api_version="1.5"
                )
            )
        )

        # Unknown SDK capability, duplicate capability, empty rules, incompatible host API.
        unknown_cap_errs = plugin_catalog_check.validate_plugin_catalog_payload(
            _base_doc(capabilities=["protocol", "protocol", "future_magic"]),
            host_api_version="1.5",
        )
        self.assertTrue(any("duplicate capability 'protocol'" in e for e in unknown_cap_errs))
        self.assertTrue(any("not a recognized SDK capability" in e for e in unknown_cap_errs))

        empty_rules_errs = plugin_catalog_check.validate_plugin_catalog_payload(
            _base_doc(release_api_versions=[]), host_api_version="1.5"
        )
        self.assertTrue(any("non-empty list" in e for e in empty_rules_errs))

        incompat_host_errs = plugin_catalog_check.validate_plugin_catalog_payload(
            _base_doc(), host_api_version="1.4"
        )
        self.assertTrue(any("incompatible with host API '1.4'" in e for e in incompat_host_errs))

        # Unknown root/entry keys (e.g. typo 'release_api_version') and bad optional field types.
        typo_doc = _base_doc(
            release_api_version=[{"min_version": "1.0.0", "api_version": "1.0"}],
            tags="demo",
            description=42,
            author=99,
            homepage=True,
        )
        typo_doc["extra_root"] = True
        typo_errs = plugin_catalog_check.validate_plugin_catalog_payload(
            typo_doc, host_api_version="1.5"
        )
        self.assertTrue(any("unexpected root key" in e and "extra_root" in e for e in typo_errs))
        self.assertTrue(
            any("unexpected key" in e and "release_api_version" in e for e in typo_errs)
        )
        self.assertTrue(any("'tags' must be a list of strings" in e for e in typo_errs))
        self.assertTrue(any("description must be a trimmed string" in e for e in typo_errs))
        self.assertTrue(any("author must be a trimmed string" in e for e in typo_errs))
        self.assertTrue(any("homepage must be a trimmed string" in e for e in typo_errs))

        bad_tag_errs = plugin_catalog_check.validate_plugin_catalog_payload(
            _base_doc(tags=["can", "can", 7]), host_api_version="1.5"
        )
        self.assertTrue(any("duplicate tag 'can'" in e for e in bad_tag_errs))
        self.assertTrue(
            any("tags[2] must be a non-empty trimmed string" in e for e in bad_tag_errs)
        )

        # Duplicate plugin_id and duplicate JSON key in file.
        dup_id_doc = {
            "schema_version": "1.0",
            "plugins": [_base_entry(), _base_entry()],
        }
        self.assertTrue(
            any(
                "duplicate plugin_id 'acme.demo'" in e
                for e in plugin_catalog_check.validate_plugin_catalog_payload(
                    dup_id_doc, host_api_version="1.5"
                )
            )
        )

        with tempfile.TemporaryDirectory() as td:
            dup_json = Path(td) / "plugin-catalog.json"
            dup_json.write_text(
                '{"schema_version": "1.0", "schema_version": "1.0", "plugins": []}\n',
                encoding="utf-8",
            )
            file_errs = plugin_catalog_check.check_plugin_catalog_file(dup_json)
            self.assertTrue(any("duplicate JSON key" in e for e in file_errs))


class FileLimitsTests(unittest.TestCase):
    @staticmethod
    def _write_pyproject(
        root: Path,
        *,
        max_lines: int = 5,
        test_max_lines: int = 10,
        exclude: tuple[str, ...] = (".git", "build", "generated/vendor"),
    ) -> None:
        exclude_items = ", ".join(f'"{entry}"' for entry in exclude)
        (root / "pyproject.toml").write_text(
            "[tool.file_limits]\n"
            f"max_lines = {max_lines}\n"
            f"test_max_lines = {test_max_lines}\n"
            f"exclude = [{exclude_items}]\n",
            encoding="utf-8",
        )

    @staticmethod
    def _write_lines(path: Path, count: int) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(f"x_{idx} = {idx}\n" for idx in range(count)), encoding="utf-8")

    @staticmethod
    def _clean_git_env() -> dict[str, str]:
        return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

    def test_git_discovery_respects_gitignore_and_excludes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write_pyproject(root, max_lines=5, test_max_lines=10)
            git_env = self._clean_git_env()
            subprocess.run(["git", "init", "-q"], cwd=root, env=git_env, check=True)
            (root / ".gitignore").write_text("ignored_dir/\nignored_file.py\n", encoding="utf-8")

            # Tracked prod file exceeding prod limit (6 > 5) must be reported.
            self._write_lines(root / "pkg" / "too_long.py", 6)
            subprocess.run(["git", "add", "pkg/too_long.py"], cwd=root, env=git_env, check=True)

            # Untracked unignored test file exceeding test limit (11 > 10) must be reported.
            self._write_lines(root / "tests" / "test_big.py", 11)

            # Untracked test file within test limit (8 <= 10) passes despite exceeding prod limit.
            self._write_lines(root / "tests" / "test_ok.py", 8)

            # Ignored by .gitignore must NOT be discovered via git ls-files.
            self._write_lines(root / "ignored_dir" / "huge.py", 30)
            self._write_lines(root / "ignored_file.py", 30)

            # Excluded via [tool.file_limits].exclude must NOT be reported.
            self._write_lines(root / "build" / "gen.py", 30)
            self._write_lines(root / "generated" / "vendor" / "big.py", 30)

            config = check_file_limits.load_config(root / "pyproject.toml")
            discovered = check_file_limits._discover_via_git(root, config.exclude)
            self.assertIsNotNone(discovered)
            self.assertEqual(
                discovered,
                [
                    Path("pkg/too_long.py"),
                    Path("tests/test_big.py"),
                    Path("tests/test_ok.py"),
                ],
            )
            self.assertEqual(
                check_file_limits.discover_python_files(root, config.exclude),
                discovered,
            )

            violations = check_file_limits.check_files(root, config)
            self.assertEqual(
                [(v.path.as_posix(), v.lines, v.limit, v.kind) for v in violations],
                [
                    ("pkg/too_long.py", 6, 5, "prod"),
                    ("tests/test_big.py", 11, 10, "test"),
                ],
            )

            hygiene_problems = check_hygiene.check_file_limits(root=root)
            self.assertEqual(len(hygiene_problems), 2)
            self.assertIn(
                "tests/test_big.py: 11 lines exceeds test limit of 10", hygiene_problems[0]
            )
            self.assertIn("pkg/too_long.py: 6 lines exceeds prod limit of 5", hygiene_problems[1])

    def test_walk_fallback_without_git_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write_pyproject(root, max_lines=5, test_max_lines=10)

            self._write_lines(root / "app" / "core.py", 6)
            self._write_lines(root / "app" / "small.py", 4)
            self._write_lines(root / "tests" / "test_suite.py", 10)
            self._write_lines(root / "qt_tests" / "test_qt.py", 12)
            self._write_lines(root / "build" / "ignored.py", 50)
            self._write_lines(root / "generated" / "vendor" / "ignored.py", 50)

            # Symlinks are skipped by the walk fallback.
            (root / "app" / "link_core.py").symlink_to(root / "app" / "core.py")

            config = check_file_limits.load_config(root / "pyproject.toml")
            self.assertIsNone(check_file_limits._discover_via_git(root, config.exclude))

            discovered = check_file_limits.discover_python_files(root, config.exclude)
            self.assertEqual(
                discovered,
                [
                    Path("app/core.py"),
                    Path("app/small.py"),
                    Path("qt_tests/test_qt.py"),
                    Path("tests/test_suite.py"),
                ],
            )

            violations = check_file_limits.check_files(root, config)
            self.assertEqual(
                [(v.path.as_posix(), v.kind) for v in violations],
                [("app/core.py", "prod"), ("qt_tests/test_qt.py", "test")],
            )

            # Explicit path checking skips symlinks/excluded files and handles non-UTF-8 files.
            latin1_file = root / "app" / "latin1.py"
            latin1_file.write_bytes(b"# -*- coding: latin-1 -*-\n# caf\xe9\nx = 1\n")
            self.assertEqual(
                check_file_limits.main(
                    [
                        "--root",
                        str(root),
                        "app/small.py",
                        "app/latin1.py",
                        "app/link_core.py",
                        "build/ignored.py",
                        "tests/test_suite.py",
                    ]
                ),
                0,
            )
            self.assertEqual(
                check_file_limits.main(["--root", str(root), "app/core.py"]),
                1,
            )

            # Nested build/ and test_*.py under production packages still enforce prod limits.
            self._write_lines(root / "nulz" / "build" / "gen.py", 6)
            self._write_lines(root / "nulz" / "test_runner.py", 6)
            cr_file = root / "nulz" / "cr_only.py"
            cr_file.write_bytes(b"a = 1\rb = 2\rc = 3\rd = 4\re = 5\rf = 6\r")
            nested_violations = check_file_limits.check_files(root, config)
            nested_map = {v.path.as_posix(): (v.kind, v.lines) for v in nested_violations}
            self.assertEqual(nested_map["nulz/build/gen.py"], ("prod", 6))
            self.assertEqual(nested_map["nulz/test_runner.py"], ("prod", 6))
            self.assertEqual(nested_map["nulz/cr_only.py"], ("prod", 6))


if __name__ == "__main__":
    unittest.main()

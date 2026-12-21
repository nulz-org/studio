"""Repository hygiene, version parity, brand ownership, lock, and boundary tests."""

from __future__ import annotations

import ast
from pathlib import Path
import tomllib
import unittest

import nulz
from nulz import brand
from scripts import check_hygiene


ROOT = Path(__file__).resolve().parents[1]


class HygieneChecksTest(unittest.TestCase):
    def test_version_is_valid_semver_and_matches_pyproject(self) -> None:
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        pyproject_version = pyproject["project"]["version"]
        self.assertIsNotNone(check_hygiene.SEMVER_RE.fullmatch(nulz.__version__))
        self.assertEqual(pyproject_version, nulz.__version__)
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


if __name__ == "__main__":
    unittest.main()

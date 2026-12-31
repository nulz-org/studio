"""Tests for tag-driven runtime version resolution and SemVer release auto-increment."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from nulz import _updater_types
from nulz import version as nulz_version
from nulz.plugins import catalog_net
from nulz.version import SemVer, parse_semver
from scripts import release_version


def _clean_git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_AUTHOR_NAME"] = "Test"
    env["GIT_AUTHOR_EMAIL"] = "test@example.com"
    env["GIT_COMMITTER_NAME"] = "Test"
    env["GIT_COMMITTER_EMAIL"] = "test@example.com"
    return env


def _init_git_repo(root: Path) -> str:
    env = _clean_git_env()
    subprocess.run(["git", "init", "-q"], cwd=root, env=env, check=True)
    (root / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=root, env=env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=root, env=env, check=True)
    res = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _commit_file(root: Path, name: str, content: str) -> str:
    env = _clean_git_env()
    (root / name).write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", name], cwd=root, env=env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", f"update {name}"], cwd=root, env=env, check=True)
    res = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _create_tag(root: Path, tag: str) -> None:
    subprocess.run(["git", "tag", tag], cwd=root, env=_clean_git_env(), check=True)


class RuntimeVersionResolutionTest(unittest.TestCase):
    def test_normalize_semver_and_git_describe_parsing(self) -> None:
        self.assertEqual(nulz_version.normalize_semver("v1.0.0-rc.5"), "1.0.0-rc.5")
        self.assertEqual(nulz_version.normalize_semver("1.2.3+dev.4"), "1.2.3+dev.4")
        self.assertEqual(nulz_version.normalize_semver("0.0.0"), "0.0.0")
        self.assertIsNone(nulz_version.normalize_semver("1.0.0-rc.01"))
        self.assertIsNone(nulz_version.normalize_semver("not-a-version"))

        self.assertEqual(
            nulz_version.parse_git_describe("v1.0.0-rc.5-0-g3a25d14"),
            "1.0.0-rc.5",
        )
        self.assertEqual(
            nulz_version.parse_git_describe("v1.0.0-rc.5-3-g5b376fb"),
            "1.0.0-rc.5+dev.3",
        )
        self.assertEqual(
            nulz_version.parse_git_describe("v1.2.0-12-gabcdef0"),
            "1.2.0+dev.12",
        )
        self.assertIsNone(nulz_version.parse_git_describe("bad-output"))

    def test_is_prerelease_version_semver_and_pep440(self) -> None:
        for pre in (
            "1.0.0-rc.1",
            "v1.0.0-rc.27",
            "1.0.0-rc.27+dev.5",
            "1.2.0-alpha.1",
            "1.2.0-beta.2",
            "1.0.0rc1",
            "v1.0.0rc2",
            "1.0.0a1",
            "1.0.0b2",
            "1.0.0.pre1",
            "1.0.0.dev3",
            "2!1.2.3rc4+local.1",
        ):
            with self.subTest(prerelease=pre):
                self.assertTrue(nulz_version.is_prerelease_version(pre))

        for stable in (
            "",
            "0.0.0",
            "1.0.0",
            "v1.0.0",
            "1.0.0+dev.5",
            "1.0.0.post1",
            "2!1.2.3+local.1",
            "not-a-version",
            "1.0.0-rc.",
        ):
            with self.subTest(stable=stable):
                self.assertFalse(nulz_version.is_prerelease_version(stable))

    def test_baked_env_git_and_fallback_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _init_git_repo(root)

            # No tags yet -> read_git_version returns None and resolve falls back to 0.0.0.
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("NULZ_VERSION", None)
                with mock.patch.object(nulz_version, "read_baked_version", return_value=None):
                    self.assertIsNone(nulz_version.read_git_version(repo_root=root))
                    self.assertEqual(nulz_version.resolve_version(repo_root=root), "0.0.0")

            # Exact tag resolves to canonical version; non-SemVer tags are ignored;
            # subsequent commits append +dev.N.
            _create_tag(root, "v1.0.0-rc.5")
            self.assertEqual(nulz_version.read_git_version(repo_root=root), "1.0.0-rc.5")
            _commit_file(root, "a.txt", "1\n")
            _create_tag(root, "v2")
            _commit_file(root, "b.txt", "2\n")
            self.assertEqual(nulz_version.read_git_version(repo_root=root), "1.0.0-rc.5+dev.2")

            # Source checkout precedence: NULZ_VERSION > baked _version.txt > git describe.
            baked_path = root / "_version.txt"
            baked_path.write_bytes(b"\xef\xbb\xbf1.2.3\n")
            self.assertEqual(nulz_version.read_baked_version((baked_path,)), "1.2.3")
            corrupt_path = root / "_corrupt_version.txt"
            corrupt_path.write_bytes(b"\xff\xfe\x00invalid")
            self.assertIsNone(nulz_version.read_baked_version((corrupt_path,)))

            with (
                mock.patch.dict(os.environ, {"NULZ_VERSION": "v1.0.0-rc.6"}, clear=False),
                mock.patch.object(nulz_version, "read_baked_version", return_value="1.2.3"),
            ):
                self.assertEqual(nulz_version.resolve_version(repo_root=root), "1.0.0-rc.6")

            with (
                mock.patch.dict(os.environ, {}, clear=False),
                mock.patch.object(nulz_version, "read_baked_version", return_value="1.2.3"),
            ):
                os.environ.pop("NULZ_VERSION", None)
                self.assertEqual(nulz_version.resolve_version(repo_root=root), "1.2.3")

            # Frozen (packaged) builds ignore NULZ_VERSION and git, reading baked _version.txt only.
            with (
                mock.patch.object(nulz_version.sys, "frozen", True, create=True),
                mock.patch.dict(os.environ, {"NULZ_VERSION": "9.9.9"}, clear=False),
                mock.patch.object(nulz_version, "read_baked_version", return_value="1.2.3"),
            ):
                self.assertEqual(nulz_version.resolve_version(repo_root=root), "1.2.3")

            with (
                mock.patch.object(nulz_version.sys, "frozen", True, create=True),
                mock.patch.dict(os.environ, {"NULZ_VERSION": "9.9.9"}, clear=False),
                mock.patch.object(nulz_version, "read_baked_version", return_value=None),
            ):
                self.assertEqual(nulz_version.resolve_version(repo_root=root), "0.0.0")


class ReleaseVersionScriptTest(unittest.TestCase):
    def test_compute_bumped_version_rules_and_monotonicity(self) -> None:
        self.assertEqual(release_version.compute_bumped_version(None, "rc"), "1.0.0-rc.1")
        self.assertEqual(release_version.compute_bumped_version(None, "patch"), "0.0.1")
        self.assertEqual(release_version.compute_bumped_version(None, "minor"), "0.1.0")
        self.assertEqual(release_version.compute_bumped_version(None, "major"), "1.0.0")

        rc5 = parse_semver("1.0.0-rc.5")
        self.assertEqual(release_version.compute_bumped_version(rc5, "rc"), "1.0.0-rc.6")
        self.assertEqual(release_version.compute_bumped_version(rc5, "patch"), "1.0.0")
        self.assertEqual(release_version.compute_bumped_version(rc5, "minor"), "1.1.0")
        self.assertEqual(release_version.compute_bumped_version(rc5, "major"), "2.0.0")

        stable = parse_semver("1.0.0")
        self.assertEqual(release_version.compute_bumped_version(stable, "rc"), "1.0.1-rc.1")
        self.assertEqual(release_version.compute_bumped_version(stable, "patch"), "1.0.1")
        self.assertEqual(release_version.compute_bumped_version(stable, "minor"), "1.1.0")
        self.assertEqual(release_version.compute_bumped_version(stable, "major"), "2.0.0")

        beta = parse_semver("1.0.0-beta.2")
        self.assertEqual(release_version.compute_bumped_version(beta, "rc"), "1.0.0-rc.1")

        # Prerelease identifier sorting higher than 'rc' still bumps monotonically.
        z_pre = parse_semver("1.0.0-z.1")
        bumped_z = release_version.compute_bumped_version(z_pre, "rc")
        self.assertEqual(bumped_z, "1.0.1-rc.1")
        self.assertGreater(parse_semver(bumped_z), z_pre)

        with self.assertRaises(ValueError):
            release_version.compute_bumped_version(stable, "invalid")

    def test_resolve_release_metadata_tags_auto_bump_and_collisions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sha1 = _init_git_repo(root)
            _create_tag(root, "v1.0.0-rc.9")
            sha2 = _commit_file(root, "f1.txt", "a\n")
            _create_tag(root, "v1.0.0-rc.10")
            _create_tag(root, "not-a-semver-tag")
            sha3 = _commit_file(root, "f2.txt", "b\n")

            # SemVer ordering picks rc.10 over rc.9 (not lexicographical).
            meta_rc = release_version.resolve_release_metadata(
                bump="rc", head_sha=sha3, repo_root=root
            )
            self.assertEqual(meta_rc.version, "1.0.0-rc.11")
            self.assertEqual(meta_rc.tag, "v1.0.0-rc.11")
            self.assertTrue(meta_rc.prerelease)

            meta_patch = release_version.resolve_release_metadata(
                bump="patch", head_sha=sha3, repo_root=root
            )
            self.assertEqual(meta_patch.version, "1.0.0")
            self.assertEqual(meta_patch.tag, "v1.0.0")
            self.assertFalse(meta_patch.prerelease)

            # Explicit input tag overrides bump and ref_type="tag" (e.g. graduating an RC tag).
            meta_explicit = release_version.resolve_release_metadata(
                ref_type="tag",
                ref_name="v1.0.0-rc.10",
                input_tag="1.0.0",
                bump="rc",
                head_sha=sha2,
                repo_root=root,
            )
            self.assertEqual(meta_explicit.tag, "v1.0.0")
            self.assertFalse(meta_explicit.prerelease)

            # Tag push mode validates canonical v<semver> tag.
            meta_tag = release_version.resolve_release_metadata(
                ref_type="tag", ref_name="v1.0.0-rc.10", head_sha=sha2, repo_root=root
            )
            self.assertEqual(meta_tag.version, "1.0.0-rc.10")

            # Colliding existing tag on a different commit fails closed.
            with self.assertRaises(ValueError):
                release_version.resolve_release_metadata(
                    input_tag="v1.0.0-rc.9", head_sha=sha3, repo_root=root
                )
            # Idempotent re-run on the same commit succeeds.
            same = release_version.resolve_release_metadata(
                input_tag="v1.0.0-rc.9", head_sha=sha1, repo_root=root
            )
            self.assertEqual(same.tag, "v1.0.0-rc.9")

            # Build metadata in release tags is rejected.
            with self.assertRaises(ValueError):
                release_version.resolve_release_metadata(
                    ref_type="tag", ref_name="v1.0.0+build.1", repo_root=root
                )

            # CLI resolve writes GITHUB_OUTPUT.
            gh_out = root / "gh_output.txt"
            self.assertEqual(
                release_version.main(
                    [
                        "resolve",
                        "--bump",
                        "rc",
                        "--head-sha",
                        sha3,
                        "--repo-root",
                        str(root),
                        "--github-output",
                        str(gh_out),
                    ]
                ),
                0,
            )
            out_text = gh_out.read_text(encoding="utf-8")
            self.assertIn("version=1.0.0-rc.11\n", out_text)
            self.assertIn("tag=v1.0.0-rc.11\n", out_text)
            self.assertIn("prerelease=true\n", out_text)

    def test_release_version_cli_is_stdlib_only(self) -> None:
        self.assertIs(_updater_types.SemVer, SemVer)
        self.assertIs(_updater_types.parse_semver, parse_semver)
        self.assertIs(catalog_net.SemVer, SemVer)
        self.assertIs(catalog_net.parse_semver, parse_semver)

        repo_root = Path(release_version.__file__).resolve().parents[1]
        # Every module executed under `uv run --no-project` in .github/workflows/release.yml
        # must import cleanly with stdlib only (no third-party site-packages).
        probe = (
            "import importlib.util, sys; "
            f"sys.path.insert(0, {str(repo_root)!r}); "
            "assert importlib.util.find_spec('nulz_telemetry') is None, "
            "'site-packages unexpectedly visible under -I -S'; "
            "import nulz, nulz.version, nulz.package_locks, nulz.package_macos, "
            "nulz.package_windows, scripts._release_github, scripts.release_version, "
            "scripts.release_notes, scripts.release_complete_macos; "
            "assert nulz.PRODUCT_SLUG and nulz.PRODUCT_NAME"
        )
        import_check = subprocess.run(
            [sys.executable, "-I", "-S", "-c", probe],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(import_check.returncode, 0, msg=import_check.stderr)

        script = Path(release_version.__file__).resolve()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _init_git_repo(root)
            _create_tag(root, "v1.0.0-rc.5")
            sha = _commit_file(root, "change.txt", "x\n")

            completed = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-S",
                    str(script),
                    "resolve",
                    "--bump",
                    "rc",
                    "--head-sha",
                    sha,
                    "--repo-root",
                    str(root),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, msg=completed.stderr)
            payload = json.loads(completed.stdout)
            self.assertEqual(
                payload,
                {"version": "1.0.0-rc.6", "tag": "v1.0.0-rc.6", "prerelease": True},
            )


if __name__ == "__main__":
    unittest.main()

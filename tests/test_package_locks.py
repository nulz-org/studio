import io
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from nulz import package_locks as locks
from nulz.package_locks import python_version

TARGET = locks.LockTarget(
    "example",
    "requirements-example.txt",
    "requirements-example.lock",
    "x86_64-pc-windows-msvc",
    ("setuptools",),
    ("uptime",),
)
REQUIREMENTS = "python-can[pcan]==4.6.1\n# builds the source distribution\nsetuptools==84.2.1\n"
HASH_A = "sha256:" + "a" * 64
HASH_B = "sha256:" + "b" * 64
HASH_C = "sha256:" + "c" * 64


def lock_text(requirements=REQUIREMENTS, python="3.11", *, can="4.6.1"):
    return locks.header(TARGET, requirements, python) + (
        f"python-can=={can} \\\n"
        f"    --hash={HASH_A} \\\n"
        f"    --hash={HASH_B}\n"
        "    # via -r requirements-example.txt\n"
        "setuptools==84.2.1 \\\n"
        f"    --hash={HASH_C}\n"
        "    # via -r requirements-example.txt\n"
        "uptime==3.0.1 \\\n"
        f"    --hash={HASH_A}\n"
        "    # via python-can\n"
    )


class LockTest(unittest.TestCase):
    def test_a_lock_pins_every_entry_with_its_hashes(self):
        entries = locks.parse_lock(lock_text())
        self.assertEqual(sorted(entries), ["python-can", "setuptools", "uptime"])
        self.assertEqual(entries["python-can"].version, "4.6.1")
        self.assertEqual(entries["python-can"].hashes, (HASH_A, HASH_B))
        self.assertEqual(entries["uptime"].hashes, (HASH_A,))

    def test_a_current_lock_has_no_problems(self):
        self.assertEqual(locks.check_lock(TARGET, REQUIREMENTS, lock_text(), "3.11"), [])

    def test_a_changed_requirement_file_needs_a_new_lock(self):
        changed = REQUIREMENTS.replace("4.6.1", "4.6.2")
        problems = locks.check_lock(TARGET, changed, lock_text(), "3.11")
        self.assertEqual(len(problems), 1)
        self.assertIn("was not generated for the current", problems[0])

    def test_a_lock_of_another_python_is_refused(self):
        problems = locks.check_lock(TARGET, REQUIREMENTS, lock_text(python="3.12"), "3.11")
        self.assertIn("Python 3.11", problems[0])

    def test_a_declared_pin_must_be_locked_at_its_version(self):
        problems = locks.check_lock(TARGET, REQUIREMENTS, lock_text(can="4.6.0"), "3.11")
        self.assertEqual(
            problems,
            [
                (
                    "requirements-example.lock locks python-can 4.6.0, "
                    "requirements-example.txt declares 4.6.1"
                )
            ],
        )

    def test_a_bootstrap_distribution_must_be_declared(self):
        requirements = "python-can[pcan]==4.6.1\n"
        text = lock_text(requirements)
        problems = locks.check_lock(TARGET, requirements, text, "3.11")
        self.assertEqual(
            problems,
            ["requirements-example.txt does not declare bootstrap setuptools"],
        )

    def test_a_source_build_must_be_locked(self):
        text = lock_text().split("uptime==")[0]
        problems = locks.check_lock(TARGET, REQUIREMENTS, text, "3.11")
        self.assertEqual(problems, ["requirements-example.lock does not lock source build uptime"])

    def test_unhashed_and_inexact_entries_are_refused(self):
        with self.assertRaisesRegex(ValueError, "lacks sha256 hashes"):
            locks.parse_lock("wrapt==1.17.3\n")
        with self.assertRaisesRegex(ValueError, "not an exact pin"):
            locks.parse_lock(f"wrapt>=1.17 --hash={HASH_A}\n")
        with self.assertRaisesRegex(ValueError, "not an exact pin"):
            locks.declared_pins("wrapt>=1.17\n")
        with self.assertRaisesRegex(ValueError, "not an exact pin"):
            locks.declared_pins(
                "nulz-gsusb @ http://example.com/nulz_gsusb-0.1.0-py3-none-any.whl\n"
            )
        with self.assertRaisesRegex(ValueError, "not an exact pin"):
            locks.declared_pins("nulz-gsusb @ https://example.com/nulz_gsusb-0.1.0.tar.gz\n")

    def test_direct_https_wheel_pin_is_checked_with_hash(self):
        url = "https://github.com/nulz-org/gs-usb/releases/download/v0.1.0/nulz_gsusb-0.1.0-py3-none-any.whl"
        reqs = REQUIREMENTS + f"nulz-gsusb @ {url}\n"
        lock = lock_text(reqs) + f"nulz-gsusb @ {url} \\\n    --hash={HASH_A}\n"
        self.assertEqual(locks.check_lock(TARGET, reqs, lock, "3.11"), [])
        entries = locks.parse_lock(lock)
        self.assertEqual(entries["nulz-gsusb"].version, f"@ {url}")
        self.assertEqual(locks.expected_installed_version(entries["nulz-gsusb"]), "0.1.0")
        self.assertEqual(locks.expected_installed_version(entries["python-can"]), "4.6.1")
        self.assertEqual(entries["nulz-gsusb"].hashes, (HASH_A,))
        bad_entry = locks.LockEntry(
            "nulz-gsusb",
            "@ https://example.com/other_pkg-0.1.0-py3-none-any.whl",
            (HASH_A,),
            "",
        )
        with self.assertRaisesRegex(ValueError, "does not match package"):
            locks.expected_installed_version(bad_entry)
        drifted = lock.replace("v0.1.0", "v0.1.1")
        problems = locks.check_lock(TARGET, reqs, drifted, "3.11")
        self.assertEqual(len(problems), 1)
        self.assertIn("nulz-gsusb", problems[0])

    def test_bootstrap_text_is_the_lock_entry_of_each_bootstrap_name(self):
        self.assertEqual(
            locks.bootstrap_text(TARGET, lock_text()),
            f"setuptools==84.2.1 \\\n    --hash={HASH_C}\n",
        )
        self.assertEqual(
            locks.parse_lock(locks.bootstrap_text(TARGET, lock_text()))["setuptools"].hashes,
            (HASH_C,),
        )

    def test_the_resolution_targets_one_platform_and_the_project_python(self):
        command = locks.compile_command(locks.TARGET_BY_NAME["windows"], "3.11")
        self.assertEqual(command[:3], ["uv", "pip", "compile"])
        self.assertIn("--generate-hashes", command)
        self.assertIn("--no-config", command)
        self.assertEqual(command[command.index("--python-version") + 1], "3.11")
        self.assertEqual(command[command.index("--python-platform") + 1], "x86_64-pc-windows-msvc")
        self.assertEqual(command[-1], "nulz/requirements-windows.txt")

    def test_the_tracked_locks_follow_their_requirements(self):
        python = python_version()
        for target in locks.TARGETS:
            with self.subTest(target=target.name):
                requirements = (locks.ROOT / target.requirements).read_text(encoding="utf-8")
                lock = (locks.ROOT / target.lock).read_text(encoding="utf-8")
                self.assertEqual(locks.check_lock(target, requirements, lock, python), [])
                entries = locks.parse_lock(lock)
                for name in target.bootstrap:
                    self.assertIn(name, entries)

    def test_the_check_mode_reports_every_lock_problem(self):
        self.assertEqual(locks.main(["--check"]), 0)
        original = locks._read

        def changed(relative: str) -> str:
            return original(relative) + ("\nextra==1.0\n" if relative.endswith(".txt") else "")

        with patch.object(locks, "_read", changed):
            self.assertEqual(len(locks.check_locks(python_version())), len(locks.TARGETS))
            with redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(locks.main(["--check"]), 1)
        self.assertIn("was not generated for the current", stderr.getvalue())

    def test_forbidden_packages_are_refused_in_requirements_and_locks(self):
        for forbidden in ("PySide6", "PySide6-Addons", "pyqtgraph", "numpy"):
            with self.subTest(forbidden=forbidden):
                reqs = REQUIREMENTS + f"{forbidden}==1.0.0\n"
                lock = lock_text(reqs) + f"{locks.normalize(forbidden)}==1.0.0 --hash={HASH_A}\n"
                problems = locks.check_lock(TARGET, reqs, lock, "3.11")
                self.assertTrue(any("forbidden package" in p for p in problems))

    def test_check_lock_rejects_mismatched_direct_wheel_filename(self):
        bad_url = "https://example.com/numpy-2.0.0-py3-none-any.whl"
        reqs = REQUIREMENTS + f"safe-pkg @ {bad_url}\n"
        lock = lock_text(reqs) + f"safe-pkg @ {bad_url} \\\n    --hash={HASH_A}\n"
        problems = locks.check_lock(TARGET, reqs, lock, "3.11")
        self.assertTrue(any("does not match package" in p for p in problems))

    def test_project_forbidden_packages_checked_in_pyproject_and_uv_lock(self):
        pyproject = (
            '[project]\nname = "demo"\ndependencies = ["numpy>=2.0"]\n'
            '[dependency-groups]\ndev = ["pyqtgraph==0.13"]\n'
        )
        uv_lock = '[[package]]\nname = "pyside6-addons"\nversion = "6.11.2"\n'
        problems = locks.check_project_forbidden_packages(pyproject, uv_lock)
        self.assertEqual(len(problems), 3)
        self.assertTrue(any("numpy" in p for p in problems))
        self.assertTrue(any("pyqtgraph" in p for p in problems))
        self.assertTrue(any("pyside6-addons" in p for p in problems))

    def test_qt_pin_parity_rejects_mismatched_target_version(self):
        qt_reqs = "PySide6-Essentials==6.12.0\nPySide6-QtAds==5.1.1.1\nshiboken6==6.12.0\n"
        good = {
            locks.QT_REQUIREMENTS: qt_reqs,
            "nulz/requirements-windows.txt": (
                "PySide6-Essentials==6.12.0\nPySide6-QtAds==5.1.1.1\nshiboken6==6.12.0\npython-can[pcan]==4.6.1\n"
            ),
        }
        self.assertEqual(locks.check_qt_parity(good, qt_reqs), [])
        drifted = {
            locks.QT_REQUIREMENTS: qt_reqs,
            "nulz/requirements-windows.txt": (
                "PySide6-Essentials==6.10.0\nPySide6-QtAds==5.1.1.1\nshiboken6==6.12.0\n"
            ),
        }
        problems = locks.check_qt_parity(drifted, qt_reqs)
        self.assertEqual(len(problems), 1)
        self.assertIn("pyside6-essentials==6.10.0", problems[0])

    def test_darwin_compile_env_sets_deployment_target(self):
        mac_env = locks.compile_env(locks.TARGET_BY_NAME["macos-build"], {})
        self.assertEqual(mac_env.get("MACOSX_DEPLOYMENT_TARGET"), locks.MACOSX_DEPLOYMENT_TARGET)
        win_env = locks.compile_env(locks.TARGET_BY_NAME["windows"], {})
        self.assertNotIn("MACOSX_DEPLOYMENT_TARGET", win_env)

    def test_all_four_targets_lock_matching_pyside6_essentials_only(self):
        self.assertEqual(
            [target.name for target in locks.TARGETS],
            ["windows", "macos", "macos-build", "qt-test-linux"],
        )
        qt_pins = locks.declared_pins(locks._read(locks.QT_REQUIREMENTS))
        for target in locks.TARGETS:
            entries = locks.parse_lock(locks._read(target.lock))
            self.assertEqual(entries["pyside6-essentials"].version, qt_pins["pyside6-essentials"])
            self.assertEqual(entries["pyside6-qtads"].version, qt_pins["pyside6-qtads"])
            self.assertEqual(entries["shiboken6"].version, qt_pins["shiboken6"])
            for forbidden in locks.FORBIDDEN_PACKAGES:
                self.assertNotIn(forbidden, entries)


if __name__ == "__main__":
    unittest.main()

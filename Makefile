SHELL := /bin/bash
PYTHON ?= python3
UV ?= uv
QT_ENV ?= tmp/qt-test-env
MACOS_BUILD_ENV ?= tmp/macos-build
WINDOWS_BUILD_ENV ?= tmp/windows-build

.PHONY: help check test test-qt locks-check locks-write package-macos package-windows

help:
	@echo "nulz workbench targets:"
	@echo "  make check            Run hygiene, version/brand, toolkit-free, and lock checks"
	@echo "  make test             Run toolkit-free unit tests"
	@echo "  make test-qt          Run offscreen Qt UI tests and --smoke-test in an isolated venv"
	@echo "  make locks-check      Verify all nulz/requirements-*.lock files"
	@echo "  make locks-write      Regenerate all nulz/requirements-*.lock files via uv"
	@echo "  make package-macos    Build and verify the macOS arm64 .app archive"
	@echo "  make package-windows  Build and verify the Windows x64 Inno Setup installer"

check:
	$(PYTHON) scripts/check_hygiene.py

test:
	$(UV) run pytest -q

test-qt:
	@set -euo pipefail; \
	py_ver="$$($(PYTHON) -c 'from nulz.package_locks import python_version; print(python_version())')"; \
	if [[ ! -x "$(QT_ENV)/bin/python" ]]; then \
		$(UV) venv --no-config --python "$$py_ver" "$(QT_ENV)"; \
		if [[ "$$(uname -s)" == "Linux" ]]; then \
			$(UV) pip install --no-config --python "$(QT_ENV)/bin/python" \
				--require-hashes --no-deps --only-binary :all: \
				-r nulz/requirements-qt-test-linux.lock; \
		else \
			$(UV) pip install --no-config --python "$(QT_ENV)/bin/python" \
				-r nulz/requirements-qt.txt; \
		fi; \
		$(UV) pip install --no-config --python "$(QT_ENV)/bin/python" pytest; \
	fi; \
	QT_QPA_PLATFORM=offscreen "$(QT_ENV)/bin/python" -m pytest -q qt_tests; \
	QT_QPA_PLATFORM=offscreen "$(QT_ENV)/bin/python" -m nulz --smoke-test --expect-qpa offscreen

locks-check:
	$(PYTHON) nulz/package_locks.py --check

locks-write:
	$(PYTHON) nulz/package_locks.py --write

package-macos:
	@set -euo pipefail; \
	$(UV) run --no-project python nulz/package_macos.py --prepare-environment "$(MACOS_BUILD_ENV)"; \
	archive="$$("$(MACOS_BUILD_ENV)/bin/python" -c 'from nulz import PRODUCT_SLUG, __version__; print(f"{PRODUCT_SLUG}-v{__version__}-macos-arm64.zip")')"; \
	"$(MACOS_BUILD_ENV)/bin/python" nulz/package_macos.py --force --output "tmp/$$archive"

package-windows:
	@set -euo pipefail; \
	$(UV) run --no-project python nulz/package_windows.py --prepare-environment "$(WINDOWS_BUILD_ENV)"; \
	installer="$$("$(WINDOWS_BUILD_ENV)/Scripts/python.exe" -c 'from nulz import PRODUCT_SLUG, __version__; print(f"{PRODUCT_SLUG}-v{__version__}-windows-x64-setup.exe")')"; \
	"$(WINDOWS_BUILD_ENV)/Scripts/python.exe" nulz/package_windows.py --force --output "tmp/$$installer"

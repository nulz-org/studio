SHELL := /bin/bash
UV ?= uv
UV_RUN ?= $(UV) run --frozen
QT_ENV ?= tmp/qt-test-env
QT_ENV_STAMP := $(QT_ENV)/.nulz-qt-env.stamp
MACOS_BUILD_ENV ?= tmp/macos-build
WINDOWS_BUILD_ENV ?= tmp/windows-build

.PHONY: help check static-check hygiene lint format-check typecheck typecheck-qt check-deps check-deadcode check-file-limits check-shell check-workflows check-toml hooks-install test test-qt demo-gif locks-check locks-write package-macos package-windows release-complete-macos _qt-env

help:
	@echo "nulz workbench targets:"
	@echo "  make check              Run hygiene, file limits, locks, and full static analysis"
	@echo "  make static-check       Run ruff, format, ty (core), deptry, vulture, shellcheck, actionlint, tombi"
	@echo "  make hygiene            Run repository hygiene, boundary, lock, and file-limit checks"
	@echo "  make lint               Run ruff check across the repository"
	@echo "  make format-check       Run ruff format --check across the repository"
	@echo "  make typecheck          Run strict ty type checking on toolkit-free core, tests, and scripts"
	@echo "  make typecheck-qt       Run strict ty type checking on Qt UI and Qt tests in the locked Qt venv"
	@echo "  make check-deps         Run deptry dependency checks"
	@echo "  make check-deadcode     Run vulture dead-code detection"
	@echo "  make check-file-limits  Enforce [tool.file_limits] physical line-count limits"
	@echo "  make check-shell        Run shellcheck on tracked and untracked shell scripts"
	@echo "  make check-workflows    Run actionlint (with shellcheck) on GitHub Actions workflows"
	@echo "  make check-toml         Run tombi lint across tracked TOML files"
	@echo "  make hooks-install      Install local pre-commit hooks from .pre-commit-config.yaml"
	@echo "  make test               Run toolkit-free unit tests"
	@echo "  make test-qt            Run offscreen Qt UI tests, Qt ty check, and --smoke-test in an isolated venv"
	@echo "  make demo-gif           Rebuild docs/assets/demo.gif deterministically offscreen (requires ffmpeg)"
	@echo "  make locks-check        Verify all nulz/requirements-*.lock files"
	@echo "  make locks-write        Regenerate all nulz/requirements-*.lock files via uv"
	@echo "  make package-macos      Build and verify the macOS arm64 .app archive"
	@echo "  make package-windows    Build and verify the Windows x64 Inno Setup installer"
	@echo "  make release-complete-macos  Build macOS archive and publish local-draft release (TAG=vX.Y.Z)"

hygiene:
	$(UV_RUN) python scripts/check_hygiene.py

lint:
	$(UV_RUN) ruff check .

format-check:
	$(UV_RUN) ruff format --check .

typecheck:
	$(UV_RUN) ty check \
		--exclude nulz/qt_ui \
		--exclude qt_tests \
		--exclude nulz/plugins/dbc_can/plugin.py \
		--exclude nulz/plugins/starter_template/plugin.py \
		--exclude scripts/_demo_gif/capture.py
	$(UV_RUN) ty check --python-platform win32 \
		--exclude nulz/qt_ui \
		--exclude qt_tests \
		--exclude nulz/plugins/dbc_can/plugin.py \
		--exclude nulz/plugins/starter_template/plugin.py \
		--exclude scripts/_demo_gif/capture.py

_qt-env:
	@set -euo pipefail; \
	os_name="$$(uname -s)"; \
	arch_name="$$(uname -m)"; \
	case "$$os_name" in MINGW*|MSYS*|CYGWIN*) qt_py="$(QT_ENV)/Scripts/python.exe" ;; *) qt_py="$(QT_ENV)/bin/python" ;; esac; \
	pytest_spec="pytest>=8.3,<9"; \
	py_ver="$$($(UV_RUN) python -c 'from nulz.package_locks import python_version; print(python_version())')"; \
	spec_hash="$$($(UV_RUN) python -c 'import hashlib, pathlib, sys; h = hashlib.sha256(); [h.update((a + "\0").encode()) for a in sys.argv[1:]]; [h.update(pathlib.Path(p).read_bytes()) for p in ("nulz/requirements-qt.txt", "nulz/requirements-qt-test-linux.lock", "packages/nulz-studio-sdk/pyproject.toml")]; print(h.hexdigest())' "$$py_ver" "$$os_name" "$$arch_name" "$$pytest_spec")"; \
	if [[ ! -x "$$qt_py" ]] || [[ ! -f "$(QT_ENV_STAMP)" ]] || [[ "$$(cat "$(QT_ENV_STAMP)")" != "$$spec_hash" ]]; then \
		rm -rf "$(QT_ENV)"; \
		$(UV) venv --no-config --python "$$py_ver" "$(QT_ENV)"; \
		if [[ "$$os_name" == "Linux" ]]; then \
			$(UV) pip install --no-config --python "$$qt_py" \
				--require-hashes --no-deps --only-binary :all: \
				-r nulz/requirements-qt-test-linux.lock; \
		else \
			$(UV) pip install --no-config --python "$$qt_py" \
				-r nulz/requirements-qt.txt; \
		fi; \
		$(UV) pip install --no-config --python "$$qt_py" --no-deps -e ./packages/nulz-studio-sdk; \
		$(UV) pip install --no-config --python "$$qt_py" "$$pytest_spec"; \
		$(UV) pip check --no-config --python "$$qt_py"; \
		printf '%s\n' "$$spec_hash" > "$(QT_ENV_STAMP)"; \
	fi

typecheck-qt: _qt-env
	$(UV_RUN) ty check --python "$(QT_ENV)" \
		nulz/qt_ui qt_tests nulz/plugins/dbc_can/plugin.py nulz/plugins/starter_template/plugin.py scripts/_demo_gif/capture.py

check-deps:
	$(UV_RUN) deptry .
	$(UV_RUN) deptry --config packages/nulz-studio-sdk/pyproject.toml packages/nulz-studio-sdk

check-deadcode:
	$(UV_RUN) vulture

check-file-limits:
	$(UV_RUN) python scripts/check_file_limits.py

check-shell:
	@set -euo pipefail; \
	files=(); \
	if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then \
		while IFS= read -r -d '' f; do \
			[[ -f "$$f" && ! -L "$$f" ]] && files+=("$$f"); \
		done < <(git ls-files -z --cached --others --exclude-standard -- '*.sh'); \
	else \
		while IFS= read -r -d '' f; do \
			[[ -f "$$f" && ! -L "$$f" ]] && files+=("$$f"); \
		done < <(find . -path './.git' -prune -o -path './.venv' -prune -o -path './tmp' -prune -o -path './dist' -prune -o -path './build' -prune -o -type f -name '*.sh' -print0); \
	fi; \
	if (( $${#files[@]} > 0 )); then \
		$(UV_RUN) shellcheck -- "$${files[@]}"; \
	fi

check-workflows:
	$(UV_RUN) actionlint -shellcheck shellcheck

check-toml:
	$(UV_RUN) tombi lint --offline --error-on-warnings

static-check: lint format-check typecheck check-deps check-deadcode check-file-limits check-shell check-workflows check-toml

check: hygiene static-check

hooks-install:
	$(UV_RUN) pre-commit install

test:
	$(UV_RUN) pytest -q

test-qt: typecheck-qt
	@set -euo pipefail; \
	case "$$(uname -s)" in MINGW*|MSYS*|CYGWIN*) qt_py="$(QT_ENV)/Scripts/python.exe" ;; *) qt_py="$(QT_ENV)/bin/python" ;; esac; \
	QT_QPA_PLATFORM=offscreen "$$qt_py" -m pytest -q qt_tests; \
	QT_QPA_PLATFORM=offscreen "$$qt_py" -m nulz --smoke-test --expect-qpa offscreen

demo-gif: _qt-env
	@set -euo pipefail; \
	case "$$(uname -s)" in MINGW*|MSYS*|CYGWIN*) qt_py="$(QT_ENV)/Scripts/python.exe" ;; *) qt_py="$(QT_ENV)/bin/python" ;; esac; \
	QT_QPA_PLATFORM=offscreen QT_SCALE_FACTOR=1 QT_AUTO_SCREEN_SCALE_FACTOR=0 QT_ENABLE_HIGHDPI_SCALING=0 TZ=UTC LC_ALL=C.UTF-8 \
		"$$qt_py" scripts/build_demo_gif.py \
		$(if $(strip $(OUTPUT)),--output "$(OUTPUT)",) \
		$(if $(strip $(SCENES)),--scenes "$(SCENES)",) \
		$(if $(strip $(FPS)),--fps "$(FPS)",) \
		$(if $(strip $(FRAMES_PER_SCENE)),--frames-per-scene "$(FRAMES_PER_SCENE)",) \
		$(if $(filter 1 true TRUE yes YES on ON,$(strip $(VERIFY_DETERMINISM))),--verify-determinism,)

locks-check:
	$(UV_RUN) python nulz/package_locks.py --check

locks-write:
	$(UV_RUN) python nulz/package_locks.py --write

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

release-complete-macos:
	@set -euo pipefail; \
	if [[ -z "$${TAG:-}" ]]; then \
		echo "Usage: make release-complete-macos TAG=vX.Y.Z" >&2; \
		exit 2; \
	fi; \
	$(UV) run --no-project python scripts/release_complete_macos.py \
		--tag "$${TAG}" \
		--build-env "$(MACOS_BUILD_ENV)"

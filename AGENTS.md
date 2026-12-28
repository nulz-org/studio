# nulz studio - Contributor and Agent Rules

Repository: `nulz-org/studio`
Product: **`nulz studio`** (universal multi-ECU telemetry, ROM calibration, flashing, log analysis, and AI/MCP desktop workbench).

- If `AGENTS.local.md` exists in the repository root, read and apply it as machine-local rules alongside this file (re-read it after context compaction).

---

## Core Architectural Boundaries

1. **100% Universal Core**:
   - Keep `nulz/` core modules, `tests/`, `qt_tests/`, `scripts/`, CI workflows, and packaging completely vendor- and ECU-agnostic.
   - Do not hardcode vehicle platforms, OEM part numbers, or vendor-specific flashers/protocols inside core code. Platform-specific capabilities belong in external plugins (or explicitly opt-in built-in plugins with `default_enabled = false`).
   - The only permitted declarative reference to external platform plugin packs lives in `nulz/plugins/plugin-catalog.json`.
   - Enforced automatically by `python3 scripts/check_hygiene.py`.

2. **Strict Toolkit-Free Core Engine**:
   - Modules under `nulz/` outside `nulz/qt_ui/` must never import `PySide6`, `PySide6QtAds`, or `shiboken6` at module top level.
   - Core logic, protocols, transports, ROM engine, flashing state machine, updater, MCP server, and agent engines must remain testable without any Qt installation.
   - Enforced automatically by `python3 scripts/check_hygiene.py` and `make test`.

3. **Pure QPainter Desktop UI**:
   - Desktop UI renders charts, gauges, and ROM views directly with `QPainter` on `PySide6-Essentials`, `PySide6-QtAds`, and `shiboken6` for predictable performance on low-end hardware without GPU/OpenGL or WebEngine overhead.

4. **Single-Source Identity and Tag-Driven Version Ownership**:
   - Brand constants (`PRODUCT_NAME`, `PRODUCT_SLUG`, `GITHUB_REPO`, `BUNDLE_IDENTIFIER`, `PLUGIN_ENTRYPOINT_GROUP`, `MCP_DASHBOARD_SERVER_NAME`) live exclusively in `nulz/brand.py` and are re-exported by `nulz/__init__.py`.
   - Release versions are owned solely by SemVer Git tags (`vX.Y.Z` / `vX.Y.Z-rc.N`) or `workflow_dispatch` inputs in `.github/workflows/release.yml`, so no files need to be edited to cut a release. `pyproject.toml` keeps static placeholder `version = "0.0.0"`, and `nulz/__init__.py` resolves `__version__` dynamically via `nulz/version.py` (baked `_version.txt` only in packaged apps; `NULZ_VERSION` env -> `_version.txt` -> `git describe` -> `"0.0.0"` in source checkouts).

---

## SemVer v1 Policy

- `nulz` follows strict SemVer 2.0.0 starting at `1.0.0`:
  - **MAJOR**: Breaking changes to Plugin API (`PLUGIN_API_VERSION`), workspace/settings schemas, CLI flags, or MCP contracts.
  - **MINOR**: Backward-compatible workbench features, new widgets, core protocol additions, or additive Plugin API extensions.
  - **PATCH**: Bug fixes, performance improvements, and lock/build maintenance.
- Independent plugins manage their own SemVer versions and declare `api_version = "1.0"` compatibility. Any behavior, contract, or bundled-data change in a plugin should bump its SemVer (`plugin.toml` `version` and manifest `version`); `check_plugin_updates()` also detects rolling build updates with identical SemVer via `release_tag` and `SHA256SUMS.txt` digest comparison.
- **`nulz-studio-sdk` (`packages/nulz-studio-sdk/`)**:
  - Follows strict SemVer 2.0.0 with parity enforced across `packages/nulz-studio-sdk/pyproject.toml` (`version`), `packages/nulz-studio-sdk/src/nulz_studio_sdk/__init__.py` (`__version__`), `PLUGIN_API_VERSION` (`MAJOR.MINOR`), and `uv.lock`, and is published to PyPI by `sdk-vX.Y.Z` tags via `.github/workflows/release-sdk.yml`.
  - Maintain `packages/nulz-studio-sdk/CHANGELOG.md` in Keep a Changelog format: every PR changing the SDK public API, contracts, or version must update `packages/nulz-studio-sdk/CHANGELOG.md` in the same PR, and release PRs must move entries under `## [X.Y.Z] - YYYY-MM-DD` with updated comparison links before tagging `sdk-vX.Y.Z`.
  - Companion `nulz` Python libraries (`nulz-sm2`, `nulz-gsusb`, `nulz-telemetry`) enforce the same SemVer and `CHANGELOG.md` policy in their respective repositories.

---

## Required Verification Gates

Run relevant gates locally before committing; all three run in `.github/workflows/verify.yml`:

| Gate | Command | Scope |
| --- | --- | --- |
| Hygiene & Locks | `make check` (`python3 scripts/check_hygiene.py`) | Version parity, brand ownership, lock validity, zero vendor tails, toolkit-free AST boundary |
| Unit Tests | `make test` (`uv run pytest -q`) | All toolkit-free tests under `tests/` |
| Qt Offscreen Tests | `make test-qt` | Isolated locked Qt venv, `qt_tests/`, and `python -m nulz --smoke-test --expect-qpa offscreen` |

When updating any `nulz/requirements-*.txt` file, regenerate all four lock files via `make locks-write` and verify `make locks-check` passes.

---

## Code Style & Git Conventions

- All repository code, docstrings, comments, documentation, and commit messages are written in clean, neutral, professional English.
- Never commit or push directly to `master` (`master` is branch-protected). Always create a dedicated branch (for example, `feat/...`, `fix/...`, `chore/...`) and merge changes via a pull request.
- Use Conventional Commits: `type(scope): concise present-tense description` (for example, `feat(plugins): add catalog SHA-256 verification`, `fix(rom): preserve mirror parity on undo`, `docs(architecture): document flash preflight states`).
- Do not include AI, model, or tool attribution trailers or footers in commits, code, or documentation.
- Keep pull requests and commits focused on a single coherent subsystem, with targeted tests covering new behavior and edge cases.

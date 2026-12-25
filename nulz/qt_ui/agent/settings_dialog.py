"""AgentSettingsDialog for configuring local CLI engine, models, policies, and MCP options."""

from __future__ import annotations

import contextlib
import threading
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from nulz.agent.cli_discovery import (
    ResolvedBinary,
    invalidate_discovery_cache,
    resolve_engine_binary_info,
    source_label,
)
from nulz.brand import MCP_DASHBOARD_SERVER_NAME
from nulz.qt_ui.services import resolve_dialog_service
from nulz.qt_ui.theme import configure_form_layout
from nulz.qt_ui.ui_ids import set_ui_ids
from nulz.settings import (
    AGENT_ENGINES,
    CLI_TOOL_POLICIES,
    MCP_SCOPES,
    ROM_EDIT_POLICIES,
    AgentSettings,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.agent.types import ModelCatalog
    from nulz.qt_ui.services import DialogService

ENGINE_LABELS: dict[str, str] = {
    "": "(Select local CLI engine...)",
    "codex": "Codex CLI (codex app-server)",
    "claude": "Claude Code CLI (claude stream-json)",
    "antigravity": "Antigravity CLI (agy acp)",
    "cursor": "Cursor Agent CLI (cursor-agent acp)",
    "opencode": "OpenCode CLI (opencode acp + serve)",
    "kimi": "Kimi Code CLI (kimi acp)",
}


class AgentSettingsDialog(QDialog):
    """Configuration dialog for the embedded chat agent and local MCP server."""

    _models_loaded = Signal(int, object, str)
    _binary_resolved = Signal(int, str, object)

    def __init__(
        self,
        current: AgentSettings,
        *,
        on_load_models: Callable[[str, str], ModelCatalog] | None = None,
        dialogs: DialogService | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._initial = current
        self._dialogs = dialogs
        self._cli_paths = dict(current.cli_paths)
        self._model_by_engine: dict[str, str] = {}
        self._effort_by_engine: dict[str, str] = {}
        self._fast_by_engine: dict[str, bool] = {}
        self._seed_engine_profiles(current)

        self._on_load_models = on_load_models
        self._catalog: ModelCatalog | None = None
        self._result: AgentSettings | None = None
        self._load_seq: int = 0
        self._binary_probe_seq: int = 0
        self._last_probed_key: tuple[str, str] | None = None
        self._load_request_meta: tuple[int, int, str] | None = None
        self._closed: bool = False

        self.setWindowTitle("Agent & MCP Settings")
        self.setModal(True)
        self.setMinimumWidth(620)

        self._models_loaded.connect(self._apply_loaded_catalog)
        self._binary_resolved.connect(self._apply_binary_probe)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        root.addWidget(self._build_engine_group(current))
        root.addWidget(self._build_policy_group(current))
        root.addWidget(self._build_mcp_group(current))
        root.addWidget(self._build_button_box())

        set_ui_ids(
            (
                (self, "dialog.agent_settings"),
                (self.engine_combo, "dialog.agent_settings.engine"),
                (self.binary_edit, "dialog.agent_settings.binary"),
                (self.detect_bin_btn, "dialog.agent_settings.detect_btn"),
                (self.browse_bin_btn, "dialog.agent_settings.browse_btn"),
                (self.model_combo, "dialog.agent_settings.model"),
                (self.load_models_btn, "dialog.agent_settings.load_models_btn"),
                (self.effort_combo, "dialog.agent_settings.effort"),
                (self.mcp_scope_combo, "dialog.agent_settings.mcp_scope"),
                (self.tool_policy_combo, "dialog.agent_settings.tool_policy"),
                (self.rom_policy_combo, "dialog.agent_settings.rom_policy"),
                (self.mcp_auto_start_check, "dialog.agent_settings.mcp_auto_start"),
                (self.mcp_port_spin, "dialog.agent_settings.mcp_port"),
                (self.repo_root_edit, "dialog.agent_settings.repo_root"),
                (self.cancel_btn, "dialog.agent_settings.cancel_btn"),
                (self.save_btn, "dialog.agent_settings.save_btn"),
            )
        )
        has_engine = bool(current.engine)
        self.binary_edit.setEnabled(has_engine)
        self.browse_bin_btn.setEnabled(has_engine)
        self.load_models_btn.setEnabled(has_engine)
        self.detect_bin_btn.setEnabled(has_engine)
        self.adjustSize()
        if current.engine and self._on_load_models is not None:
            QTimer.singleShot(0, self, self._start_initial_load_models)
        elif current.engine:
            QTimer.singleShot(0, self, self._start_initial_binary_probe)

    def _seed_engine_profiles(self, current: AgentSettings) -> None:
        for p_eng, prof in (current.engine_profiles or {}).items():
            if prof.get("model"):
                self._model_by_engine[p_eng] = str(prof["model"])
            if prof.get("effort"):
                self._effort_by_engine[p_eng] = str(prof["effort"])
            self._fast_by_engine[p_eng] = bool(prof.get("fast", False))
        if current.engine:
            if current.model:
                self._model_by_engine[current.engine] = current.model
            if current.effort:
                self._effort_by_engine[current.engine] = current.effort
            self._fast_by_engine[current.engine] = bool(current.fast)

    def _build_engine_group(self, current: AgentSettings) -> QGroupBox:
        eng_box = QGroupBox("Local CLI Engine && Model", self)
        eng_form = configure_form_layout(QFormLayout(eng_box), spacing=8)

        self.engine_combo = QComboBox(eng_box)
        self.engine_combo.addItem(ENGINE_LABELS[""], "")
        for key in AGENT_ENGINES:
            self.engine_combo.addItem(ENGINE_LABELS.get(key, key), key)
        idx = self.engine_combo.findData(current.engine)
        self.engine_combo.setCurrentIndex(max(0, idx))
        self.engine_combo.currentIndexChanged.connect(self._on_engine_changed)
        eng_form.addRow("CLI Engine:", self.engine_combo)

        bin_row = QHBoxLayout()
        bin_row.setSpacing(8)
        self.binary_edit = QLineEdit(eng_box)
        self.binary_edit.setPlaceholderText(
            "Auto-locate on PATH / OS-native locations (or specify explicit path)"
        )
        self.binary_edit.setText(self._cli_paths.get(current.engine, ""))
        self.binary_edit.textEdited.connect(self._on_binary_edited)
        self.binary_edit.editingFinished.connect(self._on_binary_editing_finished)
        bin_row.addWidget(self.binary_edit, 1)
        self.detect_bin_btn = QPushButton("Detect", eng_box)
        self.detect_bin_btn.setToolTip(
            "Re-scan PATH and OS-native locations (invalidates discovery cache)"
        )
        self.detect_bin_btn.clicked.connect(lambda: self.trigger_binary_probe(force_refresh=True))
        bin_row.addWidget(self.detect_bin_btn)
        self.browse_bin_btn = QPushButton("Browse...", eng_box)
        self.browse_bin_btn.clicked.connect(self._browse_binary)
        bin_row.addWidget(self.browse_bin_btn)
        eng_form.addRow("Binary Path:", bin_row)

        self.binary_status_label = QLabel("", eng_box)
        self.binary_status_label.setWordWrap(True)
        self.binary_status_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
        )
        eng_form.addRow("", self.binary_status_label)

        self._add_model_and_effort_rows(eng_box, eng_form, current)
        return eng_box

    def _add_model_and_effort_rows(
        self, eng_box: QGroupBox, eng_form: QFormLayout, current: AgentSettings
    ) -> None:
        model_row = QHBoxLayout()
        model_row.setSpacing(8)
        self.model_combo = QComboBox(eng_box)
        self.model_combo.setEditable(False)
        if current.model:
            self.model_combo.addItem(current.model, current.model)
        else:
            self.model_combo.addItem("(engine default)", "")
        self.model_combo.currentIndexChanged.connect(self._on_model_changed)
        model_row.addWidget(self.model_combo, 1)

        self.load_models_btn = QPushButton("Refresh Models", eng_box)
        self.load_models_btn.clicked.connect(lambda: self.trigger_load_models(force_refresh=True))
        model_row.addWidget(self.load_models_btn)
        eng_form.addRow("Model:", model_row)

        eff_row = QHBoxLayout()
        eff_row.setSpacing(10)
        self.effort_combo = QComboBox(eng_box)
        self.effort_combo.setEditable(False)
        self._populate_effort_options(("low", "medium", "high", "xhigh"), selected=current.effort)
        self.effort_combo.currentIndexChanged.connect(self._on_effort_changed)
        eff_row.addWidget(self.effort_combo, 1)

        self.fast_check = QCheckBox("Fast mode", eng_box)
        self.fast_check.setChecked(bool(current.fast))
        self.fast_check.toggled.connect(self._on_fast_toggled)
        eff_row.addWidget(self.fast_check)
        eng_form.addRow("Effort / Speed:", eff_row)

        self.auto_compact_check = QCheckBox(
            "Auto-compact context automatically when usage reaches >= 80%", eng_box
        )
        self.auto_compact_check.setChecked(bool(current.auto_compact))
        eng_form.addRow("", self.auto_compact_check)

        self.notifications_check = QCheckBox(
            "Show native desktop notifications when agent finishes or awaits input", eng_box
        )
        self.notifications_check.setChecked(bool(current.desktop_notifications))
        eng_form.addRow("", self.notifications_check)

        self.model_status_label = QLabel(
            "Click 'Refresh Models' to query available models from the selected CLI.", eng_box
        )
        self.model_status_label.setWordWrap(True)
        self.model_status_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.model_status_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
        )
        eng_form.addRow("", self.model_status_label)

    def _build_policy_group(self, current: AgentSettings) -> QGroupBox:
        pol_box = QGroupBox("MCP Inheritance && Tool Policies", self)
        pol_form = configure_form_layout(QFormLayout(pol_box), spacing=8)

        self.mcp_scope_combo = QComboBox(pol_box)
        scope_labels = {
            "inherit_harness": (
                f"Inherit user CLI MCP servers + add {MCP_DASHBOARD_SERVER_NAME} (Recommended)"
            ),
            "dashboard_only": "Dashboard MCP only (isolate from user harness MCP)",
        }
        for key in MCP_SCOPES:
            self.mcp_scope_combo.addItem(scope_labels.get(key, key), key)
        self.mcp_scope_combo.setCurrentIndex(
            max(0, self.mcp_scope_combo.findData(current.mcp_scope))
        )
        pol_form.addRow("MCP Scope:", self.mcp_scope_combo)

        self.tool_policy_combo = QComboBox(pol_box)
        tool_labels = {
            "allow_all": "Allow all (auto-approve all MCP servers & local CLI tools)",
            "read_only": "Read-only local CLI + auto-approve dashboard MCP, ask others",
            "ask": "Ask confirmation for external MCP & local CLI tools",
            "mcp_only": "MCP tools only (block all local CLI shell/FS tools)",
        }
        for key in CLI_TOOL_POLICIES:
            self.tool_policy_combo.addItem(tool_labels.get(key, key), key)
        self.tool_policy_combo.setCurrentIndex(
            max(0, self.tool_policy_combo.findData(current.cli_tool_policy))
        )
        pol_form.addRow("Tool Permissions:", self.tool_policy_combo)

        self.rom_policy_combo = QComboBox(pol_box)
        rom_labels = {
            "direct_in_memory": "Direct in-memory ROM edits with Undo toast (Recommended)",
            "confirm": "Require confirmation before each ROM edit",
        }
        for key in ROM_EDIT_POLICIES:
            self.rom_policy_combo.addItem(rom_labels.get(key, key), key)
        self.rom_policy_combo.setCurrentIndex(
            max(0, self.rom_policy_combo.findData(current.rom_edit_policy))
        )
        pol_form.addRow("ROM Edit Policy:", self.rom_policy_combo)
        return pol_box

    def _build_mcp_group(self, current: AgentSettings) -> QGroupBox:
        mcp_box = QGroupBox("Local MCP Server", self)
        mcp_form = configure_form_layout(QFormLayout(mcp_box), spacing=8)

        port_row = QHBoxLayout()
        port_row.setSpacing(10)
        self.mcp_auto_start_check = QCheckBox("Auto-start MCP server on launch", mcp_box)
        self.mcp_auto_start_check.setChecked(bool(current.mcp_auto_start))
        port_row.addWidget(self.mcp_auto_start_check, 1)
        self.mcp_port_spin = QSpinBox(mcp_box)
        self.mcp_port_spin.setRange(0, 65535)
        self.mcp_port_spin.setValue(int(current.mcp_port))
        self.mcp_port_spin.setToolTip("Preferred loopback port (0 = ephemeral)")
        port_row.addWidget(QLabel("Port:", mcp_box))
        port_row.addWidget(self.mcp_port_spin)
        mcp_form.addRow("", port_row)

        repo_row = QHBoxLayout()
        repo_row.setSpacing(8)
        self.repo_root_edit = QLineEdit(mcp_box)
        self.repo_root_edit.setPlaceholderText("Auto-detect repository checkout (optional)")
        self.repo_root_edit.setText(current.repo_root)
        repo_row.addWidget(self.repo_root_edit, 1)
        browse_repo = QPushButton("Browse...", mcp_box)
        browse_repo.clicked.connect(self._browse_repo_root)
        repo_row.addWidget(browse_repo)
        mcp_form.addRow("Repo Root:", repo_row)
        return mcp_box

    def _build_button_box(self) -> QDialogButtonBox:
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel, self)
        self.cancel_btn = box.button(QDialogButtonBox.StandardButton.Cancel)
        self.save_btn = box.addButton("Save Settings", QDialogButtonBox.ButtonRole.AcceptRole)
        self.save_btn.setDefault(True)
        self.save_btn.clicked.connect(self._on_save)
        box.rejected.connect(self.reject)
        return box

    def done(self, result: int) -> None:
        self._closed = True
        self._load_seq += 1
        self._binary_probe_seq += 1
        super().done(result)

    def _start_initial_load_models(self) -> None:
        if not self._closed:
            self.trigger_load_models(force_refresh=False)

    def _start_initial_binary_probe(self) -> None:
        if not self._closed:
            self.trigger_binary_probe(force_refresh=False)

    def _populate_effort_options(
        self,
        efforts: tuple[str, ...] | list[str],
        *,
        selected: str = "",
    ) -> None:
        with QSignalBlocker(self.effort_combo):
            self.effort_combo.clear()
            self.effort_combo.addItem("(default)", "")
            seen = {""}
            for eff in efforts:
                key = str(eff).strip()
                if key and key not in seen:
                    self.effort_combo.addItem(key, key)
                    seen.add(key)
            clean_sel = str(selected).strip()
            if clean_sel and clean_sel not in seen:
                self.effort_combo.addItem(clean_sel, clean_sel)
            idx = self.effort_combo.findData(clean_sel)
            self.effort_combo.setCurrentIndex(max(0, idx))

    def selected_engine(self) -> str:
        return str(self.engine_combo.currentData() or "")

    def _on_engine_changed(self) -> None:
        eng = self.selected_engine()
        self._catalog = None
        self.binary_edit.setText(self._cli_paths.get(eng, ""))
        has_engine = bool(eng)
        self.binary_edit.setEnabled(has_engine)
        self.browse_bin_btn.setEnabled(has_engine)
        self.load_models_btn.setEnabled(has_engine)
        self.detect_bin_btn.setEnabled(has_engine)

        saved_model = self._model_by_engine.get(eng, "")
        with QSignalBlocker(self.model_combo):
            self.model_combo.clear()
            self.model_combo.addItem("(engine default)", "")
            if saved_model:
                self.model_combo.addItem(saved_model, saved_model)
                self.model_combo.setCurrentIndex(1)
            else:
                self.model_combo.setCurrentIndex(0)

        self._populate_effort_options(
            ("low", "medium", "high", "xhigh"),
            selected=self._effort_by_engine.get(eng, ""),
        )
        with QSignalBlocker(self.fast_check):
            self.fast_check.setChecked(bool(self._fast_by_engine.get(eng, False)))
        self.fast_check.setEnabled(eng == "codex")

        if eng and self._on_load_models is not None:
            self.trigger_load_models(force_refresh=False)
        elif eng:
            self.trigger_binary_probe(force_refresh=False)
        else:
            self._binary_probe_seq += 1
            self._last_probed_key = None
            self._set_binary_status("")
            self._load_seq += 1
            self._load_request_meta = None
            self._set_model_status("Select a CLI engine to load its available models.")

    def _grow_height_if_needed(self) -> None:
        lay = self.layout()
        if lay is not None:
            lay.activate()
        needed_h = self.sizeHint().height()
        if needed_h > self.height():
            self.resize(max(self.width(), self.minimumWidth()), needed_h)

    def _set_binary_status(self, text: str, *, tooltip: str = "") -> None:
        self.binary_status_label.setText(text)
        self.binary_status_label.setToolTip(tooltip)
        self.binary_status_label.updateGeometry()
        self._grow_height_if_needed()

    def _set_model_status(self, text: str, *, tooltip: str = "") -> None:
        self.model_status_label.setText(text)
        self.model_status_label.setToolTip(tooltip or text)
        self.model_status_label.updateGeometry()
        self._grow_height_if_needed()

    @staticmethod
    def _compact_path(raw: str) -> str:
        text = (raw or "").strip()
        if not text:
            return ""
        with contextlib.suppress(OSError, RuntimeError):
            home = str(Path.home())
            if home and text.startswith((home + "/", home + "\\")):
                return "~" + text[len(home) :]
        return text

    def _on_effort_changed(self) -> None:
        eng = self.selected_engine()
        if eng:
            eff = str(self.effort_combo.currentData() or "").strip()
            if eff:
                self._effort_by_engine[eng] = eff
            else:
                self._effort_by_engine.pop(eng, None)

    def _on_binary_edited(self, text: str) -> None:
        eng = self.selected_engine()
        if eng:
            cleaned = text.strip()
            if cleaned:
                self._cli_paths[eng] = cleaned
            else:
                self._cli_paths.pop(eng, None)
            # Invalidate in-flight model discovery or binary probe for the previous path.
            self._load_seq += 1
            self._load_request_meta = None
            self._binary_probe_seq += 1
            self._last_probed_key = None
            self.load_models_btn.setEnabled(True)

    def _on_binary_editing_finished(self) -> None:
        if self._closed or not self.isVisible():
            return
        if self.focusWidget() in {
            self.detect_bin_btn,
            self.load_models_btn,
            self.browse_bin_btn,
            self.save_btn,
            self.cancel_btn,
        }:
            return
        eng = self.selected_engine()
        bin_path = self.binary_edit.text().strip()
        if not eng or (eng, bin_path) == self._last_probed_key:
            return
        self.trigger_binary_probe(force_refresh=False)

    def _browse_binary(self) -> None:
        chosen, _ = resolve_dialog_service(self, self._dialogs).open_file(
            self, "Select CLI Binary", self.binary_edit.text().strip() or ""
        )
        if chosen:
            self.binary_edit.setText(chosen)
            self._on_binary_edited(chosen)
            self.trigger_binary_probe(force_refresh=True)

    def trigger_binary_probe(self, *, force_refresh: bool = False) -> None:
        eng = self.selected_engine()
        if not eng:
            self._binary_probe_seq += 1
            self._last_probed_key = None
            self._set_binary_status("")
            return
        bin_path = self.binary_edit.text().strip()
        self._last_probed_key = (eng, bin_path)
        self._binary_probe_seq += 1
        req_seq = self._binary_probe_seq
        self._set_binary_status(f"Detecting {eng} CLI binary...")

        def _worker() -> None:
            resolved: ResolvedBinary | None = None
            with contextlib.suppress(OSError, RuntimeError, ValueError):
                if force_refresh:
                    invalidate_discovery_cache(eng)
                resolved = resolve_engine_binary_info(
                    eng,
                    configured_path=bin_path,
                    use_cache=True,
                )
            with contextlib.suppress(RuntimeError):
                self._binary_resolved.emit(req_seq, bin_path, resolved)

        threading.Thread(target=_worker, daemon=True, name="agent-detect-binary").start()

    def _apply_binary_probe(self, seq: int, requested_bin_path: str, resolved: object) -> None:
        if self._closed or seq != self._binary_probe_seq:
            return
        self.detect_bin_btn.setEnabled(bool(self.selected_engine()))
        if isinstance(resolved, ResolvedBinary):
            shown = self._compact_path(resolved.path) or resolved.path
            src = resolved.source_label
            self._set_binary_status(
                f"Detected: {shown} ({src})",
                tooltip=f"{resolved.path}\nSource: {src}",
            )
        elif requested_bin_path:
            shown = self._compact_path(requested_bin_path) or requested_bin_path
            self._set_binary_status(
                f"Not found: configured binary path does not exist or is not executable ({shown}).",
                tooltip=f"{requested_bin_path}\nVerify that the file exists and is executable.",
            )
        else:
            eng = self.selected_engine()
            self._set_binary_status(
                f"Not found: {eng} CLI binary was not located on PATH or OS-native locations."
            )

    def _browse_repo_root(self) -> None:
        chosen = resolve_dialog_service(self, self._dialogs).select_directory(
            self, "Select Repository Root", self.repo_root_edit.text().strip() or ""
        )
        if chosen:
            self.repo_root_edit.setText(chosen)

    def trigger_load_models(self, *, force_refresh: bool = False) -> None:
        eng = self.selected_engine()
        if not eng:
            self._set_model_status("Select a CLI engine first.")
            return
        loader = self._on_load_models
        if loader is None:
            self._set_model_status("Model loader callback is unavailable.")
            return
        bin_path = self.binary_edit.text().strip()
        self._last_probed_key = (eng, bin_path)
        self._load_seq += 1
        req_seq = self._load_seq
        self._binary_probe_seq += 1
        probe_seq = self._binary_probe_seq
        self._load_request_meta = (req_seq, probe_seq, bin_path)
        self.load_models_btn.setEnabled(False)
        self._set_binary_status(f"Detecting {eng} CLI binary...")
        self._set_model_status(f"Loading models from {eng}...")

        def _worker() -> None:
            try:
                if force_refresh:
                    invalidate_discovery_cache(eng)
                resolved: ResolvedBinary | None = None
                with contextlib.suppress(OSError, RuntimeError, ValueError):
                    resolved = resolve_engine_binary_info(
                        eng, configured_path=bin_path, use_cache=True
                    )
                try:
                    self._binary_resolved.emit(probe_seq, bin_path, resolved)
                except RuntimeError:
                    return
                catalog = loader(eng, bin_path)
                with contextlib.suppress(RuntimeError):
                    self._models_loaded.emit(req_seq, catalog, "")
            except Exception as error:  # noqa: BLE001
                with contextlib.suppress(RuntimeError):
                    self._models_loaded.emit(req_seq, None, str(error))

        threading.Thread(target=_worker, daemon=True, name="agent-load-models").start()

    def _populate_model_combo(self, catalog: ModelCatalog, eng: str, desired_model: str) -> None:
        with QSignalBlocker(self.model_combo):
            self.model_combo.clear()
            self.model_combo.addItem("(engine default)", "")
            for opt in catalog.models:
                ctx = (
                    f" ({opt.context_window // 1000}k)"
                    if opt.context_window is not None and opt.context_window > 0
                    else ""
                )
                self.model_combo.addItem(f"{opt.name}{ctx}", opt.id)
            if desired_model:
                idx = self.model_combo.findData(desired_model)
                if idx >= 0:
                    self.model_combo.setCurrentIndex(idx)
                elif eng == self._initial.engine and desired_model == self._initial.model:
                    self.model_combo.addItem(f"{desired_model} (saved)", desired_model)
                    self.model_combo.setCurrentIndex(self.model_combo.count() - 1)
                elif catalog.default_model:
                    d_idx = self.model_combo.findData(catalog.default_model)
                    self.model_combo.setCurrentIndex(max(0, d_idx))
            elif catalog.default_model:
                idx = self.model_combo.findData(catalog.default_model)
                if idx >= 0:
                    self.model_combo.setCurrentIndex(idx)

    def _apply_loaded_catalog(self, seq: int, catalog: ModelCatalog | None, error: str) -> None:
        if self._closed or seq != self._load_seq:
            return
        meta = self._load_request_meta
        allow_binary_update = True
        if meta is not None and meta[0] == seq:
            _meta_seq, meta_probe_seq, meta_bin_path = meta
            if meta_bin_path != self.binary_edit.text().strip():
                return
            allow_binary_update = meta_probe_seq == self._binary_probe_seq
        self.load_models_btn.setEnabled(bool(self.selected_engine()))
        if error or catalog is None:
            self._set_model_status(f"Model discovery failed: {error or 'unknown error'}")
            return
        if catalog.engine and catalog.engine != self.selected_engine():
            return
        self._catalog = catalog
        eng = self.selected_engine()
        self._populate_model_combo(catalog, eng, self._model_by_engine.get(eng, ""))
        self._on_model_changed()
        full_src = catalog.binary_path or catalog.engine
        shown_src = self._compact_path(full_src) or full_src
        src_tag = f" ({source_label(catalog.binary_source)})" if catalog.binary_source else ""
        if allow_binary_update and catalog.binary_path and catalog.binary_source:
            self._binary_probe_seq += 1
            self.detect_bin_btn.setEnabled(bool(self.selected_engine()))
            src_name = source_label(catalog.binary_source)
            self._set_binary_status(
                f"Detected: {shown_src} ({src_name})",
                tooltip=f"{catalog.binary_path}\nSource: {src_name}",
            )
        self._set_model_status(
            f"Loaded {len(catalog.models)} model(s) from {shown_src}{src_tag}.",
            tooltip=f"Loaded {len(catalog.models)} model(s) from {full_src}{src_tag}.",
        )

    def _on_model_changed(self) -> None:
        eng = self.selected_engine()
        mid = str(self.model_combo.currentData() or "").strip()
        if eng:
            if mid:
                self._model_by_engine[eng] = mid
            else:
                self._model_by_engine.pop(eng, None)
        if self._catalog is None:
            return
        opt = self._catalog.by_id(mid) if mid else None
        if opt is None and self._catalog.default_model:
            opt = self._catalog.by_id(self._catalog.default_model)
        if opt is None:
            return
        prev_eff = self._effort_by_engine.get(eng, "")
        efforts = opt.efforts or ("low", "medium", "high", "xhigh")
        target_eff = prev_eff if prev_eff in efforts else opt.default_effort
        self._populate_effort_options(efforts, selected=target_eff)
        self.fast_check.setEnabled(bool(opt.supports_fast) or eng == "codex")

    def _on_fast_toggled(self, checked: bool) -> None:  # noqa: FBT001
        eng = self.selected_engine()
        if eng:
            self._fast_by_engine[eng] = bool(checked)

    def _on_save(self) -> None:
        eng = self.selected_engine()
        if eng:
            self._on_binary_edited(self.binary_edit.text())
        model_id = str(self.model_combo.currentData() or "").strip()
        effort_val = str(self.effort_combo.currentData() or "").strip()
        fast_val = self.fast_check.isChecked()
        if eng:
            if model_id:
                self._model_by_engine[eng] = model_id
            else:
                self._model_by_engine.pop(eng, None)
            if effort_val:
                self._effort_by_engine[eng] = effort_val
            else:
                self._effort_by_engine.pop(eng, None)
            self._fast_by_engine[eng] = fast_val
        profiles: dict[str, dict[str, Any]] = {}
        all_engines = (
            set(self._initial.engine_profiles.keys())
            | set(self._model_by_engine.keys())
            | set(self._effort_by_engine.keys())
            | set(self._fast_by_engine.keys())
        )
        for p_eng in all_engines:
            if p_eng not in AGENT_ENGINES:
                continue
            prev_prof = self._initial.engine_profiles.get(p_eng) or {}
            prev_params = dict(prev_prof.get("model_parameters") or {})
            profiles[p_eng] = {
                "model": self._model_by_engine.get(p_eng, ""),
                "effort": self._effort_by_engine.get(p_eng, ""),
                "fast": bool(self._fast_by_engine.get(p_eng, False)),
                "model_parameters": prev_params,
            }
        self._result = replace(
            self._initial,
            engine=eng,
            cli_paths=dict(self._cli_paths),
            model=model_id,
            effort=effort_val,
            fast=fast_val,
            auto_compact=self.auto_compact_check.isChecked(),
            desktop_notifications=self.notifications_check.isChecked(),
            engine_profiles=profiles,
            mcp_scope=str(self.mcp_scope_combo.currentData() or "inherit_harness"),
            cli_tool_policy=str(self.tool_policy_combo.currentData() or "read_only"),
            rom_edit_policy=str(self.rom_policy_combo.currentData() or "direct_in_memory"),
            mcp_auto_start=self.mcp_auto_start_check.isChecked(),
            mcp_port=int(self.mcp_port_spin.value()),
            repo_root=self.repo_root_edit.text().strip(),
        )
        self.accept()

    def result_settings(self) -> AgentSettings | None:
        return self._result

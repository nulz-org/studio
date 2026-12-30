"""Session presets dialog: load built-in/saved presets, save, delete, import/export JSON."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from nulz import analytics as dashboard_analytics
from nulz import presets as dashboard_presets
from nulz.qt_ui.services import resolve_dialog_service
from nulz.qt_ui.ui_ids import set_ui_ids
from nulz.workspace import SessionPreset, Workspace

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.extensions import WidgetRegistry
    from nulz.qt_ui.services import DialogService


class PresetsDialog(QDialog):
    """Manage built-in and user-saved workbench session presets."""

    def __init__(  # noqa: PLR0913
        self,
        *,
        current_workspace: Workspace,
        user_presets: tuple[SessionPreset, ...],
        widget_registry: WidgetRegistry,
        on_load_workspace: Callable[[Workspace, str], None],
        on_presets_changed: Callable[[tuple[SessionPreset, ...]], None],
        active_preset_id: str = "",
        active_preset_name: str = "",
        is_dirty: bool = False,
        on_confirm_switch: Callable[[str], bool] | None = None,
        on_preset_saved: Callable[[SessionPreset], None] | None = None,
        on_preset_renamed: Callable[[str, SessionPreset], None] | None = None,
        on_preset_deleted: Callable[[SessionPreset], None] | None = None,
        on_load_preset: Callable[[SessionPreset], None] | None = None,
        builtin_presets: tuple[SessionPreset, ...] | None = None,
        get_dir: Callable[[str], str] | None = None,
        remember_dir: Callable[[str, str | Path], None] | None = None,
        dialogs: DialogService | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._dialogs = dialogs
        self.setWindowTitle("Sessions")
        self.setMinimumSize(640, 350)
        self._current = current_workspace
        self._user_presets = list(user_presets)
        self._builtin = (
            list(builtin_presets)
            if builtin_presets is not None
            else list(dashboard_presets.builtin_presets())
        )
        self._registry = widget_registry
        self._on_load = on_load_workspace
        self._on_load_preset = on_load_preset
        self._on_presets_changed = on_presets_changed
        self._on_confirm_switch = on_confirm_switch
        self._on_preset_saved = on_preset_saved
        self._on_preset_renamed = on_preset_renamed
        self._on_preset_deleted = on_preset_deleted
        self._active_preset_id = active_preset_id
        self._active_preset_name = active_preset_name
        self._is_dirty = bool(is_dirty)
        self._get_dir = get_dir
        self._remember_dir = remember_dir

        root = QVBoxLayout(self)
        root.setSpacing(8)

        self.list_widget = QListWidget(self)
        self.list_widget.itemDoubleClicked.connect(lambda _item: self._load_selected())
        self.list_widget.currentRowChanged.connect(lambda _row: self._sync_buttons())
        root.addWidget(self.list_widget, 1)

        self.error_label = QLabel("")
        self.error_label.setProperty("role", "error")
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        root.addWidget(self.error_label)

        root.addLayout(self._build_actions())

        close_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        close_box.rejected.connect(self.accept)
        root.addWidget(close_box)

        set_ui_ids(
            [
                (self, "dialog.presets"),
                (self.list_widget, "dialog.presets.list"),
                (self.error_label, "dialog.presets.error"),
                (self.load_btn, "dialog.presets.load_btn"),
                (self.save_btn, "dialog.presets.save_btn"),
                (self.rename_btn, "dialog.presets.rename_btn"),
                (self.delete_btn, "dialog.presets.delete_btn"),
                (self.import_btn, "dialog.presets.import_btn"),
                (self.export_btn, "dialog.presets.export_btn"),
            ]
        )
        self._rebuild()

    def _build_actions(self) -> QHBoxLayout:
        actions = QHBoxLayout()
        actions.setSpacing(6)
        self.load_btn = QPushButton("Load")
        self.load_btn.setDefault(True)
        self.load_btn.clicked.connect(self._load_selected)
        actions.addWidget(self.load_btn)

        self.save_btn = QPushButton("Save Current...")
        self.save_btn.clicked.connect(self._save_current)
        actions.addWidget(self.save_btn)

        self.rename_btn = QPushButton("Rename...")
        self.rename_btn.clicked.connect(self._rename_selected)
        actions.addWidget(self.rename_btn)

        self.delete_btn = QPushButton("Delete")
        self.delete_btn.setProperty("danger", "true")
        self.delete_btn.clicked.connect(self._delete_selected)
        actions.addWidget(self.delete_btn)

        actions.addStretch(1)

        self.import_btn = QPushButton("Import...")
        self.import_btn.clicked.connect(self._import_json)
        actions.addWidget(self.import_btn)

        self.export_btn = QPushButton("Export...")
        self.export_btn.clicked.connect(self._export_json)
        actions.addWidget(self.export_btn)
        return actions

    def _builtin_ids(self) -> set[str]:
        return {p.id for p in self._builtin}

    def _validate_user_preset_id(self, cleaned_name: str) -> str | None:
        preset_id, err = dashboard_presets.validate_user_preset_id(
            cleaned_name, self._builtin_ids()
        )
        if preset_id is None:
            self.error_label.setText(err)
            self.error_label.show()
            return None
        self.error_label.setText("")
        self.error_label.hide()
        return preset_id

    def _all_entries(self) -> list[tuple[bool, SessionPreset]]:
        builtin_ids = self._builtin_ids()
        return [(True, p) for p in self._builtin] + [
            (False, p) for p in self._user_presets if p.id not in builtin_ids
        ]

    def _rebuild(self) -> None:
        self.list_widget.clear()
        active_row = 0
        for row_idx, (is_builtin, preset) in enumerate(self._all_entries()):
            is_active = bool(self._active_preset_id and preset.id == self._active_preset_id)
            prefix = "● " if is_active else ""
            dirty_mark = " *" if (is_active and self._is_dirty) else ""
            tag = " [Built-in]" if is_builtin else ""
            item = QListWidgetItem(
                f"{prefix}{preset.name}{dirty_mark}{tag}  ({len(preset.workspace.tabs)} tabs)"
            )
            self.list_widget.addItem(item)
            if is_active:
                active_row = row_idx
        if self.list_widget.count() > 0:
            self.list_widget.setCurrentRow(active_row)
        self._sync_buttons()

    def _selected_entry(self) -> tuple[bool, SessionPreset] | None:
        row = self.list_widget.currentRow()
        entries = self._all_entries()
        if 0 <= row < len(entries):
            return entries[row]
        return None

    def _sync_buttons(self) -> None:
        entry = self._selected_entry()
        is_user = entry is not None and not entry[0]
        self.load_btn.setEnabled(entry is not None)
        self.rename_btn.setEnabled(is_user)
        self.delete_btn.setEnabled(is_user)

    def _load_selected(self, *, confirm: bool = True) -> None:
        entry = self._selected_entry()
        if entry is None:
            return
        _builtin, preset = entry
        if confirm and self._current.tabs:
            if self._is_dirty and self._on_confirm_switch is not None:
                if not self._on_confirm_switch(preset.name):
                    return
            else:
                ans = QMessageBox.question(
                    self,
                    "Load Session",
                    f'Replace the current workspace with session "{preset.name}"?',
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if ans != QMessageBox.StandardButton.Yes:
                    return
        if self._on_load_preset is not None:
            self._on_load_preset(preset)
        else:
            self._on_load(preset.workspace, preset.name)
        dashboard_analytics.track(
            "preset_loaded",
            {"source": "builtin" if _builtin else "user"},
        )
        self.accept()

    def _save_current(self) -> None:
        default_name = ""
        builtin_ids = self._builtin_ids()
        if (
            self._active_preset_id
            and self._active_preset_id not in builtin_ids
            and any(p.id == self._active_preset_id for p in self._user_presets)
        ):
            default_name = self._active_preset_name
        name, ok = QInputDialog.getText(self, "Save Session", "Session name:", text=default_name)
        cleaned = name.strip()
        if not ok or not cleaned:
            return
        preset_id = self._validate_user_preset_id(cleaned)
        if preset_id is None:
            return
        new_preset = SessionPreset(id=preset_id, name=cleaned, workspace=self._current)
        self._user_presets = [
            p for p in self._user_presets if p.id != preset_id and p.name != cleaned
        ]
        self._user_presets.append(new_preset)
        self._active_preset_id = preset_id
        self._active_preset_name = cleaned
        self._is_dirty = False
        self._on_presets_changed(tuple(self._user_presets))
        if self._on_preset_saved is not None:
            self._on_preset_saved(new_preset)
        dashboard_analytics.track(
            "preset_saved",
            {
                "tab_count": len(self._current.tabs),
                "widget_count": sum(len(t.widgets) for t in self._current.tabs),
            },
        )
        self._rebuild()

    def _confirm_rename_overwrite(self, old_id: str, new_id: str, cleaned: str) -> bool:
        conflict = next(
            (
                p
                for p in self._user_presets
                if p.id != old_id and (p.id == new_id or p.name == cleaned)
            ),
            None,
        )
        if conflict is None:
            return True
        ans = QMessageBox.question(
            self,
            "Overwrite Session",
            f'A session named "{conflict.name}" already exists. Overwrite it?',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return ans == QMessageBox.StandardButton.Yes

    def _rename_selected(self) -> None:
        entry = self._selected_entry()
        if entry is None or entry[0]:
            return
        _, preset = entry
        name, ok = QInputDialog.getText(
            self, "Rename Session", "New session name:", text=preset.name
        )
        cleaned = name.strip()
        if not ok or not cleaned or cleaned == preset.name:
            return
        new_id = self._validate_user_preset_id(cleaned)
        if new_id is None or not self._confirm_rename_overwrite(preset.id, new_id, cleaned):
            return
        renamed = SessionPreset(id=new_id, name=cleaned, workspace=preset.workspace)
        old_id = preset.id
        updated: list[SessionPreset] = []
        for p in self._user_presets:
            if p.id == old_id:
                updated.append(renamed)
            elif p.id != new_id and p.name != cleaned:
                updated.append(p)
        self._user_presets = updated
        if self._active_preset_id == old_id:
            self._active_preset_id = new_id
            self._active_preset_name = cleaned
        self._on_presets_changed(tuple(self._user_presets))
        if self._on_preset_renamed is not None:
            self._on_preset_renamed(old_id, renamed)
        self._rebuild()

    def _delete_selected(self, *, confirm: bool = True) -> None:
        entry = self._selected_entry()
        if entry is None or entry[0]:
            return
        _, preset = entry
        if confirm:
            ans = QMessageBox.question(
                self,
                "Delete Session",
                f'Delete saved session "{preset.name}"? This cannot be undone.',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
        self._user_presets = [p for p in self._user_presets if p.id != preset.id]
        if self._active_preset_id == preset.id:
            self._active_preset_id = ""
            self._active_preset_name = ""
        self._on_presets_changed(tuple(self._user_presets))
        if self._on_preset_deleted is not None:
            self._on_preset_deleted(preset)
        self._rebuild()

    def _import_json(self) -> None:
        start = self._get_dir("session") if self._get_dir is not None else ""
        chosen, _ = resolve_dialog_service(self, self._dialogs).open_file(
            self, "Import Session JSON", start, "JSON files (*.json)"
        )
        if not chosen:
            return
        if self._remember_dir is not None:
            self._remember_dir("session", chosen)
        try:
            raw = json.loads(Path(chosen).read_text(encoding="utf-8"))
            workspace = Workspace.from_dict(raw, registry=self._registry)
        except (OSError, UnicodeError, ValueError) as error:
            dashboard_analytics.track("workspace_io", {"action": "import", "outcome": "failed"})
            self.error_label.setText(f"Invalid session JSON: {error}")
            self.error_label.show()
            return
        self.error_label.setText("")
        self.error_label.hide()
        if (
            self._is_dirty
            and self._on_confirm_switch is not None
            and not self._on_confirm_switch(Path(chosen).name)
        ):
            return
        self._on_load(workspace, Path(chosen).name)
        dashboard_analytics.track("workspace_io", {"action": "import", "outcome": "ok"})
        self.accept()

    def _export_json(self) -> None:
        start_dir = self._get_dir("session") if self._get_dir is not None else ""
        initial = str(Path(start_dir) / "nulz-session.json") if start_dir else "nulz-session.json"
        chosen, _ = resolve_dialog_service(self, self._dialogs).save_file(
            self, "Export Session JSON", initial, "JSON files (*.json)"
        )
        if not chosen:
            return
        if self._remember_dir is not None:
            self._remember_dir("session", chosen)
        try:
            Path(chosen).write_text(
                json.dumps(self._current.to_dict(), indent=2) + "\n",
                encoding="utf-8",
            )
            self.error_label.setText("")
            self.error_label.hide()
        except OSError as error:
            dashboard_analytics.track("workspace_io", {"action": "export", "outcome": "failed"})
            self.error_label.setText(str(error))
            self.error_label.show()
            return
        dashboard_analytics.track("workspace_io", {"action": "export", "outcome": "ok"})
        self.error_label.setText("")

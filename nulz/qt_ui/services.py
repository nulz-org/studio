"""Injectable Qt UI-layer service abstractions for nulz workbench windows and dialogs.

``WorkbenchServices`` owns only thin external OS/network/UI-dialog boundaries
(file/color pickers, plugin catalog transport, update client/installer) and is
held by the composition root (``DashboardMainWindow``). Individual dialogs and
widgets depend only on the narrow protocol they require.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from PySide6.QtWidgets import QColorDialog, QFileDialog

from nulz.services import (
    DefaultPluginCatalogService,
    DefaultUpdateService,
    PluginCatalogService,
    UpdateService,
)

if TYPE_CHECKING:
    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QWidget

__all__ = [
    "DefaultPluginCatalogService",
    "DefaultUpdateService",
    "DialogService",
    "PluginCatalogService",
    "QtDialogService",
    "UpdateService",
    "WorkbenchServices",
    "resolve_dialog_service",
]


@runtime_checkable
class DialogService(Protocol):
    """Abstraction for file, directory, and color picker dialogs."""

    def open_file(
        self,
        parent: QWidget | None,
        caption: str,
        start_dir: str = "",
        name_filter: str = "",
    ) -> tuple[str, str]: ...

    def open_files(
        self,
        parent: QWidget | None,
        caption: str,
        start_dir: str = "",
        name_filter: str = "",
    ) -> tuple[list[str], str]: ...

    def save_file(
        self,
        parent: QWidget | None,
        caption: str,
        start_dir: str = "",
        name_filter: str = "",
    ) -> tuple[str, str]: ...

    def select_directory(
        self,
        parent: QWidget | None,
        caption: str,
        start_dir: str = "",
    ) -> str: ...

    def pick_color(
        self,
        initial: QColor,
        parent: QWidget | None = None,
        title: str = "",
    ) -> QColor: ...


@dataclass(frozen=True)
class QtDialogService:
    """Default Qt-backed file, directory, and color picker service."""

    native: bool = True
    file_dialog_cls: type[QFileDialog] = QFileDialog
    color_dialog_cls: type[QColorDialog] = QColorDialog

    def open_file(
        self,
        parent: QWidget | None,
        caption: str,
        start_dir: str = "",
        name_filter: str = "",
    ) -> tuple[str, str]:
        if not self.native:
            return self.file_dialog_cls.getOpenFileName(
                parent,
                caption,
                start_dir,
                name_filter,
                options=QFileDialog.Option.DontUseNativeDialog,
            )
        return self.file_dialog_cls.getOpenFileName(parent, caption, start_dir, name_filter)

    def open_files(
        self,
        parent: QWidget | None,
        caption: str,
        start_dir: str = "",
        name_filter: str = "",
    ) -> tuple[list[str], str]:
        if not self.native:
            return self.file_dialog_cls.getOpenFileNames(
                parent,
                caption,
                start_dir,
                name_filter,
                options=QFileDialog.Option.DontUseNativeDialog,
            )
        return self.file_dialog_cls.getOpenFileNames(parent, caption, start_dir, name_filter)

    def save_file(
        self,
        parent: QWidget | None,
        caption: str,
        start_dir: str = "",
        name_filter: str = "",
    ) -> tuple[str, str]:
        if not self.native:
            return self.file_dialog_cls.getSaveFileName(
                parent,
                caption,
                start_dir,
                name_filter,
                options=QFileDialog.Option.DontUseNativeDialog,
            )
        return self.file_dialog_cls.getSaveFileName(parent, caption, start_dir, name_filter)

    def select_directory(
        self,
        parent: QWidget | None,
        caption: str,
        start_dir: str = "",
    ) -> str:
        if not self.native:
            return self.file_dialog_cls.getExistingDirectory(
                parent,
                caption,
                start_dir,
                options=(QFileDialog.Option.ShowDirsOnly | QFileDialog.Option.DontUseNativeDialog),
            )
        return self.file_dialog_cls.getExistingDirectory(parent, caption, start_dir)

    def pick_color(
        self,
        initial: QColor,
        parent: QWidget | None = None,
        title: str = "",
    ) -> QColor:
        if not self.native:
            return self.color_dialog_cls.getColor(
                initial,
                parent,
                title,
                options=QColorDialog.ColorDialogOption.DontUseNativeDialog,
            )
        return self.color_dialog_cls.getColor(initial, parent, title)


@dataclass(frozen=True)
class WorkbenchServices:
    """Injectable UI-layer services owned by DashboardMainWindow."""

    dialogs: DialogService = field(default_factory=QtDialogService)
    plugin_catalog: PluginCatalogService = field(default_factory=DefaultPluginCatalogService)
    updates: UpdateService = field(default_factory=DefaultUpdateService)

    def with_overrides(
        self,
        *,
        dialogs: DialogService | None = None,
        plugin_catalog: PluginCatalogService | None = None,
        updates: UpdateService | None = None,
    ) -> WorkbenchServices:
        """Return a copy replacing any explicitly provided services."""
        return WorkbenchServices(
            dialogs=self.dialogs if dialogs is None else dialogs,
            plugin_catalog=self.plugin_catalog if plugin_catalog is None else plugin_catalog,
            updates=self.updates if updates is None else updates,
        )


def resolve_dialog_service(
    widget: Any = None,  # noqa: ANN401
    dialogs: DialogService | None = None,
) -> DialogService:
    """Resolve a DialogService from explicit injection, ancestor window services, or Qt default."""
    if dialogs is not None:
        return dialogs
    seen: set[int] = set()
    cur = widget
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        svc = getattr(cur, "services", None)
        cand = getattr(svc, "dialogs", None)
        if isinstance(cand, DialogService):
            return cand
        win_fn = getattr(cur, "window", None)
        if callable(win_fn):
            try:
                win = win_fn()
            except RuntimeError:
                win = None
            if win is not None and win is not cur:
                win_svc = getattr(win, "services", None)
                win_dialogs = getattr(win_svc, "dialogs", None)
                if isinstance(win_dialogs, DialogService):
                    return win_dialogs
        parent_fn = getattr(cur, "parent", None)
        if not callable(parent_fn):
            break
        try:
            cur = parent_fn()
        except RuntimeError:
            break
    return QtDialogService()

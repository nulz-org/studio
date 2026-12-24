"""Lightweight E2E test contract helpers for the Qt UI.

Provides:
- ``set_e2e_id`` / ``set_e2e_ids``: attaches stable ``e2e_id`` Qt dynamic
  properties without modifying ``objectName`` or interfering with QSS.
- Non-native file and color dialog wrappers honoring
  ``NULZ_E2E_NON_NATIVE_DIALOGS=1`` so out-of-process UI automation can
  interact with ``QFileDialog`` and ``QColorDialog`` across all platforms.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from PySide6.QtWidgets import QColorDialog, QFileDialog

if TYPE_CHECKING:
    from collections.abc import Iterable

    from PySide6.QtCore import QObject
    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QWidget

E2E_ID_PROPERTY = "e2e_id"
NON_NATIVE_DIALOGS_ENV = "NULZ_E2E_NON_NATIVE_DIALOGS"

__all__ = [
    "E2E_ID_PROPERTY",
    "NON_NATIVE_DIALOGS_ENV",
    "get_color",
    "get_existing_directory",
    "get_open_file_name",
    "get_open_file_names",
    "get_save_file_name",
    "set_e2e_id",
    "set_e2e_ids",
    "use_non_native_dialogs",
]


def set_e2e_id(obj: QObject | None, e2e_id: str) -> None:
    """Set the stable ``e2e_id`` Qt dynamic property on *obj*."""
    if obj is None:
        return
    obj.setProperty(E2E_ID_PROPERTY, e2e_id)


def set_e2e_ids(pairs: Iterable[tuple[QObject | None, str]]) -> None:
    """Attach ``e2e_id`` dynamic properties to a sequence of ``(obj, id)`` pairs."""
    for obj, e2e_id in pairs:
        if obj is not None:
            obj.setProperty(E2E_ID_PROPERTY, e2e_id)


def use_non_native_dialogs() -> bool:
    """Return True when ``NULZ_E2E_NON_NATIVE_DIALOGS=1`` is active."""
    return os.environ.get(NON_NATIVE_DIALOGS_ENV) == "1"


def get_open_file_name(
    parent: QWidget | None,
    caption: str,
    start_dir: str = "",
    name_filter: str = "",
    *,
    dialog_cls: type[QFileDialog] = QFileDialog,
) -> tuple[str, str]:
    """Open a single-file selection dialog, honoring non-native E2E mode."""
    if use_non_native_dialogs():
        return dialog_cls.getOpenFileName(
            parent,
            caption,
            start_dir,
            name_filter,
            options=QFileDialog.Option.DontUseNativeDialog,
        )
    return dialog_cls.getOpenFileName(parent, caption, start_dir, name_filter)


def get_open_file_names(
    parent: QWidget | None,
    caption: str,
    start_dir: str = "",
    name_filter: str = "",
    *,
    dialog_cls: type[QFileDialog] = QFileDialog,
) -> tuple[list[str], str]:
    """Open a multi-file selection dialog, honoring non-native E2E mode."""
    if use_non_native_dialogs():
        return dialog_cls.getOpenFileNames(
            parent,
            caption,
            start_dir,
            name_filter,
            options=QFileDialog.Option.DontUseNativeDialog,
        )
    return dialog_cls.getOpenFileNames(parent, caption, start_dir, name_filter)


def get_save_file_name(
    parent: QWidget | None,
    caption: str,
    start_dir: str = "",
    name_filter: str = "",
    *,
    dialog_cls: type[QFileDialog] = QFileDialog,
) -> tuple[str, str]:
    """Open a save-file dialog, honoring non-native E2E mode."""
    if use_non_native_dialogs():
        return dialog_cls.getSaveFileName(
            parent,
            caption,
            start_dir,
            name_filter,
            options=QFileDialog.Option.DontUseNativeDialog,
        )
    return dialog_cls.getSaveFileName(parent, caption, start_dir, name_filter)


def get_existing_directory(
    parent: QWidget | None,
    caption: str,
    start_dir: str = "",
    *,
    dialog_cls: type[QFileDialog] = QFileDialog,
) -> str:
    """Open a directory selection dialog, honoring non-native E2E mode."""
    if use_non_native_dialogs():
        return dialog_cls.getExistingDirectory(
            parent,
            caption,
            start_dir,
            options=(QFileDialog.Option.ShowDirsOnly | QFileDialog.Option.DontUseNativeDialog),
        )
    return dialog_cls.getExistingDirectory(parent, caption, start_dir)


def get_color(
    initial: QColor,
    parent: QWidget | None = None,
    title: str = "",
) -> QColor:
    """Open a color picker dialog, honoring non-native E2E mode."""
    if use_non_native_dialogs():
        return QColorDialog.getColor(
            initial,
            parent,
            title,
            options=QColorDialog.ColorDialogOption.DontUseNativeDialog,
        )
    return QColorDialog.getColor(initial, parent, title)

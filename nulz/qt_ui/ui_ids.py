"""Lightweight neutral UI identifier metadata helpers for Qt widgets and actions."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

    from PySide6.QtCore import QObject

UI_ID_PROPERTY = "ui_id"

__all__ = [
    "UI_ID_PROPERTY",
    "set_ui_id",
    "set_ui_ids",
]


def set_ui_id(obj: QObject | None, ui_id: str) -> None:
    """Attach a stable ``ui_id`` Qt dynamic property without modifying ``objectName``."""
    if obj is None:
        return
    obj.setProperty(UI_ID_PROPERTY, ui_id)


def set_ui_ids(pairs: Iterable[tuple[QObject | None, str]]) -> None:
    """Attach ``ui_id`` dynamic properties to a sequence of ``(obj, id)`` pairs."""
    for obj, ui_id in pairs:
        if obj is not None:
            obj.setProperty(UI_ID_PROPERTY, ui_id)
